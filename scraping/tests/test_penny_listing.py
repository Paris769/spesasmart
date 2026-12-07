"""Penny: tile del sito con le classi ecom-ws-*, validità, immagini e run()."""
import asyncio
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from scraping.spiders import penny_spider
from scraping.spiders.penny_spider import PennySpider

# Estratto reale di /categorie/volantino-3-dicembre (6 tile su 30: 2 con
# sconto, 2 PENNYCard, 2 "quantità limitata"), più il link al volantino
# preso da /offerte. Il payload __NUXT_DATA__ è ridotto alle sole immagini
# dei 6 prodotti, con gli indici rinumerati.
PAGE = (Path(__file__).parent / "fixtures" / "penny_volantino_p1.html").read_text(
    encoding="utf-8")
FLYER_URL = "https://www.penny.it/categorie/volantino-3-dicembre"
IN_CORSO = date(2026, 12, 5)


def products(html=PAGE):
    return {p["barcode"]: p for p in PennySpider._parse_products(html)}


def fissa_oggi(monkeypatch, oggi):
    class FakeDate(date):
        @classmethod
        def today(cls):
            return oggi

    monkeypatch.setattr(penny_spider, "date", FakeDate)


def test_legge_i_tile_con_le_classi_nuove():
    found = products()
    assert len(found) == 6
    assert all(p["name"] and p["price"] > 0 for p in found.values())
    assert all(p["product_url"].startswith("https://www.penny.it/prodotto/")
               for p in found.values())


def test_tile_senza_data_test_riconosciuti_dalla_classe():
    # Ripiego: se sparisse data-test resta la classe (nuova o vecchia).
    senza = PAGE.replace('data-test="product-tile"', "")
    assert len(products(senza)) == 6
    vecchie = senza.replace("ecom-ws-product-item-base", "ws-product-item-base")
    assert len(products(vecchie)) == 6


def test_offerta_con_prezzo_barrato():
    p = products()["penny_11121156"]
    assert (p["name"], p["brand"]) == ("Orecchiette", "Le specialità cuor di terra")
    assert (p["price"], p["original_price"], p["price_per_unit"]) == (0.89, 0.99, 1.78)
    assert p["promo_label"] == "-10 %"


def test_prezzo_pennycard_vince_su_quello_senza_carta():
    p = products()["penny_11120480"]
    assert (p["price"], p["original_price"], p["price_per_unit"]) == (0.79, 0.99, 7.9)
    assert p["promo_label"] == "PENNYCard"


def test_quantita_limitata_senza_prezzo_pieno():
    p = products()["penny_11130300"]
    assert p["price"] == 2.29 and p["original_price"] is None
    assert p["promo_label"] == "QUANTITÀ LIMITATA"


def test_validita_letta_da_ogni_tile():
    assert all(
        (p["valid_from"], p["valid_to"]) == (date(2026, 12, 3), date(2026, 12, 16))
        for p in products().values())


def test_immagine_dal_payload_non_dal_segnaposto():
    found = products()
    assert all(p["image_url"].startswith("https://images.cdn.") for p in found.values())
    assert "11-121156" in found["penny_11121156"]["image_url"]


@pytest.mark.parametrize("payload", ["", "non è json", "{}", '[{"slug": 99, "images": true}]'])
def test_payload_assente_o_rotto_non_blocca_i_prezzi(payload):
    start = PAGE.index('id="__NUXT_DATA__">') + len('id="__NUXT_DATA__">')
    html = PAGE[:start] + payload + PAGE[PAGE.index("</script>", start):]
    found = products(html)
    assert len(found) == 6 and all(p["image_url"] is None for p in found.values())


def test_scopre_solo_la_categoria_madre_del_volantino():
    assert PennySpider._discover_flyer_categories(PAGE) == [FLYER_URL]


def test_pagina_senza_tile_non_inventa_prodotti():
    assert PennySpider._parse_products("<html><body>manutenzione</body></html>") == []


def spider_con_pagine(monkeypatch, pages):
    conn = AsyncMock()
    conn.fetchrow.return_value = None
    spider = PennySpider(None, conn, dry_run=True)
    urls = []

    async def fake_get_page(url):
        urls.append(url)
        return pages.get(url)

    monkeypatch.setattr(spider, "_get_page", fake_get_page)
    return spider, urls, conn


def test_run_ritorna_i_prodotti_e_non_scrive_in_dry_run(monkeypatch):
    fissa_oggi(monkeypatch, IN_CORSO)
    captured = {}
    spider, urls, conn = spider_con_pagine(
        monkeypatch, {penny_spider.OFFERS_URL: PAGE, FLYER_URL: PAGE})
    upsert = spider._upsert_products_batch

    async def spy(items, store_id):
        captured["items"] = items
        return await upsert(items, store_id)

    monkeypatch.setattr(spider, "_upsert_products_batch", spy)
    # Stessi 6 prodotti in /offerte e nel volantino: contati una volta sola.
    assert asyncio.run(spider.run()) == 6
    assert urls == [penny_spider.OFFERS_URL, FLYER_URL, FLYER_URL + "?page=2"]
    assert all(p["source"] == "flyer" and p["promo_expires"] == date(2026, 12, 16)
               for p in captured["items"])
    assert captured["items"][0]["promo_label"] == "Volantino Penny -10%"
    conn.execute.assert_not_awaited()
    conn.fetch.assert_not_awaited()


def test_offerte_senza_volantino_portano_la_scadenza(monkeypatch):
    fissa_oggi(monkeypatch, IN_CORSO)
    captured = {}
    senza_link = PAGE.replace("/categorie/volantino-", "/categorie/altro-")
    spider, urls, _ = spider_con_pagine(monkeypatch, {penny_spider.OFFERS_URL: senza_link})

    async def spy(items, store_id):
        captured["items"] = items
        return len(items)

    monkeypatch.setattr(spider, "_upsert_products_batch", spy)
    assert asyncio.run(spider.run()) == 6
    assert urls == [penny_spider.OFFERS_URL, "https://www.penny.it/"]
    assert all(p["source"] == "penny" and p["promo_expires"] == date(2026, 12, 16)
               for p in captured["items"])


@pytest.mark.parametrize("oggi", [date(2026, 12, 2), date(2026, 12, 17)])
def test_promo_future_o_scadute_scartate(monkeypatch, oggi):
    fissa_oggi(monkeypatch, oggi)
    spider, _, _ = spider_con_pagine(
        monkeypatch, {penny_spider.OFFERS_URL: PAGE, FLYER_URL: PAGE})
    assert asyncio.run(spider.run()) == 0


@pytest.mark.parametrize("first", [None, "<html><body>manutenzione</body></html>"])
def test_run_senza_prodotti_ritorna_zero(monkeypatch, first):
    spider, urls, _ = spider_con_pagine(monkeypatch, {penny_spider.OFFERS_URL: first})
    assert asyncio.run(spider.run()) == 0
    assert urls == [penny_spider.OFFERS_URL, "https://www.penny.it/"]
