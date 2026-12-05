"""Runner: una catena che non scrive prezzi deve far fallire il job."""
import argparse
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scraping import runner


def avvia(risultati, chain="all", dry_run=False):
    """Esegue main() con run_chain finto; ritorna (catene eseguite, connessione)."""
    conn = AsyncMock()
    eseguite = []

    async def fake_run_chain(_conn, name, _args):
        eseguite.append(name)
        return risultati.get(name)

    args = argparse.Namespace(chain=chain, dry_run=dry_run, discover_only=False)
    with patch.object(runner, "DB_URL", "postgresql://finto"), \
         patch.object(runner, "prepare_connection", AsyncMock(return_value=conn)), \
         patch.object(runner, "run_chain", fake_run_chain):
        try:
            asyncio.run(runner.main(args))
            esito = None
        except SystemExit as exc:
            esito = exc.code
    return esito, eseguite, conn


def test_zero_prezzi_esce_con_errore():
    esito, _, conn = avvia({"eurospin": 0}, chain="eurospin")
    assert esito not in (None, 0) and "eurospin" in str(esito)
    conn.close.assert_awaited()


def test_prezzi_scritti_esce_pulito():
    assert avvia({"eurospin": 310}, chain="eurospin")[0] is None


@pytest.mark.parametrize("chain", ["famila", "prune", "dedup", "images"])
def test_job_che_non_scrivono_prezzi_restano_verdi(chain):
    assert avvia({}, chain=chain)[0] is None


def test_dry_run_non_fallisce():
    assert avvia({"conad": 0}, chain="conad", dry_run=True)[0] is None


def test_run_completo_prosegue_e_segnala_tutte_le_catene_vuote():
    buone = dict.fromkeys(["esselunga", "eurospin", "iper", "coop", "pam",
                           "penny", "aldi", "lidl", "md"], 5)
    esito, eseguite, _ = avvia({**buone, "conad": 0, "carrefour": 0})
    assert eseguite[0] == "prune" and eseguite[-1] == "dedup"
    assert {"famila", "md", "lidl"} <= set(eseguite)  # nessuna catena saltata
    assert "conad" in str(esito) and "carrefour" in str(esito)
    assert "eurospin" not in str(esito)


def spider_finto(**metodi):
    return MagicMock(return_value=MagicMock(**{k: AsyncMock(return_value=v)
                                               for k, v in metodi.items()}))


def test_famila_solo_discovery_ritorna_none_anche_con_zero_negozi():
    with patch.object(runner, "FamilaSpider", spider_finto(discover_stores=0)):
        assert asyncio.run(runner.run_famila(AsyncMock(), False, False)) is None


def test_eurospin_ritorna_i_prezzi_e_none_in_discovery():
    with patch.object(runner, "EurospinSpider", spider_finto(run=0, discover_stores=7)):
        assert asyncio.run(runner.run_eurospin(AsyncMock(), False, False)) == 0
        assert asyncio.run(runner.run_eurospin(AsyncMock(), False, True)) is None


@pytest.mark.parametrize("nome", ["Aldi", "Coop", "Iper", "Lidl", "Md", "Pam", "Penny"])
def test_spider_a_batch_riportano_il_conteggio(nome):
    modulo = __import__(f"scraping.spiders.{nome.lower()}_spider", fromlist=["x"])
    spider = getattr(modulo, f"{nome}Spider")(None, AsyncMock())
    spider.scrape_prices = AsyncMock(return_value=42)
    assert asyncio.run(spider.run()) == 42
