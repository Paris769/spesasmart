
from fastapi import APIRouter, Depends, HTTPException, Query
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.services.product_facts import facts_per_barcode
from app.core.barcodes import barcode_candidates
from app.core.feature_gates import require_price_reports
from app.core.freshness import fresh_price_sql
from app.core.price_origin import (
    avviso as avviso_origini,
    descrizione_di,
    origine_di,
    sconto_affermabile_di,
)

router = APIRouter(prefix="/scan", tags=["scan"])

# Come in products.py e offers.py: sotto questa soglia il prezzo e' un
# placeholder o un errore di scraping, non un prezzo.
MIN_VALID_PRICE = 0.10


class PriceSubmit(BaseModel):
    store_id: UUID
    price: float = Field(..., ge=MIN_VALID_PRICE, le=9999.99, allow_inf_nan=False)


async def _find_product(barcode: str, db: AsyncSession) -> dict | None:
    try:
        candidates = barcode_candidates(barcode)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    result = await db.execute(
        text("SELECT * FROM products WHERE barcode = ANY(:codes) LIMIT 1"),
        {"codes": candidates},
    )
    product = result.mappings().first()
    return dict(product) if product else None


@router.get("/{barcode}")
async def scan_barcode(
    barcode: str,
    lat: float = Query(...),
    lng: float = Query(...),
    radius_km: float = Query(5.0, ge=0.5, le=50),
    db: AsyncSession = Depends(get_db),
):
    """Scansione barcode: restituisce il prodotto e i prezzi nei negozi vicini."""
    product = await _find_product(barcode, db)

    if not product:
        return {"product": None, "prices": [], "message": "Prodotto non trovato"}

    # Regole di serving allineate agli altri percorsi (products.py /search,
    # offers.py /nearby): NOT quarantined, prezzo minimo valido, freschezza
    # per catena. Era l'unico endpoint che non filtrava nulla, e con
    # l'etichetta di provenienza accanto una riga messa in quarantena o
    # vecchia di mesi diventava il prezzo piu' basso dell'elenco, dichiarato e
    # tracciato, davanti a un utente che ha la confezione in mano.
    params: dict = {
        "pid": str(product["id"]),
        "lat": lat,
        "lng": lng,
        "radius_m": radius_km * 1000,
        "min_valid_price": MIN_VALID_PRICE,
    }
    fresh = fresh_price_sql(params, price_alias="p", chain_alias="c")

    prices_res = await db.execute(
        text(f"""
            SELECT
                p.price, p.original_price, p.promo_label, p.in_stock,
                p.source, p.promo_expires, p.scraped_at,
                s.id   AS store_id,   s.name  AS store_name, s.address,
                s.has_delivery, s.has_click_collect,
                c.name AS chain_name, c.slug  AS chain_slug, c.shop_url,
                ROUND(ST_Distance(
                    s.coordinates::geography,
                    ST_Point(:lng, :lat)::geography
                )::numeric / 1000, 2) AS distance_km
            FROM prices p
            JOIN stores s ON p.store_id  = s.id
            JOIN chains c ON s.chain_id  = c.id
            WHERE p.product_id = :pid
              AND p.is_current  = TRUE
              AND NOT p.quarantined
              AND p.price >= :min_valid_price
              AND {fresh}
              AND s.is_active   = TRUE
              AND ST_DWithin(
                    s.coordinates::geography,
                    ST_Point(:lng, :lat)::geography,
                    :radius_m
                  )
            ORDER BY p.price
            LIMIT 20
        """),
        params,
    )

    prezzi = [dict(r) for r in prices_res.mappings().all()]

    # Senza promo_expires nel SELECT una riga esselunga_web ereditata da
    # volantino risulterebbe "prezzo spesa online": e' esattamente l'errore che
    # price_origin esiste per evitare. Qui pesa doppio, perche' l'utente e'
    # fisicamente in negozio col telefono in mano e scambiare un prezzo
    # volantino per un prezzo di scaffale gli costa subito.
    for p in prezzi:
        p["origine"] = origine_di(p)
        p["origine_label"] = descrizione_di(p)
        # La riga porta original_price (vedi il SELECT), quindi la card puo'
        # disegnare un prezzo barrato: il permesso di disegnarlo e'
        # `sconto_affermabile`, ed e' PriceCard a leggerlo. Senza il campo
        # quella card non mostra nessun barrato — prudente ma muto proprio
        # dove l'utente e' in corsia e lo sconto, quando c'e', e' la cosa che
        # sta cercando.
        p["sconto_affermabile"] = sconto_affermabile_di(p)

    product["facts"] = await facts_per_barcode(db, product.get("barcode"))
    return {
        "product": product,
        "prices": prezzi,
        "avviso": avviso_origini([p["origine"] for p in prezzi]),
    }


@router.post("/{barcode}/price", status_code=201,
             dependencies=[Depends(require_price_reports)])
async def submit_price(
    barcode: str,
    body: PriceSubmit,
):
    """Segnalazioni sospese fino al nuovo flusso di osservazioni autorizzate."""
    require_price_reports()
