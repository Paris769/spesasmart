"""Retention a batch e VACUUM solo su richiesta esplicita."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from scraping.prune import _BATCH, prune_prices


@pytest.mark.parametrize("statuses,total", [(["DELETE 0"], 0), (["DELETE 12"], 12),
    ([f"DELETE {_BATCH}", "DELETE 3"], _BATCH + 3)])
def test_default_senza_vacuum_e_senza_lotto_vuoto(monkeypatch, statuses, total):
    monkeypatch.delenv("PRUNE_VACUUM_ENABLED", raising=False)
    conn = AsyncMock()
    conn.execute.side_effect = statuses
    assert asyncio.run(prune_prices(conn, days=30)) == total
    assert conn.execute.await_count == len(statuses)
    for call in conn.execute.call_args_list:
        assert "LIMIT 20000" in call.args[0]
        assert call.args[1:] == (30,)
        assert "VACUUM" not in call.args[0]


@pytest.mark.parametrize("flag", ["0", "false", "", "invalid"])
def test_flag_spento(monkeypatch, flag):
    monkeypatch.setenv("PRUNE_VACUUM_ENABLED", flag)
    conn = AsyncMock()
    conn.execute.return_value = "DELETE 1"
    assert asyncio.run(prune_prices(conn)) == 1
    assert conn.execute.await_count == 1


@pytest.mark.parametrize("flag", ["1", "true", " YES ", "on"])
def test_vacuum_abilitato(monkeypatch, flag):
    monkeypatch.setenv("PRUNE_VACUUM_ENABLED", flag)
    conn = AsyncMock()
    conn.execute.side_effect = ["DELETE 1", "VACUUM"]
    assert asyncio.run(prune_prices(conn)) == 1
    assert conn.execute.call_args.args == ("VACUUM (ANALYZE) prices",)


def test_zero_cancellazioni_anche_con_flag_attivo(monkeypatch):
    monkeypatch.setenv("PRUNE_VACUUM_ENABLED", "true")
    conn = AsyncMock()
    conn.execute.return_value = "DELETE 0"
    assert asyncio.run(prune_prices(conn)) == 0
    assert conn.execute.await_count == 1


def test_errore_vacuum_non_perde_conteggio(monkeypatch, caplog):
    monkeypatch.setenv("PRUNE_VACUUM_ENABLED", "true")
    conn = AsyncMock()
    conn.execute.side_effect = ["DELETE 7", RuntimeError("vacuum fallito")]
    assert asyncio.run(prune_prices(conn)) == 7
    assert "VACUUM saltato" in caplog.text
