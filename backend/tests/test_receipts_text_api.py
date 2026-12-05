"""API degli scontrini letti sul telefono: /receipts/parse-text e /receipts/price-check.

Database finto (nessuna connessione): si controlla la forma delle risposte del
contratto 5.3, i limiti, il numero e la forma delle query, e che nulla dello
scontrino finisca nei log o venga salvato.
"""
import asyncio
import logging
import re
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.api.v1.endpoints import receipts_text
from app.services import receipt_price_check

PARSE = "/api/v1/receipts/parse-text"
CHECK = "/api/v1/receipts/price-check"

ID_LATTE = "11111111-1111-1111-1111-111111111111"
ID_PANE = "22222222-2222-2222-2222-222222222222"
ID_ACQUA = "33333333-3333-3333-3333-333333333333"

SCONTRINO = [
    "ESSELUNGA S.P.A.",
    "VIALE PAPINIANO 27 - 20123 MILANO",
    "DOCUMENTO COMMERCIALE",
    "di vendita o prestazione",
    "LATTE PS 1L        1,29 A",
    "PANE COMUNE        1,00 A",
    "SHOPPER BIO        0,10 C",
    "TOTALE COMPLESSIVO 2,39",
    "Pagamento elettronico 2,39",
    "28-11-2026 18:42",
]


def risultato(righe):
    return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: list(righe)))


class DbFinto:
    """Sessione finta: registra le query, risponde con le righe preparate, vieta le scritture."""

    def __init__(self, righe=(), errore=None):
        self.righe, self.errore, self.chiamate = list(righe), errore, []
        self.commit = AsyncMock(side_effect=AssertionError("Commit vietato"))
        self.rollback = AsyncMock(side_effect=AssertionError("Rollback inatteso"))
        self.add = AsyncMock(side_effect=AssertionError("Scrittura vietata"))

    async def execute(self, sql, params=None):
        self.chiamate.append((str(sql), params))
        if self.errore is not None:
            raise self.errore
        return risultato(self.righe)


@pytest.fixture(autouse=True)
def stato_pulito(monkeypatch):
    monkeypatch.setattr(receipts_text, "_richieste_parse", receipts_text.deque())
    monkeypatch.setattr(receipts_text, "_richieste_check", receipts_text.deque())
    monkeypatch.setattr(receipts_text, "_slot_db", asyncio.Semaphore(receipts_text.DB_MAX_CONCURRENCY))
    monkeypatch.setattr(receipts_text, "_in_attesa", 0)


@pytest.fixture
def api():
    """Client con un database finto sostituibile: `api.db = DbFinto(...)`."""
    from app.db.session import get_db
    from app.main import app

    stato = SimpleNamespace(db=DbFinto())

    async def db_finto():
        yield stato.db

    app.dependency_overrides[get_db] = db_finto
    with TestClient(app) as client:
        stato.client = client
        yield stato
    app.dependency_overrides.clear()


@pytest.fixture
def abbinatore(monkeypatch):
    """match_purchase_items finto: LATTE e PANE nel catalogo, il resto no."""
    catalogo = {
        "LATTE PS 1L": {"product_id": ID_LATTE, "product_name": "Latte parzialmente scremato 1 l",
                        "product_brand": "Esselunga", "image_url": "https://img.invalid/latte.jpg",
                        "match_confidence": "fuzzy"},
        "PANE COMUNE": {"product_id": ID_PANE, "product_name": "Pane comune", "product_brand": None,
                        "image_url": None, "match_confidence": "exact"},
    }
    vuoto = {"product_id": None, "product_name": None, "product_brand": None, "image_url": None,
             "match_confidence": "none"}
    finto = AsyncMock(side_effect=lambda db, items: [dict(catalogo.get(i["name"], vuoto)) for i in items])
    monkeypatch.setattr(receipts_text, "match_purchase_items", finto)
    return finto


