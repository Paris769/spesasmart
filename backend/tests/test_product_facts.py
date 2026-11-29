import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

from app.services.product_facts import facts_per_barcode


class FakeDB:
    def __init__(self, row=None, fail=False):
        self.row, self.fail, self.calls = row, fail, []

    @asynccontextmanager
    async def _nested(self):
        yield

    def begin_nested(self):
        return self._nested()

    async def execute(self, sql, params):
        self.calls.append(params)
        if self.fail:
            raise RuntimeError("tabella assente")
        return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: self.row))


def test_nessun_barcode_nessuna_query():
    db = FakeDB()
    assert asyncio.run(facts_per_barcode(db, None)) is None
    assert db.calls == []


def test_scheda_con_attribuzione():
    row = {"nutriscore_grade": "e", "nova_group": 4, "ecoscore_grade": "e",
           "allergens": ["milk"], "additives": ["E322"], "off_modified_at": None}
    out = asyncio.run(facts_per_barcode(FakeDB(row), "8000500398418"))
    assert out["nutriscore_grade"] == "e" and out["allergens"] == ["milk"]
    assert "Open Food Facts" in out["fonte"]


def test_errore_database_non_fa_cadere_la_pagina():
    assert asyncio.run(facts_per_barcode(FakeDB(fail=True), "8000500398418")) is None
