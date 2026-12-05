"""Scontrini letti sul telefono: analisi del testo, senza immagini e senza storico.

Il telefono fa l'OCR sul dispositivo e manda solo le righe di testo. Qui non si
salva nulla e non si identifica nessuno: si interpreta lo scontrino, si
ancorano gli articoli al catalogo e si confrontano i prezzi pagati con quelli
di oggi. Lo storico delle spese resta sul telefono dell'utente.

Due endpoint (contratto in docs/APP_MOBILE_CONTRATTI.md, 5.3):
- POST /receipts/parse-text   testo -> scontrino strutturato + prodotti del catalogo
- POST /receipts/price-check  prezzi pagati -> prezzi di oggi

Regole di questo modulo:
- nessuna scrittura sul database e nessun commit: solo SELECT;
- nessun contenuto dello scontrino nei log (nemmeno negli errori del database,
  che porterebbero con se' i nomi degli articoli: si registra solo il tipo);
- il carico sul database ha tre argini: un tetto di richieste per processo,
  al massimo due lavori alla volta, e un tetto di articoli cercati nel catalogo;
- gli errori di validazione tornano con un `detail` in italiano e in una sola
  frase, perche' l'app lo mostra cosi' com'e'.

Il vecchio /receipts/parse (OCR nel cloud, a pagamento) sta in receipts.py e
resta chiuso: qui non c'e' nessun modello linguistico e nessuna chiave.
"""
import asyncio
import logging
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import date
from typing import Annotated, Any, Callable, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Il router di purchases.py e' chiuso (block_personal_features); la funzione
# che ancora gli articoli al catalogo no: legge solo il catalogo pubblico.
from app.api.v1.endpoints.purchases import match_purchase_items
from app.db.session import get_db
from app.services.receipt_price_check import VoceControllo, confronta_prezzi
from app.services.receipt_text_parser import MAX_CARATTERI_RIGA, MAX_RIGHE, parse_receipt_text

logger = logging.getLogger(__name__)

# ── Limiti del contratto ────────────────────────────────────────────────────
MAX_LINES = MAX_RIGHE                     # 400 righe
MAX_LINE_CHARS = MAX_CARATTERI_RIGA       # 200 caratteri l'una
MAX_TEXT_CHARS = MAX_LINES * (MAX_LINE_CHARS + 1)
MAX_CHECK_ITEMS = 100                     # voci per price-check

# ── Argini per il database ──────────────────────────────────────────────────
# 400 righe da 200 caratteri stanno in meno di 300 KB anche con gli accenti.
MAX_BODY_BYTES = 512 * 1024
# Come MAX_ITEMS_PER_PURCHASE in purchases.py: oltre, gli articoli restano
# senza prodotto del catalogo (uno scontrino vero ne ha qualche decina).
MAX_MATCHED_ITEMS = 200
# Tetti per processo, finestra scorrevole di un'ora (come _check_ocr_quota in
# receipts.py). Nessun dato personale nei contatori: solo l'ora delle richieste.
PARSE_MAX_REQUESTS_PER_HOUR = 240
CHECK_MAX_REQUESTS_PER_HOUR = 600
_FINESTRA_S = 3600
# Al massimo due lavori sul database alla volta per questi endpoint, e pochi in
# coda: gli altri ricevono subito un 429 invece di ammassarsi sul database.
DB_MAX_CONCURRENCY = 2
DB_MAX_WAITING = 8

_richieste_parse: deque[float] = deque()
_richieste_check: deque[float] = deque()
_slot_db = asyncio.Semaphore(DB_MAX_CONCURRENCY)
_in_attesa = 0


def _consuma_quota(richieste: deque, massimo: int) -> None:
    ora = time.monotonic()
    while richieste and ora - richieste[0] >= _FINESTRA_S:
        richieste.popleft()
    if len(richieste) >= massimo:
        raise HTTPException(status_code=429, detail="Troppe richieste in questo momento, riprova piu' tardi")
    richieste.append(ora)


