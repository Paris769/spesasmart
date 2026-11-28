from app.services.piano_netto import calcola_piano


def negozio(sid, slug, prezzi, online=False, nome=None):
    return {
        "store_id": sid, "store_name": nome or sid, "chain_name": slug.capitalize(),
        "chain_slug": slug, "is_online": online, "distance_km": None if online else 1.0,
        "prezzi": dict(enumerate(prezzi)) if isinstance(prezzi, list) else prezzi,
    }


VOCI = ["latte", "pasta", "caffe", "olio"]


def test_split_sotto_soglia_resta_un_negozio():
    # Lidl costa 3 EUR in meno in tutto: sotto la soglia di 5 EUR.
    stores = [
        negozio("e", "esselunga", [10.0, 12.0, 15.0, 13.0], online=True),
        negozio("l", "lidl", [9.0, 11.0, 15.5, 12.0]),
    ]
    out = calcola_piano(stores, VOCI, "ritiro")
    assert out["consigliato"] == "singolo"
    assert out["singolo"]["negozi"][0]["store_id"] == "l"  # piu' economico da solo
    assert "Conviene fare tutto da" in out["messaggio"]


def test_split_conveniente_sopra_soglia():
    stores = [
        negozio("a", "eurospin", {0: 10.0, 1: 10.0, 2: 30.0, 3: 30.0}),
        negozio("b", "lidl", {0: 30.0, 1: 30.0, 2: 10.0, 3: 10.0}),
    ]
    out = calcola_piano(stores, VOCI)
    assert out["consigliato"] == "diviso"
    assert out["risparmio_netto"] == 40.0
    assert out["diviso"]["totale"] == 40.0
    assert "risparmi 40,00 EUR netti" in out["messaggio"]


def test_minimo_ordine_sposta_voci_al_negozio_online():
    # Esselunga online riceverebbe 20 EUR: sotto i 40 del ritiro, non ordinabile.
    stores = [
        negozio("e", "esselunga", {0: 10.0, 1: 10.0, 2: 40.0, 3: 40.0}, online=True),
        negozio("l", "lidl", {0: 30.0, 1: 30.0, 2: 10.0, 3: 10.0}),
    ]
    out = calcola_piano(stores, VOCI, "ritiro")
    # La divisione golosa (Esselunga 20 EUR) non e' ordinabile; spostando a
    # Esselunga la voce che costa meno spostare arriva a 60 e lo diventa.
    d = out["diviso"]
    ess = next(n for n in d["negozi"] if n["chain_slug"] == "esselunga")
    assert d["ordinabile"] and ess["prodotti"] >= 40
    assert d["totale"] == 70.0 and out["consigliato"] == "diviso"


def test_costo_consegna_entra_nel_totale():
    stores = [negozio("e", "esselunga", [20.0, 20.0, 20.0, 20.0], online=True)]
    ritiro = calcola_piano(stores, VOCI, "ritiro")["singolo"]
    consegna = calcola_piano(stores, VOCI, "consegna")["singolo"]
    assert ritiro["totale"] == 80.0
    assert consegna["totale"] == 87.9
    assert consegna["negozi"][0]["modalita"] == "consegna"


def test_singolo_sotto_minimo_segnalato():
    stores = [negozio("e", "esselunga", [5.0, 5.0], online=True)]
    out = calcola_piano(stores, ["latte", "pane"], "consegna")
    s = out["singolo"]
    assert not s["ordinabile"]
    assert s["negozi"][0]["mancano_al_minimo"] == 50.0
    assert "mancano 50,00 EUR al minimo" in out["messaggio"]


def test_costi_ignoti_dichiarati():
    stores = [
        negozio("c", "conad", [10.0, 10.0, 30.0, 30.0], online=True),
        negozio("l", "lidl", [30.0, 30.0, 10.0, 10.0]),
    ]
    out = calcola_piano(stores, VOCI, "consegna")
    assert out["risparmio_solo_prodotti"] is True
    conad = next(n for p in (out["singolo"], out["diviso"]) if p for n in p["negozi"] if n["chain_slug"] == "conad")
    assert conad["costo_servizio"] is None and conad["costi_noti"] is False


def test_divisione_che_copre_piu_voci():
    stores = [
        negozio("a", "eurospin", {0: 1.0, 1: 1.0, 2: 1.0}),
        negozio("b", "lidl", {3: 2.0}),
    ]
    out = calcola_piano(stores, VOCI)
    assert out["consigliato"] == "diviso"
    assert out["singolo"]["mancanti"] == ["olio"]
    assert out["diviso"]["mancanti"] == []
    assert "1 prodotto in piu'" in out["messaggio"]