def sql_corretto(sql: str) -> None:
    # Mai :param::tipo nei text() (SQLAlchemy non lo riconosce come parametro).
    assert not re.search(r":[a-z_]\w*::", sql)
    assert not re.search(r"\b(INSERT|UPDATE|DELETE|MERGE|CREATE|ALTER|DROP|TRUNCATE)\b", sql, re.I)


# ═════════════════════════════════════════════════════════════════════════════
# POST /receipts/parse-text
# ═════════════════════════════════════════════════════════════════════════════

def test_parse_text_forma_del_contratto(api, abbinatore):
    api.db = DbFinto([{"id": ID_LATTE, "barcode": "8000000000017"}, {"id": ID_PANE, "barcode": None}])
    r = api.client.post(PARSE, json={"lines": SCONTRINO})
    assert r.status_code == 200
    out = r.json()
    assert set(out) == {
        "store_name", "store_address", "store_chain", "chain_slug", "purchase_date", "purchase_time",
        "total_amount", "items", "items_count", "sum_items", "total_check", "warnings", "parser_version",
    }
    assert (out["store_chain"], out["chain_slug"]) == ("Esselunga", "esselunga")
    assert (out["purchase_date"], out["purchase_time"]) == ("2026-11-28", "18:42")
    assert out["total_amount"] == 2.39 and out["sum_items"] == 2.39 and out["total_check"] == "ok"
    assert out["items_count"] == 3 and out["parser_version"] == "1"
    for articolo in out["items"]:
        assert set(articolo) == {
            "name", "quantity", "unit_price", "total_price", "discount", "raw", "kind", "barcode",
            "matched_product", "match_confidence",
        }
    latte, pane, shopper = out["items"]
    assert (latte["name"], latte["quantity"], latte["unit_price"], latte["total_price"], latte["discount"]) == (
        "LATTE PS 1L", 1, 1.29, 1.29, 0.0,
    )
    assert latte["raw"] == "LATTE PS 1L        1,29 A"
    assert latte["matched_product"] == {
        "id": ID_LATTE, "name": "Latte parzialmente scremato 1 l", "brand": "Esselunga",
        "image_url": "https://img.invalid/latte.jpg", "barcode": "8000000000017",
    }
    assert latte["match_confidence"] == "fuzzy"
    assert pane["matched_product"]["barcode"] is None and pane["match_confidence"] == "exact"
    assert shopper["matched_product"] is None and shopper["match_confidence"] == "none"
    # Tipo di riga e codice a barre letto sullo scontrino, come li da' il parser.
    assert [a["kind"] for a in out["items"]] == ["product", "product", "bag"]
    assert [a["barcode"] for a in out["items"]] == [None, None, None]


def test_parse_text_riporta_tipo_di_riga_e_codice_a_barre_del_parser(api, monkeypatch):
    articoli = [
        {"name": "ACQUA NATURALE", "quantity": 1, "unit_price": 0.35, "total_price": 0.35, "discount": 0.0,
         "raw": "8001120891234 ACQUA NATURALE 0,35", "kind": "product", "barcode": "8001120891234"},
        {"name": "CAUZIONE", "quantity": 1, "unit_price": 0.1, "total_price": 0.1, "discount": 0.0,
         "raw": "CAUZIONE 0,10", "kind": "deposit", "barcode": None},
    ]
    scontrino = {
        "store_name": None, "store_address": None, "store_chain": None, "chain_slug": None,
        "purchase_date": None, "purchase_time": None, "total_amount": 0.45, "items": articoli,
        "items_count": 2, "sum_items": 0.45, "total_check": "ok", "warnings": [], "parser_version": "1",
    }
    monkeypatch.setattr(receipts_text, "parse_receipt_text", lambda righe: scontrino)
    monkeypatch.setattr(receipts_text, "match_purchase_items", AsyncMock(return_value=[
        {"product_id": None, "product_name": None, "product_brand": None, "image_url": None,
         "match_confidence": "none"},
    ]))
    out = api.client.post(PARSE, json={"lines": ["x"]}).json()
    assert [(a["kind"], a["barcode"]) for a in out["items"]] == [
        ("product", "8001120891234"), ("deposit", None),
    ]


