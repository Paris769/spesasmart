"""Eurospin: elenco offerte del nuovo sito (eurospin.com), redirect e paginazione."""
import asyncio
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from scraping.spiders import eurospin_spider
from scraping.spiders.eurospin_spider import EurospinSpider, _effective_price

# Estratto reale della prima pagina (12 card + la card vuota del <template>).
PAGE = (Path(__file__).parent / "fixtures" / "eurospin_prodotti_p1.html").read_text(
    encoding="utf-8")


def products():
    return {p["barcode"]: p for p in EurospinSpider(None, None)._parse_products(PAGE)}


def test_legge_le_card_e_salta_il_template():
    found = products()
    assert len(found) == 12
    assert all(p["name"] and p["price"] > 0 and p["promo_expires"] for p in found.values())
    assert all(p["image_url"].startswith("https://") for p in found.values())


def test_offerta_con_prezzo_pieno():
    p = products()["eurospin_13797101"]
    assert (p["name"], p["brand"]) == ("Lenticchie verdi giganti", "DELIZIE DAL SOLE")
    assert (p["price"], p["original_price"], p["price_per_unit"]) == (0.89, 1.09, 1.78)
    assert p["promo_label"] == "Offerta -18%"
    assert p["promo_expires"] == date(2026, 12, 9)


def test_offerta_family_dichiara_la_carta():
    p = products()["eurospin_10429801"]
    assert (p["price"], p["original_price"]) == (0.35, 0.49)
    assert p["promo_label"] == "Offerta -29% (con carta)"


def test_quantita_limitata_senza_prezzo_pieno():
    p = products()["eurospin_18658301"]
    assert p["price"] == 1.69
    assert p["original_price"] is None and p["promo_label"] is None


def test_codice_dal_link_se_manca_l_identificativo():
    html = PAGE.replace('data-identifier="EUS-COD-10280001-18658301"', 'data-identifier=""')
    found = {p["barcode"] for p in EurospinSpider(None, None)._parse_products(html)}
    assert "eurospin_18658301" in found and len(found) == 12


def test_pagine_e_url():
    spider = EurospinSpider(None, None)
    assert spider._total_pages(PAGE) == 26
    assert spider._total_pages("<html></html>") == 1
    assert "page=" not in spider._page_url(1)
    assert spider._page_url(3).startswith(
        "https://www.eurospin.com/it-it/prodotti/?page=3&by_typeOffer=offerta")


def test_pagina_senza_card_non_inventa_prodotti():
    # La vecchia /promozioni/ ora porta al volantino, che non ha prezzi.
    assert EurospinSpider(None, None)._parse_products(
        "<html><body><a class='sn_promo_grid_item'>x</a></body></html>") == []


def test_get_segue_i_redirect():
    client = MagicMock()
    client.get = AsyncMock(return_value=MagicMock(status_code=200, text="ok"))
    assert asyncio.run(EurospinSpider(client, None)._get("https://esempio/")) == "ok"
    assert client.get.await_args.kwargs["follow_redirects"] is True


def spider_con_pagine(monkeypatch, pages):
    conn = AsyncMock()
    conn.fetch.return_value = []
    spider = EurospinSpider(None, conn, dry_run=True)
    urls = []

    async def fake_get(url):
        urls.append(url)
        return pages[len(urls) - 1] if len(urls) <= len(pages) else None

    monkeypatch.setattr(spider, "_get", fake_get)
    return spider, urls


def test_run_scorre_le_pagine_e_conta_una_volta_sola(monkeypatch):
    monkeypatch.setattr(eurospin_spider, "MAX_PAGES", 3)
    # Pagina 2 uguale alla 1 (stessi prodotti), pagina 3 non scaricata.
    spider, urls = spider_con_pagine(monkeypatch, [PAGE, PAGE])
    assert asyncio.run(spider.run()) == 12
    assert len(urls) == 3 and "page=2" in urls[1] and "page=3" in urls[2]


@pytest.mark.parametrize("first", [None, "<html><body>manutenzione</body></html>"])
def test_run_senza_prodotti_ritorna_zero(monkeypatch, first):
    spider, urls = spider_con_pagine(monkeypatch, [first])
    assert asyncio.run(spider.run()) == 0
    assert len(urls) == 1


def test_run_senza_negozi_ritorna_zero():
    conn = AsyncMock()
    conn.fetch.return_value = []
    assert asyncio.run(EurospinSpider(None, conn).run()) == 0


def test_scadenza_della_card_vince_su_quella_ereditata():
    card, old = date(2026, 12, 31), date(2026, 12, 9)
    promo = dict(promo_expires=old, original_price=2.0, promo_label="Volantino")
    state = _effective_price(dict(price=1.0, promo_expires=card), promo)
    assert state["promo_expires"] == card and state["promo_label"] == "Volantino"
    assert _effective_price(dict(price=1.0), promo)["promo_expires"] == old
