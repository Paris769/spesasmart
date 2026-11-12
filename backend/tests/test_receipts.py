import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import anthropic
import httpx
import pytest
from fastapi import HTTPException, UploadFile
from starlette.datastructures import Headers

from app.api.v1.endpoints import purchases, receipts
from app.core.config import settings


@pytest.fixture(autouse=True)
def ocr_state(monkeypatch):
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "chiave-fittizia")
    monkeypatch.setattr(settings, "OCR_MAX_REQUESTS_PER_HOUR", 10)
    monkeypatch.setattr(receipts, "_ocr_slots", asyncio.Semaphore(1))
    monkeypatch.setattr(receipts, "_ocr_requests", receipts.deque())


@pytest.fixture
def upload():
    file = UploadFile(filename="scontrino.png", file=io.BytesIO(b"immagine-fittizia"),
                      headers=Headers({"content-type": "image/png"}))
    file.read = AsyncMock(wraps=file.read)
    return file


@pytest.fixture
def fake_client(monkeypatch):
    message = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(
        type="text", text=json.dumps({"items": [{"name": "Latte", "quantity": 1, "unit_price": 1.25, "total_price": 1.25}]})
    )])
    client = SimpleNamespace(messages=SimpleNamespace(create=AsyncMock(return_value=message)))
    context = AsyncMock()
    context.__aenter__.return_value = client
    constructor = Mock(return_value=context)
    monkeypatch.setattr(anthropic, "AsyncAnthropic", constructor)
    return SimpleNamespace(client=client, constructor=constructor, context=context, message=message)


@pytest.fixture
def catalog_db():
    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: None))
    return db


def assert_status(code, coroutine):
    with pytest.raises(HTTPException) as error:
        asyncio.run(coroutine)
    assert error.value.status_code == code
    assert "segreto-sensibile" not in error.value.detail
    return error.value


def test_missing_key_before_upload_or_client(monkeypatch, upload, fake_client, forbidden_db):
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    assert_status(503, receipts._parse_cloud_receipt(upload, forbidden_db))
    upload.read.assert_not_called()
    fake_client.constructor.assert_not_called()


@pytest.mark.parametrize("email", [None, "altrui@example.invalid"])
def test_parse_only_no_purchase_insert(monkeypatch, email, upload, fake_client, catalog_db):
    monkeypatch.setattr(receipts, "require_cloud_ocr", lambda: None)
    insert = AsyncMock(side_effect=AssertionError("Salvataggio vietato"))
    monkeypatch.setattr(purchases, "insert_purchase", insert)
    result = asyncio.run(receipts.parse_receipt(file=upload, email=email, db=catalog_db))
    assert result["purchase_id"] is None
    assert result["items_count"] == 1
    assert result["items"][0]["name"] == "Latte"
    insert.assert_not_called()
    catalog_db.commit.assert_not_called()
    catalog_db.rollback.assert_not_called()
    for call in catalog_db.execute.call_args_list:
        assert str(call.args[0]).lstrip().startswith("SELECT")
        assert "FROM products" in str(call.args[0])
    fake_client.constructor.assert_called_once_with(api_key="chiave-fittizia", timeout=settings.OCR_TIMEOUT_SECONDS, max_retries=0)
    fake_client.context.__aexit__.assert_awaited_once()
    upload.read.assert_awaited_once_with(receipts.MAX_UPLOAD_BYTES + 1)


def test_discount_handling_unchanged(upload, fake_client, catalog_db):
    fake_client.message.content[0].text = json.dumps({"items": [
        {"name": "Sconto", "total_price": -0.5, "is_discount": True},
    ]})
    result = asyncio.run(receipts._parse_cloud_receipt(upload, catalog_db))
    assert result["items"] == []
    catalog_db.execute.assert_not_called()


@pytest.mark.parametrize("payload", [
    [], None, "testo", 3, {}, {"items": "latte"}, {"items": [None]}, {"items": ["latte"]},
    {"items": [{}]}, {"items": [{"name": " "}]}, {"items": [{"name": 123}]},
    {"items": [{"name": "Latte", "quantity": -1}]},
    {"items": [{"name": "Latte", "unit_price": "1.25"}]},
    {"items": [{"name": "Latte", "unit_price": float("nan")}]},
    {"items": [], "purchase_date": "2026-99-99"}, {"items": [], "total_amount": float("inf")},
])
def test_malformed_structure(payload, upload, fake_client, forbidden_db):
    fake_client.message.content[0].text = json.dumps(payload)
    assert_status(502, receipts._parse_cloud_receipt(upload, forbidden_db))
    forbidden_db.execute.assert_not_called()


