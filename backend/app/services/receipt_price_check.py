"""Prezzi pagati (scontrini sul telefono) a confronto con i prezzi di oggi.

Per ogni articolo gia' ancorato al catalogo dice:
- `same_chain`: quanto costa oggi nella stessa catena dello scontrino, in zona
  oppure online;
- `best_nearby`: il prezzo piu' basso di oggi in zona, fra tutte le catene.

Nessuna identita' e nessun salvataggio: si leggono solo i prezzi correnti.

Carico sul database: UNA query per richiesta, qualunque sia il numero di voci
(`product_id = ANY(...)`), mai una query per voce. La query parte dai negozi
della zona (poche righe, indice spaziale) e da li' cerca i prezzi con l'indice
parziale `prices(product_id, store_id) WHERE is_current`: non scorre mai la
tabella dei prezzi.

Regole di serving: le stesse di `lists.py` (`_QUICK_ITEM_BY_ID_SQL`) e di
`scan.py`: prezzo corrente, non in quarantena, sopra il minimo valido, fresco
per la sua catena, promozioni scadute escluse, negozio attivo, e negozio online
(solo se la catena serve la zona) oppure entro il raggio.

ATTENZIONE SQL: nei text() di SQLAlchemy il cast di un parametro va scritto
CAST(:param AS tipo) e mai :param::tipo.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.freshness import fresh_price_sql
from app.core.geo_coverage import unavailable_online_chains

# Come in scan.py, lists.py e products.py: sotto questa soglia il prezzo e' un
# segnaposto o un errore di lettura, non un prezzo.
MIN_VALID_PRICE = 0.10

# Frammento di freschezza e suoi parametri: deterministici, costruiti una volta.
# L'alias "z" e' la zona (vedi sotto), che espone la colonna `slug` della catena.
_FRESH_PARAMS: dict = {}
_FRESH_SQL = fresh_price_sql(_FRESH_PARAMS, price_alias="pr", chain_alias="z")

# `zona`: i negozi che contano per questa posizione, con la distanza calcolata
# una volta sola per negozio. Poi, per ogni prodotto e catena, il prezzo
# corrente piu' basso (a parita' di prezzo il negozio piu' vicino).
_PRICE_CHECK_SQL = text(f"""
    WITH zona AS MATERIALIZED (
        SELECT s.id                            AS store_id,
               s.name                          AS store_name,
               c.id                            AS chain_id,
               c.slug                          AS slug,
               c.name                          AS chain_name,
               (s.external_id LIKE '%-online') AS is_online,
               CASE WHEN s.external_id LIKE '%-online' THEN NULL
                    ELSE ROUND(ST_Distance(
                           s.coordinates::geography,
                           ST_Point(:lng, :lat)::geography
                         )::numeric / 1000, 2)
               END                             AS distance_km
        FROM stores s
        JOIN chains c ON s.chain_id = c.id
        WHERE s.is_active = TRUE
          AND (
                (s.external_id LIKE '%-online' AND NOT (c.slug = ANY(string_to_array(:no_online, ','))))
                OR ST_DWithin(
                     s.coordinates::geography,
                     ST_Point(:lng, :lat)::geography,
                     :radius_m
                   )
              )
    )
    SELECT DISTINCT ON (pr.product_id, z.chain_id)
           pr.product_id::text AS product_id,
           z.slug              AS chain_slug,
           z.chain_name        AS chain_name,
           z.store_name        AS store_name,
           z.is_online         AS is_online,
           z.distance_km       AS distance_km,
           pr.price            AS price,
           pr.scraped_at       AS scraped_at
    FROM zona z
    JOIN prices pr ON pr.store_id = z.store_id AND pr.is_current = TRUE
    WHERE pr.product_id = ANY(CAST(:ids AS uuid[]))
      AND pr.price >= :min_valid_price
      AND NOT pr.quarantined
      AND {_FRESH_SQL}
      -- Una promozione scaduta non e' il prezzo di oggi (stesso calendario
      -- civile italiano di lists.py e price_origin).
      AND (
            pr.promo_expires IS NULL
            OR pr.promo_expires >= (now() AT TIME ZONE 'Europe/Rome')::date
          )
    ORDER BY pr.product_id, z.chain_id, pr.price ASC, z.distance_km ASC NULLS LAST, pr.scraped_at DESC
""")


@dataclass(frozen=True)
class VoceControllo:
    """Una voce da confrontare: prodotto del catalogo, catena dello scontrino, prezzo pagato."""
    product_id: str                 # UUID in forma canonica (minuscolo)
    chain_slug: Optional[str]       # None se la catena dello scontrino non e' nota
    paid_unit_price: float          # > 0


def _scarto(prezzo: float, pagato: float) -> dict:
    """Differenza rispetto al prezzo pagato: in euro e in percentuale."""
    return {
        "delta": round(prezzo - pagato, 2),
        "delta_pct": round((prezzo - pagato) / pagato * 100, 1),
    }


def _ordine(riga: Mapping[str, Any]) -> tuple:
    # Il piu' economico; a parita' un negozio fisico vicino prima dell'online.
    distanza = riga["distance_km"]
    return (
        float(riga["price"]),
        1 if riga["is_online"] else 0,
        float(distanza) if distanza is not None else float("inf"),
        riga["chain_slug"] or "",
    )


def _voce(voce: VoceControllo, righe: list[Mapping[str, Any]]) -> dict:
    stessa = None
    migliore = None
    if righe:
        della_catena = [r for r in righe if voce.chain_slug and r["chain_slug"] == voce.chain_slug]
        if della_catena:
            r = min(della_catena, key=_ordine)
            prezzo = float(r["price"])
            stessa = {
                "price": prezzo,
                "scraped_at": r["scraped_at"],
                **_scarto(prezzo, voce.paid_unit_price),
            }
        r = min(righe, key=_ordine)
        prezzo = float(r["price"])
        distanza = r["distance_km"]
        migliore = {
            "price": prezzo,
            "chain_name": r["chain_name"],
            "chain_slug": r["chain_slug"],
            "store_name": r["store_name"],
            "distance_km": float(distanza) if distanza is not None else None,
            "is_online": bool(r["is_online"]),
            **_scarto(prezzo, voce.paid_unit_price),
        }
    return {"product_id": voce.product_id, "same_chain": stessa, "best_nearby": migliore}


async def confronta_prezzi(
    db: AsyncSession,
    *,
    lat: float,
    lng: float,
    radius_km: float,
    voci: list[VoceControllo],
) -> list[dict]:
    """
    Una voce in uscita per ogni voce in ingresso, nello stesso ordine:
        {"product_id", "same_chain": {...}|None, "best_nearby": {...}|None}

    I prodotti ripetuti costano una volta sola: alla query arrivano gli id
    senza doppioni.
    """
    if not voci:
        return []
    params = {
        "ids": sorted({v.product_id for v in voci}),
        "lat": lat,
        "lng": lng,
        "radius_m": radius_km * 1000,
        "min_valid_price": MIN_VALID_PRICE,
        # Catene con spesa online che non servono questa zona (Esselunga in
        # Sardegna): senza questo filtro comparirebbero a centinaia di km.
        "no_online": unavailable_online_chains(lat, lng),
        **_FRESH_PARAMS,
    }
    righe = (await db.execute(_PRICE_CHECK_SQL, params)).mappings().all()
    per_prodotto: dict[str, list[Mapping[str, Any]]] = {}
    for riga in righe:
        per_prodotto.setdefault(str(riga["product_id"]).lower(), []).append(riga)
    return [_voce(v, per_prodotto.get(v.product_id, [])) for v in voci]