def test_parse_text_non_cerca_nel_catalogo_sacchetti_e_reparti(api, abbinatore):
    api.client.post(PARSE, json={"lines": SCONTRINO})
    (_, cercati), _ = abbinatore.call_args
    assert [c["name"] for c in cercati] == ["LATTE PS 1L", "PANE COMUNE"]


def test_parse_text_una_sola_query_propria_e_per_chiave_primaria(api, abbinatore):
    api.db = DbFinto([])
    api.client.post(PARSE, json={"lines": SCONTRINO})
    assert len(api.db.chiamate) == 1
    sql, params = api.db.chiamate[0]
    sql_corretto(sql)
    assert "ANY(CAST(:ids AS uuid[]))" in sql
    assert params == {"ids": sorted([ID_LATTE, ID_PANE])}
    api.db.commit.assert_not_called()


def test_parse_text_testo_unico_equivale_alle_righe(api, abbinatore):
    da_righe = api.client.post(PARSE, json={"lines": SCONTRINO}).json()
    da_testo = api.client.post(PARSE, json={"text": "\r\n".join(SCONTRINO)}).json()
    assert da_testo == da_righe


def test_parse_text_senza_articoli_non_tocca_il_database(api, abbinatore):
    api.db = DbFinto(errore=AssertionError("Query inutile"))
    r = api.client.post(PARSE, json={"lines": ["ESSELUNGA", "GRAZIE E ARRIVEDERCI"]})
    assert r.status_code == 200
    out = r.json()
    assert out["items"] == [] and out["total_check"] == "unknown"
    assert any("nessun articolo" in w for w in out["warnings"])
    abbinatore.assert_not_called()


def test_parse_text_testo_illeggibile_non_e_un_errore(api, abbinatore):
    r = api.client.post(PARSE, json={"lines": ["@@@ ### !!!", "", "~~~~"]})
    assert r.status_code == 200
    out = r.json()
    assert out["items"] == [] and out["chain_slug"] is None and out["total_amount"] is None
    assert out["warnings"]


def test_parse_text_catalogo_giu_risponde_lo_stesso_e_non_logga_il_contenuto(api, monkeypatch, caplog):
    errore = RuntimeError("SELECT ... LATTE PS 1L segreto-sensibile")
    monkeypatch.setattr(receipts_text, "match_purchase_items", AsyncMock(side_effect=errore))
    with caplog.at_level(logging.DEBUG):
        r = api.client.post(PARSE, json={"lines": SCONTRINO})
    assert r.status_code == 200
    out = r.json()
    assert out["items_count"] == 3
    assert all(a["matched_product"] is None and a["match_confidence"] == "none" for a in out["items"])
    assert any("catalogo non risponde" in w for w in out["warnings"])
    assert "RuntimeError" in caplog.text
    for parola in ("LATTE", "segreto-sensibile", "PAPINIANO"):
        assert parola not in caplog.text


def test_parse_text_tetto_degli_articoli_cercati(api, abbinatore, monkeypatch):
    monkeypatch.setattr(receipts_text, "MAX_MATCHED_ITEMS", 1)
    out = api.client.post(PARSE, json={"lines": SCONTRINO}).json()
    (_, cercati), _ = abbinatore.call_args
    assert len(cercati) == 1
    assert out["items"][1]["matched_product"] is None
    assert any("solo i primi 1 articoli" in w for w in out["warnings"])