@pytest.mark.parametrize("text", ["{", "segreto-sensibile", "```json\n{}", ""])
def test_malformed_json_is_normalized(text, upload, fake_client, forbidden_db):
    fake_client.message.content[0].text = text
    assert_status(502, receipts._parse_cloud_receipt(upload, forbidden_db))


def test_truncated_response_rejected(upload, fake_client, forbidden_db):
    fake_client.message.stop_reason = "max_tokens"
    assert_status(502, receipts._parse_cloud_receipt(upload, forbidden_db))


@pytest.mark.parametrize("kind,status", [("timeout", 504), ("quota", 429), ("provider", 502), ("sdk_timeout", 504)])
def test_external_errors_normalized(kind, status, upload, fake_client, forbidden_db):
    request = httpx.Request("POST", "https://ocr.invalid")
    errors = {
        "timeout": asyncio.TimeoutError("segreto-sensibile"),
        "quota": anthropic.RateLimitError("segreto-sensibile", response=httpx.Response(429, request=request), body=None),
        "provider": RuntimeError("segreto-sensibile"),
        "sdk_timeout": anthropic.APITimeoutError(request=request),
    }
    fake_client.client.messages.create.side_effect = errors[kind]
    assert_status(status, receipts._parse_cloud_receipt(upload, forbidden_db))
    forbidden_db.execute.assert_not_called()
    fake_client.context.__aexit__.assert_awaited_once()


def test_real_wait_timeout_cancels_call(monkeypatch, upload, fake_client, forbidden_db):
    monkeypatch.setattr(settings, "OCR_TIMEOUT_SECONDS", 0.01)
    cancelled = []
    async def wait_forever(**kwargs):
        try:
            await asyncio.Future()
        finally:
            cancelled.append(True)
    fake_client.client.messages.create.side_effect = wait_forever
    assert_status(504, receipts._parse_cloud_receipt(upload, forbidden_db))
    assert cancelled == [True]


def test_global_quota_without_email(upload, fake_client, forbidden_db):
    receipts._ocr_requests.extend([receipts.time.monotonic()] * settings.OCR_MAX_REQUESTS_PER_HOUR)
    assert_status(429, receipts._parse_cloud_receipt(upload, forbidden_db))
    upload.read.assert_not_called()
    fake_client.constructor.assert_not_called()


def test_expired_quota_released(upload, fake_client, catalog_db):
    receipts._ocr_requests.extend([receipts.time.monotonic() - 3601] * settings.OCR_MAX_REQUESTS_PER_HOUR)
    assert asyncio.run(receipts._parse_cloud_receipt(upload, catalog_db))["purchase_id"] is None


def test_upload_bounded(monkeypatch, upload, fake_client, forbidden_db):
    monkeypatch.setattr(receipts, "MAX_UPLOAD_BYTES", 10)
    assert_status(413, receipts._parse_cloud_receipt(upload, forbidden_db))
    upload.read.assert_awaited_once_with(11)
    assert upload.file.tell() == 11
    fake_client.constructor.assert_not_called()


@pytest.mark.parametrize("mime,data", [("image/heic", b"x"), ("image/png", b"")])
def test_unsupported_or_empty_upload(mime, data, fake_client, forbidden_db):
    upload = UploadFile(filename="file", file=io.BytesIO(data), headers=Headers({"content-type": mime}))
    assert_status(400, receipts._parse_cloud_receipt(upload, forbidden_db))
    fake_client.constructor.assert_not_called()


def test_concurrency_rejects_before_upload(upload, fake_client, catalog_db):
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        async def pending(**kwargs):
            started.set()
            await release.wait()
            return fake_client.message
        fake_client.client.messages.create.side_effect = pending
        first = asyncio.create_task(receipts._parse_cloud_receipt(upload, catalog_db))
        await started.wait()
        second_upload = AsyncMock(content_type="image/png")
        try:
            with pytest.raises(HTTPException) as error:
                await receipts._parse_cloud_receipt(second_upload, catalog_db)
            assert error.value.status_code == 429
            second_upload.read.assert_not_called()
        finally:
            release.set()
            await first
    asyncio.run(scenario())
