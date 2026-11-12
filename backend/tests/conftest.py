"""Test isolati: nessuna credenziale reale e nessuna connessione esterna."""
import os
import inspect
import socket
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

os.environ.update({
    "APP_ENV": "test",
    "DATABASE_URL": "postgresql+asyncpg://test:test@127.0.0.1:1/test",
    "SECRET_KEY": "chiave-fittizia-esclusiva-dei-test-0123456789",
    "ANTHROPIC_API_KEY": "",
    "PUBLIC_PRICE_REPORTS_ENABLED": "false",
    "CLOUD_OCR_ENABLED": "false",
    "FRONTEND_URL": "",
    "VERCEL_URL": "",
    "CORS_ALLOWED_ORIGINS": "[]",
})
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Connessione di rete vietata nei test")
    original_connect = socket.socket.connect
    def guarded_connect(sock, address):
        # Windows usa TCP locale per la pipe interna dell'event loop.
        caller = inspect.currentframe().f_back
        if caller.f_code is socket.socketpair.__code__:
            return original_connect(sock, address)
        return forbidden(sock, address)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    import asyncpg
    monkeypatch.setattr(asyncpg, "connect", AsyncMock(side_effect=AssertionError("Database reale vietato")))
    monkeypatch.setattr(socket, "create_connection", forbidden)


@pytest.fixture
def forbidden_db():
    return AsyncMock(**{
        "execute.side_effect": AssertionError("Query sensibile vietata"),
        "commit.side_effect": AssertionError("Commit vietato"),
        "rollback.side_effect": AssertionError("Rollback inatteso"),
    })


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from app.db.session import get_db
    from app.main import app

    async def forbidden_db_dependency():
        raise AssertionError("Il ramo disabilitato non deve aprire la sessione")
        yield

    app.dependency_overrides[get_db] = forbidden_db_dependency
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