def test_un_solo_negozio_per_piano_se_max_1():
    stores = [
        negozio("a", "eurospin", {0: 10.0, 1: 10.0, 2: 30.0, 3: 30.0}),
        negozio("b", "lidl", {0: 30.0, 1: 30.0, 2: 10.0, 3: 10.0}),
    ]
    out = calcola_piano(stores, VOCI, max_negozi=1)
    assert out["diviso"] is None and out["consigliato"] == "singolo"


def test_nessun_negozio():
    out = calcola_piano([], VOCI)
    assert out["consigliato"] is None and out["singolo"] is None
    assert "Nessun negozio" in out["messaggio"]


def test_soglia_percentuale():
    # Paniere da 200 EUR: soglia = 5% = 10 EUR; risparmio 8 EUR non basta.
    stores = [
        negozio("a", "eurospin", {0: 50.0, 1: 50.0, 2: 50.0, 3: 50.0}),
        negozio("b", "lidl", {0: 46.0, 1: 46.0, 2: 60.0, 3: 60.0}),
    ]
    out = calcola_piano(stores, VOCI)
    assert out["soglia_applicata"] == 10.0
    assert out["risparmio_netto"] == 8.0
    assert out["consigliato"] == "singolo"


def test_consegna_esselunga_sopra_110():
    stores = [negozio("e", "esselunga", [60.0, 60.0], online=True)]
    s = calcola_piano(stores, ["a", "b"], "consegna")["singolo"]
    assert s["costi_servizio"] == 6.9 and s["totale"] == 126.9


# ── Endpoint: optimize-quick restituisce il piano senza campi di servizio ──
import asyncio
import json
from types import SimpleNamespace

from app.api.v1.endpoints import lists


def _riga(store_id, slug, price, online=False):
    return {
        "store_id": store_id, "store_name": f"{slug} {store_id}", "chain_name": slug.capitalize(),
        "chain_slug": slug, "shop_url": None, "has_delivery": online, "has_click_collect": online,
        "is_online": online, "distance_km": None if online else 1.2, "price": price,
        "price_per_unit": None, "product_url": None, "product_id": "00000000-0000-0000-0000-000000000001",
        "product_name": "prodotto", "image_url": None, "in_stock": True, "source": "test",
        "promo_expires": None, "original_price": None, "promo_label": None,
        "external_id": f"{slug}-online" if online else f"{slug}-{store_id}",
    }


class FakeDB:
    def __init__(self, per_voce):
        self.per_voce = list(per_voce)

    async def execute(self, statement, params):
        rows = self.per_voce.pop(0)
        return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: rows))


def test_endpoint_espone_piano_netto():
    db = FakeDB([
        [_riga("e", "esselunga", 30.0, online=True), _riga("l", "lidl", 10.0)],
        [_riga("e", "esselunga", 30.0, online=True), _riga("l", "lidl", 40.0)],
    ])
    body = lists.QuickOptimizeRequest(
        items=[lists.QuickItem(query="latte"), lists.QuickItem(query="caffe")], lat=45.4, lng=9.3,
    )
    out = asyncio.run(lists.optimize_quick(body, db=db))
    json.dumps(out)  # serializzabile: niente set o chiavi di servizio
    assert set(out["piano_netto"]) == {"ritiro", "consegna"}
    assert all("_prezzi" not in s for s in out["single_ranking"])
    ritiro = out["piano_netto"]["ritiro"]
    # Esselunga da sola 60 EUR (ordinabile); Lidl+Esselunga darebbe a Esselunga
    # 30 EUR, sotto i 40 del ritiro: la divisione non e' ordinabile.
    assert ritiro["diviso"] is None
    assert ritiro["singolo"]["negozi"][0]["chain_slug"] in {"esselunga", "lidl"}


def test_lista_incompleta_spiega_il_minimo():
    # Caso reale: MD ha solo il latte, Esselunga online solo il caffe (9,49):
    # dividere non e' ordinabile perche' Esselunga resta sotto i 40 del ritiro.
    stores = [
        negozio("m", "md", {0: 0.99}),
        negozio("e", "esselunga", {1: 9.49}, online=True),
    ]
    out = calcola_piano(stores, ["latte", "caffe"], "ritiro")
    assert out["consigliato"] == "singolo" and out["diviso"] is None
    assert out["singolo"]["mancanti"] == ["caffe"]
    msg = out["messaggio"]
    assert "Il negozio piu' completo e' Md: 1 prodotto su 2." in msg
    assert "Esselunga avrebbe altri prodotti, ma solo per 9,49 EUR" in msg
    assert "sotto il minimo d'ordine di 40,00 EUR per il ritiro" in msg
    assert "Conviene fare tutto" not in msg


