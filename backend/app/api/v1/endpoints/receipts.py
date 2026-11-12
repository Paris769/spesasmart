"""Parser cloud sospeso: anteprima senza salvataggio automatico nello storico."""
import asyncio
import base64
import json
import time
from collections import deque
from datetime import date
from typing import Optional

import anthropic
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.feature_gates import require_cloud_ocr
from app.db.session import get_db

router = APIRouter(prefix="/receipts", tags=["receipts"])

ALLOWED_MIME = {"image/jpeg", "image/png", "image/webp", "application/pdf"}
MAX_SIZE_MB = 10
MAX_UPLOAD_BYTES = MAX_SIZE_MB * 1024 * 1024
_ocr_slots = asyncio.Semaphore(settings.OCR_MAX_CONCURRENCY)
_ocr_requests: deque[float] = deque()


class ReceiptItem(BaseModel):
    model_config = ConfigDict(strict=True)
    name: str = Field(min_length=1, max_length=500)
    quantity: Optional[float] = Field(default=1, gt=0, allow_inf_nan=False)
    unit_price: Optional[float] = Field(default=None, allow_inf_nan=False)
    total_price: Optional[float] = Field(default=None, allow_inf_nan=False)
    is_discount: bool = False

    @field_validator("name")
    @classmethod
    def nonempty_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Nome articolo vuoto")
        return value.strip()


class ReceiptData(BaseModel):
    model_config = ConfigDict(strict=True)
    store_name: Optional[str] = Field(default=None, max_length=500)
    store_address: Optional[str] = Field(default=None, max_length=1000)
    store_chain: Optional[str] = Field(default=None, max_length=100)
    purchase_date: Optional[str] = None
    total_amount: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    items: list[ReceiptItem] = Field(max_length=200)

    @field_validator("purchase_date")
    @classmethod
    def valid_date(cls, value: Optional[str]) -> Optional[str]:
        if value is not None:
            date.fromisoformat(value)
        return value


PARSE_PROMPT = """Analizza questo scontrino fiscale italiano ed estrai le informazioni in formato JSON.

Restituisci SOLO un oggetto JSON valido con questa struttura (nessun testo aggiuntivo):
{
  "store_name": "nome del negozio o insegna",
  "store_address": "indirizzo completo se visibile",
  "store_chain": "catena (es: Esselunga, Conad, Coop, Carrefour, Lidl, Eurospin, ...)",
  "purchase_date": "YYYY-MM-DD o null",
  "total_amount": numero o null,
  "items": [
    {
      "name": "nome prodotto come appare sullo scontrino",
      "quantity": numero (default 1),
      "unit_price": prezzo unitario come numero,
      "total_price": prezzo totale riga come numero,
      "is_discount": true se è una riga di sconto
    }
  ]
}

Regole:
- Includi solo articoli reali (non righe di subtotale, IVA, totale, pagamento)
- I prezzi devono essere numeri decimali (es: 1.99, non "1,99 €")
- Se un campo non è leggibile, usa null
- is_discount = true per righe con importo negativo (sconti, promo)"""


def _check_ocr_quota() -> None:
    # Tetto per processo, anche senza email. Nessun dato personale nei bucket.
    now = time.monotonic()
    while _ocr_requests and now - _ocr_requests[0] >= 3600:
        _ocr_requests.popleft()
    if len(_ocr_requests) >= settings.OCR_MAX_REQUESTS_PER_HOUR:
        raise HTTPException(status_code=429, detail="Quota OCR temporaneamente esaurita")
    _ocr_requests.append(now)


async def _parse_cloud_receipt(file: UploadFile, db: AsyncSession) -> dict:
    if not settings.ANTHROPIC_API_KEY:
        raise HTTPException(status_code=503, detail="Servizio OCR non configurato")
    content_type = file.content_type or ""
    if content_type not in ALLOWED_MIME:
        raise HTTPException(status_code=400, detail="Formato non supportato. Usa JPEG, PNG, WEBP o PDF.")
    if _ocr_slots.locked():
        raise HTTPException(status_code=429, detail="OCR occupato, riprova più tardi")

    async with _ocr_slots:
        _check_ocr_quota()
        # Un byte oltre il limite basta a rifiutare senza caricare tutto il file.
        raw = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(raw) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail=f"File troppo grande (max {MAX_SIZE_MB} MB)")
        if not raw:
            raise HTTPException(status_code=400, detail="File vuoto")
        content_block = {
            "type": "document" if content_type == "application/pdf" else "image",
            "source": {"type": "base64", "media_type": content_type,
                       "data": base64.standard_b64encode(raw).decode()},
        }
        try:
            async with anthropic.AsyncAnthropic(
                api_key=settings.ANTHROPIC_API_KEY,
                timeout=settings.OCR_TIMEOUT_SECONDS,
                max_retries=0,
            ) as client:
                message = await asyncio.wait_for(
                    client.messages.create(
                        model="claude-haiku-4-5-20251001",
                        max_tokens=2048,
                        messages=[{"role": "user", "content": [
                            content_block, {"type": "text", "text": PARSE_PROMPT},
                        ]}],
                    ),
                    timeout=settings.OCR_TIMEOUT_SECONDS,
                )
        except (asyncio.TimeoutError, anthropic.APITimeoutError):
            raise HTTPException(status_code=504, detail="Tempo OCR esaurito, riprova più tardi") from None
        except anthropic.RateLimitError:
            raise HTTPException(status_code=429, detail="Servizio OCR temporaneamente in quota") from None
        except Exception:
            raise HTTPException(status_code=502, detail="Servizio OCR temporaneamente non disponibile") from None

    try:
        if message.stop_reason != "end_turn":
            raise ValueError("Risposta incompleta")
        raw_text = "".join(block.text for block in message.content if block.type == "text").strip()
        if raw_text.startswith("```"):
            lines = raw_text.splitlines()
            if lines[-1].strip() != "```":
                raise ValueError("Risposta incompleta")
            raw_text = "\n".join(lines[1:-1])
        parsed = ReceiptData.model_validate(json.loads(raw_text))
    except (ValueError, TypeError, AttributeError, ValidationError):
        raise HTTPException(status_code=502, detail="Risposta OCR non valida") from None

    # Solo anteprima e match sul catalogo pubblico: nessun accesso allo storico.
    matched = []
    for item in parsed.items:
        if item.is_discount:
            continue
        result = await db.execute(
            text("""
                SELECT id, name, brand, image_url, barcode
                FROM products
                WHERE to_tsvector('simple', lower(name)) @@ plainto_tsquery('simple', lower(:q))
                   OR name ILIKE :q_like
                ORDER BY similarity(name, :q) DESC
                LIMIT 1
            """),
            {"q": item.name, "q_like": f"%{item.name[:20]}%"},
        )
        match = result.mappings().first()
        matched.append({**item.model_dump(), "matched_product": dict(match) if match else None})
    return {
        **parsed.model_dump(exclude={"items"}),
        "items": matched,
        "items_count": len(matched),
        "purchase_id": None,
    }


@router.post("/parse", dependencies=[Depends(require_cloud_ocr)])
async def parse_receipt(
    file: UploadFile = File(...),
    email: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
):
    require_cloud_ocr()
    # Email legacy accettata per compatibilità, mai usata per identità o salvataggio.
    return await _parse_cloud_receipt(file, db)
