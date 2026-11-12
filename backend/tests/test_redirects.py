import asyncio
from unittest.mock import AsyncMock

import pytest

from app.api.v1.endpoints.affiliate import is_allowed_host
from app.api.v1.endpoints.go import go


@pytest.mark.parametrize("domain", ["penny.it", "aldi.it", "lidl.it", "mdspa.it", "easycoop.com", "famila.it"])
@pytest.mark.parametrize("prefix", ["", "www."])
def test_missing_chain_redirects_allowed(domain, prefix, monkeypatch):
    monkeypatch.delenv("AFFIL_DEFAULT", raising=False)
    url = "https://" + prefix + domain + "/offerte?pagina=1"
    db = AsyncMock()
    result = asyncio.run(go(u=url, chain=None, pid=None, db=db))
    assert result.status_code == 302
    assert result.headers["location"] == url
    db.execute.assert_awaited_once()


@pytest.mark.parametrize("url", [
    "https://penny.it.evil.com", "https://evilpenny.it", "https://penny.it@evil.com",
    "https://nome:password@penny.it", "https://nome@penny.it", "https://@penny.it",
    "javascript:alert(1)", "ftp://penny.it/file", "//penny.it/offerte",
    "https://penny.it:porta/offerte", "https://[penny.it", "https://penny.it:9999",
    "https://penny.it/\\evil", "https://penny.it/\nheader",
])
def test_invalid_destinations_rejected_before_effects(url, forbidden_db):
    result = asyncio.run(go(u=url, chain=None, pid=None, db=forbidden_db))
    assert result.status_code == 400
    forbidden_db.execute.assert_not_called()
    forbidden_db.commit.assert_not_called()


def test_host_boundary():
    assert is_allowed_host("WWW.PENNY.IT")
    assert not is_allowed_host("penny.it.evil.com")
    assert not is_allowed_host("evilpenny.it")
    assert not is_allowed_host(None)