@pytest.mark.parametrize("corpo,messaggio", [
    ({}, "Manda le righe dello scontrino in 'lines' oppure il testo intero in 'text'."),
    ({"lines": [], "text": "  "}, "Manda le righe dello scontrino in 'lines' oppure il testo intero in 'text'."),
    ({"lines": ["A 1,00"], "text": "A 1,00"}, "Manda 'lines' oppure 'text', non tutti e due."),
    ({"lines": ["x"] * 401}, "Campo 'lines': troppi elementi, il massimo e' 400."),
    ({"lines": ["x" * 201]}, "Campo 'lines[0]': testo troppo lungo, il massimo e' 200 caratteri."),
    ({"lines": "LATTE 1,29"}, "Campo 'lines' non valido."),
    ({"text": "\n".join(["x"] * 401)}, "Campo 'text': troppe righe, il massimo e' 400."),
    ({"text": "ok\n" + "x" * 201}, "Campo 'text': la riga 2 e' troppo lunga, il massimo e' 200 caratteri."),
])
def test_parse_text_richieste_non_valide(api, abbinatore, corpo, messaggio):
    r = api.client.post(PARSE, json=corpo)
    assert r.status_code == 422
    assert r.json() == {"detail": messaggio}
    abbinatore.assert_not_called()


def test_parse_text_json_rotto(api, abbinatore):
    r = api.client.post(PARSE, content=b"{non json", headers={"content-type": "application/json"})
    assert r.status_code == 422
    assert r.json() == {"detail": "Il corpo della richiesta non e' JSON valido."}


def test_parse_text_corpo_troppo_grande(api, abbinatore):
    enorme = b'{"text": "' + b"x" * (receipts_text.MAX_BODY_BYTES + 10) + b'"}'
    r = api.client.post(PARSE, content=enorme, headers={"content-type": "application/json"})
    assert r.status_code == 413
    abbinatore.assert_not_called()


def test_parse_text_tetto_di_richieste_per_processo(api, abbinatore, monkeypatch):
    monkeypatch.setattr(receipts_text, "PARSE_MAX_REQUESTS_PER_HOUR", 2)
    stati = [api.client.post(PARSE, json={"lines": SCONTRINO}).status_code for _ in range(3)]
    assert stati == [200, 200, 429]
    assert abbinatore.call_count == 2


def test_parse_text_servizio_occupato(api, abbinatore, monkeypatch):
    # tutti i posti occupati e coda piena: 429 subito, senza toccare il database
    monkeypatch.setattr(receipts_text, "_slot_db", asyncio.Semaphore(0))
    monkeypatch.setattr(receipts_text, "_in_attesa", receipts_text.DB_MAX_WAITING)
    r = api.client.post(PARSE, json={"lines": SCONTRINO})
    assert r.status_code == 429
    abbinatore.assert_not_called()


# ═════════════════════════════════════════════════════════════════════════════
# POST /receipts/price-check
# ═════════════════════════════════════════════════════════════════════════════

OGGI = datetime(2026, 11, 28, 6, 0, tzinfo=timezone.utc)


def riga_prezzo(product_id, slug, nome, prezzo, distanza, online=False, negozio=None):
    return {
        "product_id": product_id, "chain_slug": slug, "chain_name": nome,
        "store_name": negozio or f"{nome} punto vendita", "is_online": online,
        "distance_km": distanza, "price": prezzo, "scraped_at": OGGI,
    }


def richiesta(*voci, **extra):
    return {"lat": 45.46, "lng": 9.19, "radius_km": 10, "items": list(voci), **extra}


def voce(product_id, slug, pagato, data="2026-09-03"):
    return {"product_id": product_id, "chain_slug": slug, "paid_unit_price": pagato, "paid_date": data}


