import asyncio

import pytest

from app.core.config import Settings, settings
from app.services import assistant_tools


@pytest.mark.parametrize("method,url", [
    ("GET", "/purchases"), ("GET", "/purchases/"),
    ("GET", "/purchases/last?email=altrui@example.invalid"),
    ("GET", "/purchases/123?email=altrui@example.invalid"),
    ("POST", "/purchases/"), ("DELETE", "/purchases/123"),
    ("GET", "/watches/"), ("POST", "/watches"), ("DELETE", "/watches/123"),
    ("GET", "/recurring/"), ("POST", "/recurring"),
    ("PUT", "/recurring/123"), ("DELETE", "/recurring/123"),
    ("GET", "/lists/"), ("POST", "/lists/"), ("GET", "/lists/123"),
    ("POST", "/lists/123/items"), ("DELETE", "/lists/123/items/456"),
    ("POST", "/lists/123/optimize"), ("POST", "/assistant/chat"),
    ("POST", "/agent/parse"),
])
def test_personal_routes_block_before_database(client, method, url):
    response = client.request(method, "/api/v1" + url, json={})
    assert response.status_code == 503
    assert "temporaneamente non disponibile" in response.json()["detail"]


def test_token_does_not_reopen_unowned_history(client):
    response = client.get("/api/v1/purchases/?email=altrui@example.invalid",
                          headers={"Authorization": "Bearer token-arbitrario"})
    assert response.status_code == 503


@pytest.mark.parametrize("enabled", [False, True])
def test_cloud_flag_or_key_cannot_enable_anonymous_calls(client, monkeypatch, enabled):
    monkeypatch.setattr(settings, "CLOUD_OCR_ENABLED", enabled)
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "chiave-fittizia")
    response = client.post("/api/v1/receipts/parse", files={"file": ("test.png", b"x", "image/png")})
    assert response.status_code == 503


@pytest.mark.parametrize("name", ["get_last_purchase", "save_recurring_list"])
def test_personal_tools_block_arbitrary_email(name, forbidden_db):
    args = {"email": "altrui@example.invalid", "items": [{"name": "Latte"}]}
    direct = asyncio.run(assistant_tools.TOOL_FUNCS[name](forbidden_db, args))
    routed = asyncio.run(assistant_tools.run_tool(forbidden_db, name, args))
    assert not direct["ok"] and not routed["ok"]
    assert "temporaneamente" in routed["summary"]
    forbidden_db.execute.assert_not_called()
    forbidden_db.commit.assert_not_called()


def test_flags_default_off(monkeypatch):
    monkeypatch.delenv("PUBLIC_PRICE_REPORTS_ENABLED")
    monkeypatch.delenv("CLOUD_OCR_ENABLED")
    config = Settings(_env_file=None)
    assert not config.PUBLIC_PRICE_REPORTS_ENABLED and not config.CLOUD_OCR_ENABLED
    assert Settings.model_fields["PUBLIC_PRICE_REPORTS_ENABLED"].default is False
    assert Settings.model_fields["CLOUD_OCR_ENABLED"].default is False


def test_personal_http_routes_all_have_gate():
    from app.main import app
    from app.core.feature_gates import block_personal_features
    for route in app.routes:
        path = getattr(route, "path", "")
        if any(path.startswith("/api/v1/" + prefix) for prefix in
               ("purchases", "watches", "recurring", "assistant", "agent", "lists")):
            if path == "/api/v1/lists/optimize-quick":
                continue
            assert any(dep.call is block_personal_features for dep in route.dependant.dependencies), path
