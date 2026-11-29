"""Dati prodotto da Open Food Facts (tabella separata `product_facts`, ODbL).

Lettura per chiave primaria, una riga: costa nulla al database. Se la tabella
non c'e' o la query fallisce si risponde senza scheda (None), mai con errore:
la pagina prodotto non deve cadere per un dato accessorio.
"""
from typing import Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ATTRIBUZIONE = "(c) Open Food Facts contributors, licenza ODbL"


async def facts_per_barcode(db: AsyncSession, barcode: Optional[str]) -> Optional[dict]:
    if not barcode:
        return None
    try:
        async with db.begin_nested():
            res = await db.execute(
                text("""
                    SELECT nutriscore_grade, nova_group, ecoscore_grade,
                           allergens, additives, off_modified_at
                    FROM product_facts WHERE barcode = :b
                """),
                {"b": barcode},
            )
            row = res.mappings().first()
    except Exception:
        return None
    if not row:
        return None
    dati = dict(row)
    dati["allergens"] = list(dati.get("allergens") or [])
    dati["additives"] = list(dati.get("additives") or [])
    dati["fonte"] = ATTRIBUZIONE
    return dati