def test_price_check_forma_e_ordine_del_contratto(api):
    api.db = DbFinto([
        riga_prezzo(ID_LATTE, "esselunga", "Esselunga", 1.49, 2.1),
        riga_prezzo(ID_LATTE, "carrefour", "Carrefour", 1.19, 3.2),
        riga_prezzo(ID_LATTE, "lidl", "Lidl", 1.19, 5.0),
        riga_prezzo(ID_PANE, "esselunga", "Esselunga", 0.90, None, online=True, negozio="Esselunga online"),
    ])
    r = api.client.post(CHECK, json=richiesta(
        voce(ID_PANE, "esselunga", 1.00), voce(ID_ACQUA, "esselunga", 0.30), voce(ID_LATTE, "Esselunga", 1.29),
    ))
    assert r.status_code == 200
    pane, acqua, latte = r.json()["items"]
    assert [pane["product_id"], acqua["product_id"], latte["product_id"]] == [ID_PANE, ID_ACQUA, ID_LATTE]
    assert latte["same_chain"] == {"price": 1.49, "scraped_at": "2026-11-28T06:00:00+00:00", "delta": 0.2, "delta_pct": 15.5}
    # stesso prezzo: vince il negozio piu' vicino
    assert latte["best_nearby"] == {
        "price": 1.19, "chain_name": "Carrefour", "chain_slug": "carrefour", "store_name": "Carrefour punto vendita",
        "distance_km": 3.2, "is_online": False, "delta": -0.1, "delta_pct": -7.8,
    }
    assert pane["same_chain"]["price"] == 0.9 and pane["best_nearby"]["is_online"] is True
    assert pane["best_nearby"]["distance_km"] is None
    assert acqua == {"product_id": ID_ACQUA, "same_chain": None, "best_nearby": None}


def test_price_check_senza_catena_niente_same_chain(api):
    api.db = DbFinto([riga_prezzo(ID_LATTE, "esselunga", "Esselunga", 1.49, 2.1)])
    sconosciuta = voce(ID_LATTE, None, 1.29)
    del sconosciuta["paid_date"]
    out = api.client.post(CHECK, json=richiesta(sconosciuta, voce(ID_LATTE, "bennet", 1.29))).json()
    for esito in out["items"]:
        assert esito["same_chain"] is None and esito["best_nearby"]["chain_slug"] == "esselunga"


def test_price_check_a_parita_di_prezzo_il_negozio_fisico_prima_dell_online(api):
    api.db = DbFinto([
        riga_prezzo(ID_LATTE, "esselunga", "Esselunga", 1.19, None, online=True),
        riga_prezzo(ID_LATTE, "conad", "Conad", 1.19, 8.0),
    ])
    out = api.client.post(CHECK, json=richiesta(voce(ID_LATTE, "esselunga", 1.29))).json()
    assert out["items"][0]["best_nearby"]["chain_slug"] == "conad"
    assert out["items"][0]["same_chain"]["price"] == 1.19


def test_price_check_una_sola_query_con_le_regole_di_serving(api):
    api.db = DbFinto([])
    corpo = richiesta(*[voce(ID_LATTE, "esselunga", 1.29)] * 60, *[voce(ID_PANE.upper(), "coop", 1.0)] * 40)
    r = api.client.post(CHECK, json=corpo)
    assert r.status_code == 200 and len(r.json()["items"]) == 100
    assert len(api.db.chiamate) == 1
    sql, params = api.db.chiamate[0]
    sql_corretto(sql)
    assert "pr.product_id = ANY(CAST(:ids AS uuid[]))" in sql
    for regola in ("pr.is_current = TRUE", "NOT pr.quarantined", "pr.price >= :min_valid_price",
                   "promo_expires", "s.is_active = TRUE", "ST_DWithin", ":no_online", "fresh_hours_default"):
        assert regola in sql
    # id senza doppioni e in forma canonica
    assert params["ids"] == [ID_LATTE, ID_PANE]
    assert params["radius_m"] == 10000 and params["min_valid_price"] == 0.10
    assert params["lat"] == 45.46 and params["lng"] == 9.19
    assert isinstance(params["no_online"], str)
    api.db.commit.assert_not_called()


