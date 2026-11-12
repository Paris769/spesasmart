"""YAML, coda comune, matrice e ingressi manuali/schedulati."""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from scraping.guardian import DbHealth, check_db, heal

ROOT = Path(__file__).resolve().parents[2]
NAMES = ("cosicomodo", "scraper", "flyers", "guardian")


def workflow(name):
    return yaml.load((ROOT / ".github/workflows" / f"{name}.yml").read_text(encoding="utf-8"),
                     Loader=yaml.BaseLoader)


@pytest.mark.parametrize("name", NAMES)
def test_coda_comune_schedule_manuale_e_dipendenze(name):
    data = workflow(name)
    assert data["concurrency"] == dict(group="spesasmart-db-writers",
                                       **{"cancel-in-progress": "false", "queue": "max"})
    assert data["on"]["schedule"]
    assert "workflow_dispatch" in data["on"]
    jobs = data["jobs"]
    def visit(job, path):
        assert job not in path, "Dipendenza circolare"
        needs = jobs[job].get("needs", [])
        for parent in [needs] if isinstance(needs, str) else needs:
            assert parent in jobs
            visit(parent, path + [job])
    for name, job in jobs.items():
        assert "concurrency" not in job  # evita deadlock con il gruppo del workflow
        visit(name, [])


def test_dedup_solo_notturno_e_parallelismo_esplicito():
    cosi = workflow("cosicomodo")
    assert "dedup" not in str(cosi).lower()
    nightly = workflow("scraper")
    assert nightly["jobs"]["catene"]["needs"] == "pulizia"
    assert nightly["jobs"]["unifica"]["needs"] == "catene"
    assert nightly["jobs"]["catene"]["strategy"]["max-parallel"] == "4"
    assert nightly["jobs"]["catene"]["strategy"]["fail-fast"] == "false"
    assert "--chain dedup" in str(nightly["jobs"]["unifica"])


def test_guardian_decide_dal_cron_non_dall_ora_di_avvio():
    guardian = workflow("guardian")
    expression = guardian["jobs"]["guardian"]["steps"][-2]["env"]["GUARDIAN_FULL_CHECK"]
    assert "github.event.schedule" in expression
    assert "0 0 * * *" in expression
    assert len(guardian["on"]["schedule"]) == 2


def test_guardian_ridotto_senza_aggregazioni_prices():
    conn = AsyncMock()
    conn.transaction = MagicMock()
    conn.transaction.return_value.__aenter__ = AsyncMock()
    conn.transaction.return_value.__aexit__ = AsyncMock(return_value=False)
    conn.fetchval.side_effect = [1024 * 1024, 10, 100, 70]
    h = asyncio.run(check_db(conn, full=False))
    assert not h.full_check and h.writable and h.prices_current == 70
    conn.fetch.assert_not_awaited()
    conn.fetchrow.assert_not_awaited()
    for call in conn.fetchval.call_args_list:
        assert "GROUP BY" not in call.args[0]
        assert "count(*) FROM prices" not in call.args[0]


def test_guardian_safe_non_lancia_dedup_ordinario():
    with patch("scraping.dedup_products.dedup", new_callable=AsyncMock) as dedup:
        assert asyncio.run(heal(AsyncMock(), DbHealth(writable=True), [], rescrape=False)) == []
        dedup.assert_not_awaited()


@pytest.mark.parametrize("name", ("images", "images-bulk"))
def test_immagini_nella_coda_comune(name):
    # Anche l'arricchimento immagini scrive su products: stessa coda degli scraper.
    assert workflow(name)["concurrency"] == dict(group="spesasmart-db-writers",
                                                 **{"cancel-in-progress": "false", "queue": "max"})
