import asyncio
from types import SimpleNamespace

from app.api.v1.endpoints import stores


class StoresOnlyDB:
    """Risponde alle due query del riepilogo e controlla che non tocchino prices."""

    def __init__(self, nearby, chains):
        self.results = [nearby, chains]
        self.statements = []

    async def execute(self, statement, params):
        sql = str(statement)
        assert "prices" not in sql.lower()
        self.statements.append((sql, params))
        rows = self.results[len(self.statements) - 1]
        return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: rows))


CHAINS = [
    {"slug": "carrefour", "name": "Carrefour"},
    {"slug": "conad", "name": "Conad"},
    {"slug": "esselunga", "name": "Esselunga"},
    {"slug": "lidl", "name": "Lidl"},
]


def run(db, radius_km=5.0):
    response = SimpleNamespace(headers={})
    return asyncio.run(stores.get_nearby_summary(response, lat=45.46, lng=9.19, radius_km=radius_km, db=db))


def test_riepilogo_per_catena_e_solo_online():
    nearby = [
        {"slug": "lidl", "chain_name": "Lidl", "stores": 3, "nearest_km": 0.42,
         "nearest_name": "Lidl Milano", "nearest_address": "Via Roma 1"},
        {"slug": "conad", "chain_name": "Conad", "stores": 2, "nearest_km": 1.1,
         "nearest_name": "Conad City", "nearest_address": "Via Po 2"},
    ]
    db = StoresOnlyDB(nearby, CHAINS)
    out = run(db, radius_km=3)
    assert out["radius_km"] == 3
    assert [c["slug"] for c in out["chains"]] == ["lidl", "conad"]
    assert out["chains"][0] == {
        "slug": "lidl", "name": "Lidl", "stores": 3, "nearest_km": 0.42,
        "nearest_name": "Lidl Milano", "nearest_address": "Via Roma 1", "prezzi": "offerte",
    }
    assert out["chains"][1]["prezzi"] == "online"
    # Conad e' in zona coi suoi negozi: non va ripetuta fra le "solo online".
    assert [c["slug"] for c in out["online_only"]] == ["carrefour", "esselunga"]
    assert db.statements[0][1]["radius_m"] == 3000


def test_nessun_negozio_in_zona():
    out = run(StoresOnlyDB([], CHAINS))
    assert out["chains"] == []
    assert {c["slug"] for c in out["online_only"]} == {"carrefour", "conad", "esselunga"}


def test_esclude_cataloghi_virtuali():
    db = StoresOnlyDB([], CHAINS)
    run(db)
    sql = db.statements[0][0]
    assert "NOT LIKE '%-online'" in sql and "NOT LIKE '%-offerte'" in sql
