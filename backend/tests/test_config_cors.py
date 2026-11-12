import pytest
from jose import JWTError, jwt

from app.core.config import LOCAL_SECRET, Settings, settings
from app.core.security import ALGORITHM, create_access_token, decode_token


@pytest.mark.parametrize("secret", ["", " ", LOCAL_SECRET, " " + LOCAL_SECRET + " "])
@pytest.mark.parametrize("environment", ["production", "staging", "preview"])
def test_nonlocal_never_uses_missing_or_known_secret(secret, environment):
    s = Settings(_env_file=None, APP_ENV=environment, SECRET_KEY=secret)
    assert s.SECRET_KEY != LOCAL_SECRET and len(s.SECRET_KEY) >= 32
    # Ogni processo un segreto diverso: nessuno lo puo' indovinare.
    assert Settings(_env_file=None, APP_ENV=environment, SECRET_KEY=secret).SECRET_KEY != s.SECRET_KEY


@pytest.mark.parametrize("raw", [
    '["https://a.vercel.app", "https://b.vercel.app/"]',
    "https://a.vercel.app,https://b.vercel.app/",
    " https://a.vercel.app , https://b.vercel.app ",
])
def test_cors_origins_from_env_formats(raw, monkeypatch):
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", raw)
    s = Settings(_env_file=None, APP_ENV="test")
    assert s.CORS_ALLOWED_ORIGINS == ["https://a.vercel.app", "https://b.vercel.app"]


def test_default_environment_is_safe():
    assert Settings.model_fields["APP_ENV"].default == "production"
    assert Settings(_env_file=None, APP_ENV="local", SECRET_KEY="").SECRET_KEY == LOCAL_SECRET
    assert Settings(_env_file=None, APP_ENV="production", SECRET_KEY="sicura-fittizia").SECRET_KEY == "sicura-fittizia"


@pytest.mark.parametrize("origin,allowed", [
    ("https://spesasmart.it", True), ("https://www.spesasmart.it", True),
    ("http://localhost:3000", True), ("http://127.0.0.1:3000", True),
    ("https://spesasmart-seven.vercel.app", True),
    ("https://spesasmart.vercel.app", False),
    ("https://spesasmart-imitazione.vercel.app", False),
    ("https://spesasmart.it.evil.invalid", False), ("https://arbitrario.invalid", False),
])
def test_cors_exact_origins(client, origin, allowed):
    response = client.options("/health", headers={
        "Origin": origin, "Access-Control-Request-Method": "GET",
    })
    assert response.status_code == (200 if allowed else 400)
    assert response.headers.get("access-control-allow-origin") == (origin if allowed else None)


def test_preview_must_be_configured_explicitly(monkeypatch):
    import importlib
    from fastapi.testclient import TestClient
    from app import main
    with monkeypatch.context() as patch:
        patch.setattr(settings, "CORS_ALLOWED_ORIGINS", ["https://preview-autorizzata.vercel.app"])
        importlib.reload(main)
        with TestClient(main.app) as client:
            response = client.options("/health", headers={
                "Origin": "https://preview-autorizzata.vercel.app", "Access-Control-Request-Method": "GET",
            })
            assert response.status_code == 200
    importlib.reload(main)


def test_jwt_requires_expiration_and_valid_signature():
    assert decode_token(create_access_token("utente-test")) == "utente-test"
    for claims in ({"sub": "utente-test"}, {"sub": "utente-test", "exp": 1}, {"exp": 9999999999}):
        token = jwt.encode(claims, settings.SECRET_KEY, algorithm=ALGORITHM)
        with pytest.raises(JWTError):
            decode_token(token)
    token = jwt.encode({"sub": "utente-test", "exp": 9999999999}, "altra-chiave", algorithm=ALGORITHM)
    with pytest.raises(JWTError):
        decode_token(token)
