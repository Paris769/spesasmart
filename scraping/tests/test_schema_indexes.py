"""Schema emesso dal runner e guardie della procedura indice non eseguita."""
import asyncio
from pathlib import Path
import re

import pytest

from scraping.runner import ensure_schema

ROOT = Path(__file__).resolve().parents[2]
OLD, CANONICAL = "idx_prices_product_store", "idx_prices_current_product_store"


@pytest.mark.parametrize("existing", [
    {OLD: "atteso", CANONICAL: "atteso"}, {OLD: "atteso"},
    {CANONICAL: "atteso"}, {OLD: "diverso", CANONICAL: "atteso"},
])
def test_ensure_schema_ripetuto_non_ricrea_vecchio_e_non_rimuove_indici(existing):
    indexes = dict(existing)
    class Schema:
        async def execute(self, sql):
            assert "DROP INDEX" not in sql and "ALTER INDEX" not in sql
            match = re.search(r"CREATE INDEX IF NOT EXISTS (\w+) (.*)", sql, re.S)
            if match:
                assert match[1] != OLD
                indexes.setdefault(match[1], match[2])
            return "OK"
    async def run():
        await ensure_schema(Schema())
        await ensure_schema(Schema())
    asyncio.run(run())
    assert CANONICAL in indexes
    assert (OLD in indexes) == (OLD in existing)
    for name, definition in existing.items():
        assert indexes[name] == definition


def test_schema_nuovo_usa_solo_canonico():
    schema = (ROOT / "infra/init.sql").read_text(encoding="utf-8")
    assert f"CREATE INDEX {CANONICAL} ON prices(product_id, store_id) WHERE is_current = TRUE;" in schema
    assert f"CREATE INDEX {OLD} " not in schema


def test_procedura_separata_con_controlli_catalogo_e_drop_concorrente():
    inventory = (ROOT / "infra/indice_prezzi_inventario.sql").read_text(encoding="utf-8")
    intervention = (ROOT / "infra/indice_prezzi_intervento.sql").read_text(encoding="utf-8")
    assert "DROP INDEX" not in inventory
    for field in ("pg_get_indexdef", "pg_get_expr", "indisvalid", "indisready", "indislive",
                  "pg_depend", "pg_constraint", "firma", "atteso"):
        assert field in inventory
    assert "count(DISTINCT firma) = 1" in intervention
    assert "cardinality(dipendenti) = 0" in intervention
    assert "\\if :rimozione_verificata" in intervention
    assert f"DROP INDEX CONCURRENTLY public.{OLD};" in intervention
    assert "CASCADE;" not in intervention