@asynccontextmanager
async def _turno_db():
    """Un posto fra i lavori che possono usare il database in questo momento."""
    global _in_attesa
    if _slot_db.locked() and _in_attesa >= DB_MAX_WAITING:
        raise HTTPException(status_code=429, detail="Servizio occupato, riprova tra poco")
    _in_attesa += 1
    try:
        await _slot_db.acquire()
    finally:
        _in_attesa -= 1
    try:
        yield
    finally:
        _slot_db.release()


# ── Richieste troppo grandi ed errori di validazione leggibili ──────────────

class _RichiestaLimitata(Request):
    """Legge il corpo fermandosi al limite, senza caricare in memoria un invio enorme."""

    async def body(self) -> bytes:
        if not hasattr(self, "_body"):
            troppo = HTTPException(status_code=413, detail="Richiesta troppo grande")
            dichiarata = self.headers.get("content-length", "")
            if dichiarata.isdigit() and int(dichiarata) > MAX_BODY_BYTES:
                raise troppo
            pezzi: list[bytes] = []
            letti = 0
            async for pezzo in self.stream():
                letti += len(pezzo)
                if letti > MAX_BODY_BYTES:
                    raise troppo
                pezzi.append(pezzo)
            self._body = b"".join(pezzi)
        return self._body


def _nome_campo(loc: tuple) -> str:
    nome = ""
    for parte in loc:
        if parte == "body" and not nome:
            continue
        if isinstance(parte, int):
            nome += f"[{parte}]"
        else:
            nome += f".{parte}" if nome else str(parte)
    return nome


def _messaggio_422(exc: RequestValidationError) -> str:
    """Il primo errore di validazione, in una frase. L'app mostra `detail` cosi' com'e'."""
    errori = exc.errors()
    if not errori:
        return "Richiesta non valida."
    errore = errori[0]
    tipo = str(errore.get("type", ""))
    limiti = errore.get("ctx") or {}
    if tipo == "json_invalid":
        return "Il corpo della richiesta non e' JSON valido."
    campo = _nome_campo(tuple(errore.get("loc", ())))
    if not campo:
        return "La richiesta deve essere un oggetto JSON con i campi previsti."
    if tipo == "missing":
        return f"Manca il campo '{campo}'."
    if tipo == "too_long":
        return f"Campo '{campo}': troppi elementi, il massimo e' {limiti.get('max_length')}."
    if tipo == "string_too_long":
        return f"Campo '{campo}': testo troppo lungo, il massimo e' {limiti.get('max_length')} caratteri."
    if tipo in ("greater_than", "greater_than_equal", "less_than", "less_than_equal", "finite_number"):
        return f"Campo '{campo}': valore fuori dai limiti consentiti."
    return f"Campo '{campo}' non valido."


class _RottaScontrini(APIRoute):
    def get_route_handler(self) -> Callable:
        originale = super().get_route_handler()

        async def gestore(request: Request) -> Response:
            try:
                return await originale(_RichiestaLimitata(request.scope, request.receive))
            except RequestValidationError as exc:
                raise HTTPException(status_code=422, detail=_messaggio_422(exc)) from None

        return gestore


router = APIRouter(prefix="/receipts", tags=["receipts"], route_class=_RottaScontrini)


# ── POST /receipts/parse-text ───────────────────────────────────────────────

class ParseTextRequest(BaseModel):
    # Righe dell'OCR in ordine di lettura; in alternativa `text`, un testo unico.
    lines: Optional[list[Annotated[str, StringConstraints(max_length=MAX_LINE_CHARS)]]] = Field(
        default=None, max_length=MAX_LINES,
    )
    text: Optional[str] = Field(default=None, max_length=MAX_TEXT_CHARS)


