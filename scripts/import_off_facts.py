"""
Importa da Open Food Facts i dati dei prodotti del nostro catalogo nella
tabella separata `product_facts` (Nutri-Score, NOVA, Eco-Score, allergeni,
additivi).

Fonte: archivio pubblico giornaliero
https://static.openfoodfacts.org/data/en.openfoodfacts.org.products.csv.gz
(~1 GB compresso). Viene letto in streaming e filtrato al volo sui codici a
barre del nostro catalogo: sul disco non si salva nulla.

Licenza ODbL: i dati restano in una tabella a se', mai fusi con i prezzi.
Attribuzione: "(c) Open Food Facts contributors".

Uso:
    python scripts/import_off_facts.py            # importa (upsert)
    python scripts/import_off_facts.py --dry-run  # conta soltanto

Connessione: DATABASE_URL dall'ambiente, altrimenti dal file .db_url.local
(mai stampata).
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import gzip
import io
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import asyncpg

FONTE = "https://static.openfoodfacts.org/data/en.openfoodfacts.org.products.csv.gz"
USER_AGENT = "SpesaSmart/0.1 (importazione catalogo; https://spesasmart-seven.vercel.app)"
VOTI = {"a", "b", "c", "d", "e"}
VOTI_ECO = VOTI | {"a-plus", "f"}
BLOCCO = 2000


def chiave(codice: str) -> str:
    """Codice senza zeri iniziali: '0000080050865' e '80050865' coincidono."""
    return codice.strip().lstrip("0")


def tag(elenco: str, prefisso: bool = True) -> list[str]:
    voci = []
    for v in (elenco or "").split(","):
        v = v.strip()
        if not v:
            continue
        if prefisso and ":" in v:
            v = v.split(":", 1)[1]
        voci.append(v.lower())
    return sorted(set(voci))


def url_database() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        file = Path(__file__).resolve().parents[1] / ".db_url.local"
        url = file.read_text(encoding="utf-8").strip()
    return url.replace("postgresql+asyncpg://", "postgresql://")


def riga_facts(r: dict, nostro: str) -> tuple | None:
    nutri = (r.get("nutriscore_grade") or "").strip().lower()
    eco = (r.get("environmental_score_grade") or "").strip().lower()
    try:
        nova = int(float(r.get("nova_group") or 0))
    except ValueError:
        nova = 0
    allergeni = tag(r.get("allergens", ""))
    additivi = [a.upper() for a in tag(r.get("additives_tags", "")) if a[:1] == "e" and a[1:4].isdigit()]
    nutri = nutri if nutri in VOTI else None
    eco = eco if eco in VOTI_ECO else None
    nova = nova if 1 <= nova <= 4 else None
    if not (nutri or eco or nova or allergeni or additivi):
        return None
    try:
        modificato = datetime.fromtimestamp(int(r.get("last_modified_t") or 0), tz=timezone.utc)
    except (ValueError, OSError):
        modificato = None
    nome = (r.get("product_name") or "").strip()[:300] or None
    return (nostro, nome, nutri, nova, eco, allergeni, additivi, modificato)


async def main(dry_run: bool) -> None:
    conn = await asyncpg.connect(url_database(), statement_cache_size=0)
    try:
        codici = await conn.fetch("SELECT DISTINCT barcode FROM products WHERE barcode IS NOT NULL")
        nostri = {chiave(r["barcode"]): r["barcode"] for r in codici if r["barcode"] and r["barcode"].strip("0")}
        print(f"Codici nel catalogo: {len(nostri)}", flush=True)

        csv.field_size_limit(10_000_000)
        richiesta = urllib.request.Request(FONTE, headers={"User-Agent": USER_AGENT})
        trovati: dict[str, tuple] = {}
        letti = 0
        inizio = time.time()
        with urllib.request.urlopen(richiesta, timeout=120) as risposta:
            testo = io.TextIOWrapper(gzip.GzipFile(fileobj=risposta), encoding="utf-8", errors="replace", newline="")
            for r in csv.DictReader(testo, delimiter="\t", quoting=csv.QUOTE_NONE):
                letti += 1
                if letti % 500_000 == 0:
                    print(f"  letti {letti:,} prodotti OFF, abbinati {len(trovati):,} ({time.time() - inizio:.0f} s)", flush=True)
                nostro = nostri.get(chiave(r.get("code") or ""))
                if not nostro:
                    continue
                riga = riga_facts(r, nostro)
                if riga:
                    trovati[nostro] = riga
        print(f"Letti {letti:,} prodotti OFF; con dati utili per il nostro catalogo: {len(trovati):,}", flush=True)

        if dry_run:
            print("Prova a secco: nessuna scrittura.")
            return

        righe = list(trovati.values())
        async with conn.transaction():
            await conn.execute(
                "CREATE TEMP TABLE off_in (LIKE public.product_facts INCLUDING DEFAULTS) ON COMMIT DROP"
            )
            for i in range(0, len(righe), BLOCCO):
                await conn.copy_records_to_table(
                    "off_in", records=righe[i:i + BLOCCO],
                    columns=["barcode", "product_name", "nutriscore_grade", "nova_group",
                             "ecoscore_grade", "allergens", "additives", "off_modified_at"],
                )
            fatto = await conn.execute("""
                INSERT INTO public.product_facts AS f
                    (barcode, product_name, nutriscore_grade, nova_group, ecoscore_grade,
                     allergens, additives, off_modified_at, imported_at)
                SELECT barcode, product_name, nutriscore_grade, nova_group, ecoscore_grade,
                       allergens, additives, off_modified_at, now()
                FROM off_in
                ON CONFLICT (barcode) DO UPDATE SET
                    product_name = EXCLUDED.product_name,
                    nutriscore_grade = EXCLUDED.nutriscore_grade,
                    nova_group = EXCLUDED.nova_group,
                    ecoscore_grade = EXCLUDED.ecoscore_grade,
                    allergens = EXCLUDED.allergens,
                    additives = EXCLUDED.additives,
                    off_modified_at = EXCLUDED.off_modified_at,
                    imported_at = now()
                WHERE f.off_modified_at IS DISTINCT FROM EXCLUDED.off_modified_at
            """)
        print(f"Scritto: {fatto}")
    finally:
        await conn.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    try:
        asyncio.run(main(a.dry_run))
    except KeyboardInterrupt:
        sys.exit(130)
