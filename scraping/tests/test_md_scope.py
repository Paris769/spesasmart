"""MD resta sul PV acquisito; nessuna propagazione nazionale o posizione finta."""
import argparse
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest

from scraping.flyers.extract import normalize_md
from scraping.flyers.load import national_store_ids, run
from scraping.spiders.md_spider import MdSpider

PV = dict(pv=dict(citta="Budrio", indirizzo="Via di prova", latitudine="44.54",
                  longitudine="11.53", cap="40054"))


def conn():
    db = AsyncMock()
    db.transaction = MagicMock()
    db.transaction.return_value.__aenter__ = AsyncMock()
    db.transaction.return_value.__aexit__ = AsyncMock(return_value=False)
    return db


@pytest.mark.parametrize("info", [{}, {"latitudine": "nan", "longitudine": "11"},
    {"latitudine": "45", "longitudine": "inf"},
    {"latitudine": "90", "longitudine": "11"}])
def test_coordinate_assenti_o_invalide_non_creano_store(info):
    db = conn()
    assert asyncio.run(MdSpider(None, db).ensure_store({"pv": info})) is None
    db.execute.assert_not_awaited()
    db.fetchval.assert_not_awaited()


@pytest.mark.parametrize("existing", [True, False])
def test_scrive_solo_pv_fisico_e_ritira_virtuale(existing):
    db = conn()
    db.fetchval.side_effect = [7, UUID(int=5)]
    db.fetchrow.return_value = {"id": UUID(int=5)} if existing else None
    assert asyncio.run(MdSpider(None, db).ensure_store(PV)) == str(UUID(int=5))
    lookup = db.fetchrow.call_args
    assert lookup.args[1:] == (7, "md-pv-1")
    assert "md-offerte" not in str(lookup)
    assert any("SET is_active = FALSE" in c.args[0] and "md-offerte" in c.args[0]
               for c in db.execute.call_args_list)
    assert any("SET is_current = FALSE" in c.args[0] and "source IN ('md', 'flyer')" in c.args[0]
               for c in db.execute.call_args_list)
    if not existing:
        inserted = db.fetchval.call_args.args
        assert inserted[-1] == "md-pv-1"
        assert inserted[-3:-1] == (11.53, 44.54)


def test_pv_custom_non_diventa_nazionale():
    db = conn()
    db.fetchval.return_value = 7
    db.fetchrow.return_value = {"id": UUID(int=5)}
    asyncio.run(MdSpider(None, db, pv_id="42").ensure_store(PV))
    assert db.fetchrow.call_args.args[-1] == "md-pv-42"


def test_dry_run_senza_scritture():
    db = conn()
    asyncio.run(MdSpider(None, db, dry_run=True).ensure_store(PV))
    db.execute.assert_not_awaited()
    db.fetchval.assert_not_awaited()


@pytest.mark.parametrize("rows", [[], [{"id": UUID(int=5)}]])
def test_pipeline_md_senza_ripiego_su_altri_negozi(rows):
    db = conn()
    db.fetch.return_value = rows
    ids = asyncio.run(national_store_ids(db, "md", 100))
    assert ids == [str(r["id"]) for r in rows]
    assert db.fetch.await_count == 1
    assert db.fetch.call_args.args[1:] == ("md", "md-pv-1")
    db.fetchrow.assert_not_awaited()


@pytest.mark.parametrize("pv", [None, "42"])
def test_feed_senza_provenienza_bloccato_prima_del_db(tmp_path, pv):
    path = tmp_path / "matched.json"
    path.write_text(json.dumps(dict(chain="md", matches=[dict(flyer_item=dict(pv_id=pv))])),
                    encoding="utf-8")
    args = argparse.Namespace(matched=str(path), chain=None)
    with patch("scraping.flyers.load.db_url", side_effect=AssertionError("Non leggere credenziali")):
        with pytest.raises(SystemExit, match="provenienza"):
            asyncio.run(run(args))


def test_estrazione_trasporta_provenienza_per_match_e_load(tmp_path):
    (tmp_path / "products_fixture.json").write_text(json.dumps(dict(
        pv_id="1", flyer_code="fixture", products=[dict(code="123", name="Latte", price=1.2)])),
        encoding="utf-8")
    items = normalize_md(tmp_path)
    assert len(items) == 1 and items[0]["pv_id"] == "1"