def _righe_della_richiesta(body: ParseTextRequest) -> list[str]:
    ha_righe = bool(body.lines)
    ha_testo = bool(body.text and body.text.strip())
    if ha_righe and ha_testo:
        raise HTTPException(status_code=422, detail="Manda 'lines' oppure 'text', non tutti e due.")
    if ha_righe:
        return list(body.lines or [])
    if not ha_testo:
        raise HTTPException(
            status_code=422,
            detail="Manda le righe dello scontrino in 'lines' oppure il testo intero in 'text'.",
        )
    righe = (body.text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if len(righe) > MAX_LINES:
        raise HTTPException(status_code=422, detail=f"Campo 'text': troppe righe, il massimo e' {MAX_LINES}.")
    for numero, riga in enumerate(righe, start=1):
        if len(riga) > MAX_LINE_CHARS:
            raise HTTPException(
                status_code=422,
                detail=f"Campo 'text': la riga {numero} e' troppo lunga, il massimo e' {MAX_LINE_CHARS} caratteri.",
            )
    return righe


_SENZA_PRODOTTO = {"matched_product": None, "match_confidence": "none"}
_BARCODE_SQL = text("""
    SELECT id::text AS id, barcode
    FROM products
    WHERE id = ANY(CAST(:ids AS uuid[]))
""")


async def _ancora_al_catalogo(db: AsyncSession, articoli: list[dict]) -> tuple[list[dict], Optional[str]]:
    """
    Prodotto del catalogo per ogni articolo, nello stesso ordine, e un avviso
    se qualcosa non e' andato. Sacchetti, cauzioni e righe di reparto non si
    cercano: non c'e' un prodotto con cui confrontarli.

    Il lavoro vero lo fa match_purchase_items (codice a barre, poi trigrammi sul
    nome a blocchi di 50, con i nomi ripetuti cercati una volta sola). Qui si
    aggiunge una sola SELECT per chiave primaria, per il codice a barre.
    """
    esiti = [dict(_SENZA_PRODOTTO) for _ in articoli]
    cercabili = [i for i, articolo in enumerate(articoli) if articolo["kind"] == "product"]
    avviso = None
    if len(cercabili) > MAX_MATCHED_ITEMS:
        cercabili = cercabili[:MAX_MATCHED_ITEMS]
        avviso = (
            f"Scontrino molto lungo: ho cercato nel catalogo solo i primi {MAX_MATCHED_ITEMS} articoli."
        )
    if not cercabili:
        return esiti, avviso

    richiesta = [{"name": articoli[i]["name"], "barcode": articoli[i]["barcode"]} for i in cercabili]
    try:
        async with _turno_db():
            trovati = await match_purchase_items(db, richiesta)
            ids = sorted({t["product_id"] for t in trovati if t["product_id"]})
            barcode: dict[str, Any] = {}
            if ids:
                righe = await db.execute(_BARCODE_SQL, {"ids": ids})
                barcode = {r["id"]: r["barcode"] for r in righe.mappings().all()}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        # L'errore del database porta con se' la query e i suoi parametri, cioe'
        # i nomi degli articoli: nei log va solo il tipo. Lo scontrino letto
        # resta utile anche senza catalogo, quindi si risponde lo stesso.
        logger.warning("parse-text: catalogo non raggiungibile (%s)", type(exc).__name__)
        return esiti, "Il catalogo non risponde: gli articoli non sono stati abbinati ai prodotti, riprova piu' tardi."

    for indice, trovato in zip(cercabili, trovati):
        if not trovato["product_id"]:
            continue
        esiti[indice] = {
            "matched_product": {
                "id": trovato["product_id"],
                "name": trovato["product_name"],
                "brand": trovato["product_brand"],
                "image_url": trovato["image_url"],
                "barcode": barcode.get(trovato["product_id"]),
            },
            "match_confidence": trovato["match_confidence"],
        }
    return esiti, avviso


@router.post("/parse-text")
async def parse_text(body: ParseTextRequest, db: AsyncSession = Depends(get_db)):
    """
    Interpreta il testo di uno scontrino con regole fisse (nessun modello
    linguistico, nessun costo) e ancora gli articoli al catalogo. Non salva
    nulla. Un testo illeggibile non e' un errore: tornano i campi vuoti e gli
    avvisi in `warnings`.
    """
    righe = _righe_della_richiesta(body)
    _consuma_quota(_richieste_parse, PARSE_MAX_REQUESTS_PER_HOUR)

    # Il parser e' solo calcolo: fuori dal ciclo degli eventi, cosi' uno
    # scontrino lungo non ferma le altre richieste.
    scontrino = await asyncio.to_thread(parse_receipt_text, righe)
    articoli = scontrino["items"]
    agganci, avviso = await _ancora_al_catalogo(db, articoli)

    avvisi = list(scontrino["warnings"])
    if avviso:
        avvisi.append(avviso)
    return {
        "store_name": scontrino["store_name"],
        "store_address": scontrino["store_address"],
        "store_chain": scontrino["store_chain"],
        "chain_slug": scontrino["chain_slug"],
        "purchase_date": scontrino["purchase_date"],
        "purchase_time": scontrino["purchase_time"],
        "total_amount": scontrino["total_amount"],
        "items": [
            {
                "name": articolo["name"],
                "quantity": articolo["quantity"],
                "unit_price": articolo["unit_price"],
                "total_price": articolo["total_price"],
                "discount": articolo["discount"],
                "raw": articolo["raw"],
                # Tipo di riga ("product", "bag", "deposit", "generic") e codice
                # a barre letto sullo scontrino: il parser li calcola gia'.
                "kind": articolo["kind"],
                "barcode": articolo["barcode"],
                "matched_product": aggancio["matched_product"],
                "match_confidence": aggancio["match_confidence"],
            }
            for articolo, aggancio in zip(articoli, agganci)
        ],
        "items_count": scontrino["items_count"],
        "sum_items": scontrino["sum_items"],
        "total_check": scontrino["total_check"],
        "warnings": avvisi,
        "parser_version": scontrino["parser_version"],
    }


# ── POST /receipts/price-check ──────────────────────────────────────────────

class PriceCheckItem(BaseModel):
    product_id: UUID
    # Catena dello scontrino; assente se non riconosciuta (allora `same_chain` e' nullo).
    chain_slug: Optional[str] = Field(default=None, max_length=50)
    paid_unit_price: float = Field(gt=0, le=9999.99, allow_inf_nan=False, strict=True)
    # Accettata e controllata come data, non usata nel confronto: il confronto
    # e' sempre con i prezzi di oggi.
    paid_date: Optional[date] = None


class PriceCheckRequest(BaseModel):
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False, strict=True)
    lng: float = Field(ge=-180, le=180, allow_inf_nan=False, strict=True)
    radius_km: float = Field(default=5.0, ge=0.5, le=50, allow_inf_nan=False, strict=True)
    items: list[PriceCheckItem] = Field(max_length=MAX_CHECK_ITEMS)


@router.post("/price-check")
async def price_check(body: PriceCheckRequest, db: AsyncSession = Depends(get_db)):
    """
    Per articoli gia' ancorati al catalogo: quanto costano oggi nella stessa
    catena e qual e' il prezzo migliore in zona. Una voce in uscita per ogni
    voce in ingresso, nello stesso ordine. Una sola query, qualunque sia il
    numero di voci.
    """
    voci = [
        VoceControllo(
            product_id=str(voce.product_id),
            chain_slug=(voce.chain_slug or "").strip().lower() or None,
            paid_unit_price=voce.paid_unit_price,
        )
        for voce in body.items
    ]
    if not voci:
        return {"items": []}
    _consuma_quota(_richieste_check, CHECK_MAX_REQUESTS_PER_HOUR)
    try:
        async with _turno_db():
            esiti = await confronta_prezzi(
                db, lat=body.lat, lng=body.lng, radius_km=body.radius_km, voci=voci,
            )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        # Solo il tipo dell'errore: il messaggio del database contiene la query.
        logger.warning("price-check: prezzi non raggiungibili (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=503, detail="I prezzi di oggi non sono disponibili in questo momento, riprova tra poco",
        ) from None
    return {"items": esiti}
