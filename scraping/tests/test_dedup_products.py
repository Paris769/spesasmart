"""Dedup con connessione fittizia e conteggi limitati ai candidati."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from scraping.dedup_products import _pick_survivor, dedup


def product(n, **changes):
    row = dict(id=UUID(int=n), barcode=f"conad-{n}", name=f"Prodotto {n}",
               brand=None, image_url=None, source="test", is_verified=False,
               created_at=datetime(2020, 1, 1, tzinfo=timezone.utc))
    row.update(changes)
    return row


def connection(products, counts=()):
    conn = AsyncMock()
    async def fetch(sql, *args):
        if "FROM products" in sql:
            return products
        if "FROM prices" in sql:
            assert "WHERE product_id = ANY($1::uuid[])" in sql
            return list(counts)
        if "information_schema" in sql:
            return []
        raise AssertionError(sql)
    conn.fetch.side_effect = fetch
    return conn


@pytest.mark.parametrize("products", [[], [product(1), product(2)]])
@pytest.mark.parametrize("apply", [False, True])
def test_nessun_merge_non_legge_prices(products, apply):
    conn = connection(products)
    assert asyncio.run(dedup(conn, apply=apply)) == 0
    assert not any("prices" in call.args[0] for call in conn.fetch.call_args_list)
    conn.execute.assert_not_awaited()


@pytest.mark.parametrize("group", [
    [product(1, barcode="8000500310427"), product(2, barcode="08000500310427")],
    [product(1, name="Latte intero 1 l", brand="Marca"),
     product(2, name="Latte intero 1 L", brand="MARCA")],
])
def test_gruppi_conteggio_parametrico_solo_coinvolti(group):
    conn = connection(group + [product(99)], [{"product_id": group[1]["id"], "c": 3}])
    assert asyncio.run(dedup(conn)) == 1
    queries = [c for c in conn.fetch.call_args_list if "FROM prices" in c.args[0]]
    assert len(queries) == 1
    assert set(queries[0].args[1]) == {p["id"] for p in group}
    conn.execute.assert_not_awaited()


def test_precedenza_superstite_invariata():
    old = datetime(2020, 1, 1, tzinfo=timezone.utc)
    base = dict(_ean=None, is_verified=False, _price_count=0, created_at=old)
    def wins(**values):
        loser = dict(base, **values.pop("loser", {}))
        winner = dict(base, **values)
        assert _pick_survivor([loser, winner]) is winner
    wins(_ean="8000500310427", loser=dict(is_verified=True, _price_count=100))
    wins(is_verified=True, loser=dict(_price_count=100))
    wins(_price_count=2, loser=dict(_price_count=1))
    wins(loser=dict(created_at=old + timedelta(days=1)))


def test_apply_sceglie_piu_prezzi_e_conta_zero_quando_mancano():
    group = [product(1, barcode="8000500310427"), product(2, barcode="08000500310427")]
    conn = connection(group + [product(99)], [{"product_id": group[1]["id"], "c": 3}])
    conn.transaction = MagicMock()
    conn.transaction.return_value.__aenter__ = AsyncMock()
    conn.transaction.return_value.__aexit__ = AsyncMock(return_value=False)
    assert asyncio.run(dedup(conn, apply=True)) == 1
    deletion = next(c for c in conn.execute.call_args_list if "DELETE FROM products" in c.args[0])
    assert deletion.args[1] == [group[0]["id"]]
    current = next(c for c in conn.execute.call_args_list if "ROW_NUMBER()" in c.args[0])
    assert current.args[1] == [group[1]["id"]]
