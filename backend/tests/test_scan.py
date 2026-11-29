import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api.v1.endpoints import scan
from app.core.barcodes import canonical_barcode
from app.core.config import settings
from app.db.session import get_db


class ReadOnlyDB:
    def __init__(self, product=None, prices=None):
        self.product = product
        self.prices = prices or []
        self.statements = []
        self.commit = AsyncMock(side_effect=AssertionError("Commit vietato"))

    async def execute(self, statement, params):
        sql = str(statement)
        assert sql.lstrip().upper().startswith("SELECT")
        assert not any(word in sql.upper().split() for word in ("INSERT", "UPDATE", "DELETE"))
        self.statements.append((sql, params))
        return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: self.product, all=lambda: self.prices))


@pytest.mark.parametrize("present", [False, True])
def test_get_catalog_only(present):
    product = {"id": "00000000-0000-0000-0000-000000000001", "name": "Latte"} if present else None
    db = ReadOnlyDB(product)
    result = asyncio.run(scan.scan_barcode("8000500310427", lat=45, lng=9, radius_km=5, db=db))
    # Senza barcode nel prodotto la scheda Open Food Facts non si cerca.
    assert result["product"] == ({**product, "facts": None} if present else None)
    assert result["prices"] == []
    if not present:
        assert result["message"] == "Prodotto non trovato"
    assert len(db.statements) == (2 if present else 1)
    db.commit.assert_not_called()


@pytest.mark.parametrize("code", ["8000500310428", "eurospin-12345", "conad-8000500310427", "2000000000008", "abcd8000500310427", "８０００５００３１０４２７"])
def test_invalid_barcode_never_queries(code, forbidden_db):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as error:
        asyncio.run(scan.scan_barcode(code, lat=45, lng=9, radius_km=5, db=forbidden_db))
    assert error.value.status_code == 422
    forbidden_db.execute.assert_not_called()


@pytest.mark.parametrize("code,expected", [
    ("8000500310427", "8000500310427"),
    ("036000291452", "0036000291452"),
    ("08000500310427", "8000500310427"),
    ("96385074", "0000096385074"),
])
def test_standard_gtin_normalization(code, expected):
    assert canonical_barcode(code) == expected


def test_scanner_http_known_and_unknown():
    app = FastAPI()
    app.include_router(scan.router)
    db = ReadOnlyDB()
    async def fake_db():
        yield db
    app.dependency_overrides[get_db] = fake_db
    with TestClient(app) as client:
        response = client.get("/scan/8000500310427?lat=45&lng=9")
        assert response.status_code == 200
        assert response.json()["product"] is None
        response = client.get("/scan/8000500310428?lat=45&lng=9")
        assert response.status_code == 422
    assert len(db.statements) == 1


@pytest.mark.parametrize("price", [0.01, 0, -1, float("nan"), float("inf"), -float("inf"), 10000])
def test_invalid_report_amount(price):
    with pytest.raises(ValidationError):
        scan.PriceSubmit(store_id="00000000-0000-0000-0000-000000000001", price=price)


def test_invalid_report_store():
    with pytest.raises(ValidationError):
        scan.PriceSubmit(store_id="negozio-inventato", price=1)


def test_minimum_report_price_ignores_client_identity():
    body = scan.PriceSubmit(store_id="00000000-0000-0000-0000-000000000001", price=scan.MIN_VALID_PRICE,
                            user_id="vittima")
    assert body.price == scan.MIN_VALID_PRICE
    assert "user_id" not in body.model_dump()


@pytest.mark.parametrize("enabled", [False, True])
def test_report_cannot_modify_scraped_price(client, monkeypatch, enabled):
    monkeypatch.setattr(settings, "PUBLIC_PRICE_REPORTS_ENABLED", enabled)
    for price in (0.01, 1.25):
        response = client.post("/api/v1/scan/8000500310427/price", json={
            "store_id": "00000000-0000-0000-0000-000000000001", "price": price, "user_id": "vittima",
        })
        assert response.status_code == 503


def test_no_legacy_price_writer_retained():
    import inspect
    source = inspect.getsource(scan)
    assert "UPDATE prices" not in source
    assert "INSERT INTO" not in source
    assert "commit(" not in source
    assert "httpx" not in source


def test_unknown_store_still_cannot_write(client, monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_PRICE_REPORTS_ENABLED", True)
    response = client.post("/api/v1/scan/8000500310427/price", json={
        "store_id": "ffffffff-ffff-ffff-ffff-ffffffffffff", "price": 1.25,
    })
    assert response.status_code == 503
