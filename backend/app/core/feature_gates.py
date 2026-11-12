"""Blocchi temporanei fino alla verifica di identità e proprietà della Fase 0,5."""
from fastapi import HTTPException

from app.core.config import settings

UNAVAILABLE = "Funzione temporaneamente non disponibile: autorizzazione in aggiornamento"


def block_personal_features() -> None:
    # Nessun flag può riaprire i vecchi percorsi basati su email o UUID.
    raise HTTPException(status_code=503, detail=UNAVAILABLE)


def require_price_reports() -> None:
    if not settings.PUBLIC_PRICE_REPORTS_ENABLED:
        raise HTTPException(status_code=503, detail="Segnalazioni prezzo temporaneamente non disponibili")
    block_personal_features()


def require_cloud_ocr() -> None:
    if not settings.CLOUD_OCR_ENABLED:
        raise HTTPException(status_code=503, detail="OCR cloud temporaneamente non disponibile")
    # La chiave e il flag non sostituiscono l'autorizzazione del chiamante.
    block_personal_features()