def test_price_check_catene_online_che_non_servono_la_zona(api, monkeypatch):
    monkeypatch.setattr(receipt_price_check, "unavailable_online_chains", lambda lat, lng: "esselunga")
    api.db = DbFinto([])
    api.client.post(CHECK, json=richiesta(voce(ID_LATTE, "esselunga", 1.29), lat=39.22, lng=9.12))
    assert api.db.chiamate[0][1]["no_online"] == "esselunga"


def test_price_check_lista_vuota_non_tocca_il_database(api):
    api.db = DbFinto(errore=AssertionError("Query inutile"))
    r = api.client.post(CHECK, json=richiesta())
    assert r.status_code == 200 and r.json() == {"items": []}


@pytest.mark.parametrize("modifica,messaggio", [
    (lambda c: c.update(items=[voce(ID_LATTE, "coop", 1.0)] * 101), "Campo 'items': troppi elementi, il massimo e' 100."),
    (lambda c: c.pop("lat"), "Manca il campo 'lat'."),
    (lambda c: c.update(lat=91), "Campo 'lat': valore fuori dai limiti consentiti."),
    (lambda c: c.update(radius_km=80), "Campo 'radius_km': valore fuori dai limiti consentiti."),
    (lambda c: c.update(lng="9.19"), "Campo 'lng' non valido."),
    (lambda c: c.update(items=[voce("non-un-uuid", "coop", 1.0)]), "Campo 'items[0].product_id' non valido."),
    (lambda c: c.update(items=[voce(ID_LATTE, "coop", 0)]),
     "Campo 'items[0].paid_unit_price': valore fuori dai limiti consentiti."),
    (lambda c: c.update(items=[voce(ID_LATTE, "coop", 1.0, data="ieri")]), "Campo 'items[0].paid_date' non valido."),
    (lambda c: c.update(items=[voce(ID_LATTE, "x" * 51, 1.0)]),
     "Campo 'items[0].chain_slug': testo troppo lungo, il massimo e' 50 caratteri."),
])
def test_price_check_richieste_non_valide(api, modifica, messaggio):
    api.db = DbFinto(errore=AssertionError("Query su richiesta non valida"))
    corpo = richiesta(voce(ID_LATTE, "coop", 1.0))
    modifica(corpo)
    r = api.client.post(CHECK, json=corpo)
    assert r.status_code == 422
    assert r.json() == {"detail": messaggio}


def test_price_check_database_giu_503_senza_contenuto_nei_log(api, caplog):
    api.db = DbFinto(errore=RuntimeError(f"errore su {ID_LATTE} segreto-sensibile"))
    with caplog.at_level(logging.DEBUG):
        r = api.client.post(CHECK, json=richiesta(voce(ID_LATTE, "esselunga", 1.29)))
    assert r.status_code == 503
    assert "segreto-sensibile" not in r.text and ID_LATTE not in r.text
    assert "RuntimeError" in caplog.text
    assert "segreto-sensibile" not in caplog.text and ID_LATTE not in caplog.text


def test_price_check_tetto_di_richieste_per_processo(api, monkeypatch):
    monkeypatch.setattr(receipts_text, "CHECK_MAX_REQUESTS_PER_HOUR", 1)
    api.db = DbFinto([])
    stati = [api.client.post(CHECK, json=richiesta(voce(ID_LATTE, "coop", 1.0))).status_code for _ in range(2)]
    assert stati == [200, 429]
    assert len(api.db.chiamate) == 1


# ═════════════════════════════════════════════════════════════════════════════
# Nessuna identita', nessun salvataggio
# ═════════════════════════════════════════════════════════════════════════════

def test_le_rotte_non_chiedono_identita_e_non_toccano_le_tabelle_personali():
    import inspect

    sorgente = inspect.getsource(receipts_text) + inspect.getsource(receipt_price_check)
    for vietato in ("get_current_user", "purchases (", "INSERT", "commit(", "anthropic"):
        assert vietato not in sorgente