def test_sposta_voci_per_raggiungere_il_minimo():
    # Dalla revisione: Carrefour online (ritiro, minimo 25) riceverebbe solo
    # la voce 0 (2 EUR). Spostandogli 5 voci a +0,50 l'una arriva a 29,50 e
    # la divisione diventa ordinabile: 29,50 + 0,24 + 25 = 54,74.
    voci = [f"v{i}" for i in range(11)]
    ess = negozio("e", "esselunga", {0: 20.0, **{i: 5.0 for i in range(1, 11)}})
    car = negozio("c", "carrefour", {0: 2.0, **{i: 5.5 for i in range(1, 11)}}, online=True)
    out = calcola_piano([ess, car], voci, "ritiro", soglia_eur=0, soglia_pct=0)
    assert out["diviso"] is not None and out["diviso"]["ordinabile"]
    assert out["diviso"]["totale"] == 54.74
    assert out["consigliato"] == "diviso"


def test_terzo_negozio_solo_se_supera_la_soglia():
    voci = ["a", "b", "c"]
    y = negozio("y", "eurospin", {0: 40.0, 1: 30.0, 2: 30.0})
    z = negozio("z", "lidl", {0: 29.9, 1: 40.0, 2: 40.0})
    x = negozio("x", "md", {0: 40.0, 1: 40.0, 2: 29.9})
    out = calcola_piano([y, z, x], voci, max_negozi=3)
    assert len(out["diviso"]["negozi"]) == 2  # il terzo fa risparmiare 0,10
    assert out["consigliato"] == "diviso"


def test_unico_negozio_con_una_voce_non_viene_tagliato():
    voci = ["a", "b", "c"]
    tanti = [negozio(f"k{i}", f"catena{i}", {0: 1.0 + i / 100, 1: 1.0}) for i in range(30)]
    unico = negozio("lidl1", "lidl", {2: 1.0})
    out = calcola_piano(tanti + [unico], voci)
    assert out["singolo"]["mancanti"] == ["c"]
    assert out["diviso"]["coperte"] == 3
    assert out["consigliato"] == "diviso"


def test_costo_ignoto_non_vince_solo_perche_conta_zero():
    voci = ["a", "b"]
    conad = negozio("cn", "conad", {0: 26.0, 1: 26.0}, online=True)
    ess = negozio("es", "esselunga", {0: 35.0, 1: 34.0}, online=True)  # 69 + 7,90
    conad["prezzi"] = {0: 36.0, 1: 36.0}  # 72, costo di consegna ignoto
    out = calcola_piano([conad, ess], voci, "consegna")
    assert out["singolo"]["negozi"][0]["chain_slug"] == "esselunga"


def test_solo_consegna_e_online_anche_in_modalita_ritiro():
    pam = negozio("p", "pam", {0: 10.0})
    pam["solo_consegna"] = True
    out = calcola_piano([pam], ["a"], "ritiro")
    n = out["singolo"]["negozi"][0]
    assert n["modalita"] == "consegna" and n["costo_servizio"] is None and n["is_online"]
    assert out["risparmio_solo_prodotti"] is True


def test_negozio_completo_sotto_minimo_spiegato():
    voci = [f"v{i}" for i in range(5)]
    ess = negozio("e", "esselunga", {i: 6.0 for i in range(5)}, online=True)  # 30 < 40
    coop = negozio("c", "coop", {0: 1.0})
    out = calcola_piano([ess, coop], voci, "ritiro")
    assert out["singolo"]["negozi"][0]["chain_slug"] == "coop"
    msg = out["messaggio"]
    assert "Esselunga ne ha 5, ma mancano 10,00 EUR al minimo d'ordine di 40,00 EUR per il ritiro." in msg
    assert "Nessun negozio" not in msg


def test_meno_negozi_forza_un_solo_negozio():
    db = FakeDB([
        [_riga("a", "eurospin", 10.0), _riga("b", "lidl", 30.0)],
        [_riga("a", "eurospin", 30.0), _riga("b", "lidl", 10.0)],
    ])
    body = lists.QuickOptimizeRequest(
        items=[lists.QuickItem(query="latte"), lists.QuickItem(query="caffe")],
        lat=45.4, lng=9.3, strategy="fewest_stores",
    )
    out = asyncio.run(lists.optimize_quick(body, db=db))
    assert out["piano_netto"]["ritiro"]["diviso"] is None
    assert out["piano_netto"]["ritiro"]["max_negozi"] == 1
