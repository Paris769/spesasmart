"""Guardie offline per i test scraping: nessun database o host reale."""
import socket

import asyncpg
import httpx
import pytest


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Il test ha tentato una connessione reale")

    monkeypatch.setattr(asyncpg, "connect", forbidden)
    # Su Windows asyncio usa socketpair su loopback per il proprio risveglio.
    # Blocchiamo i client applicativi, lasciando funzionare quel canale interno.
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.setattr(httpx.Client, "send", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
