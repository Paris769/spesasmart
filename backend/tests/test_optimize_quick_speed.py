"""optimize-quick veloce: letture in parallelo, cache per voce, quick-warm.

Il database e' finto: una fabbrica di sessioni che conta chi legge, quando e
insieme a chi. Nessuna rete (vedi conftest.py).
"""
import asyncio
import json
import re
import time
from datetime import date
from types import SimpleNamespace

import pytest

from app.api.v1.endpoints import lists
from app.services.quick_cache import QuickCache

PID = "11111111-1111-1111-1111-111111111111"


def _riga(store_id, slug, price, voce="x", online=False, in_stock=True):
    """Una riga come la restituisce la query: un negozio, il suo prodotto per la voce."""
    return {
        "store_id": store_id, "store_name": f"{slug} {store_id}", "chain_name": slug.capitalize(),
        "chain_slug": slug, "shop_url": None, "has_delivery": online, "has_click_collect": online,
        "is_online": online, "distance_km": None if online else 1.2, "price": price,
        "price_per_unit": None, "product_url": f"https://{store_id}.test/{voce}",
        "product_id": f"00000000-0000-0000-0000-{abs(hash((store_id, voce))) % 10**12:012d}",
        "product_name": f"{voce} di {store_id}", "image_url": f"https://img.test/{store_id}/{voce}.jpg",
        "in_stock": in_stock, "source": "test",
        "promo_expires": None, "original_price": None, "promo_label": None,
        "external_id": f"{slug}-online" if online else f"{slug}-{store_id}",
    }


class Sessioni:
    """Fabbrica di sessioni finte al posto di lists._quick_sessions.

    `righe`: {testo della voce in minuscolo, oppure product_id: [righe]}.
    Una chiave (query, testo) vale solo per quella query: serve a distinguere
    la query normale da quella di riserva (candidati solo tra i prodotti in zona).
    Ogni lettura dura `ritardo` secondi, cosi' si vede chi legge insieme a chi.
    """

    def __init__(self, righe, ritardo=0.0, errore=None):
        self.righe = righe
        self.ritardo = ritardo
        self.errore = errore
        self.letture = []            # chiavi lette, in ordine di partenza
        self.parametri = []          # (statement, params) di ogni lettura
        self.aperte_in_tutto = 0
        self.aperte_ora = 0
        self.picco_sessioni = 0      # sessioni aperte nello stesso momento
        self.insieme = 0
        self.picco_letture = 0       # letture in corso nello stesso momento
        self.picco_per_sessione = 0  # letture in corso sulla STESSA sessione

    def __call__(self):
        return _Sessione(self)


class _Sessione:
    def __init__(self, fabbrica):
        self.f = fabbrica
        self.in_corso = 0

    async def __aenter__(self):
        f = self.f
        f.aperte_in_tutto += 1
        f.aperte_ora += 1
        f.picco_sessioni = max(f.picco_sessioni, f.aperte_ora)
        return self

    async def __aexit__(self, *exc):
        self.f.aperte_ora -= 1
        return False

    async def execute(self, statement, params):
        f = self.f
        chiave = params.get("pid") or params["q"]
        f.letture.append(chiave)
        f.parametri.append((statement, params))
        self.in_corso += 1
        f.insieme += 1
        f.picco_letture = max(f.picco_letture, f.insieme)
        f.picco_per_sessione = max(f.picco_per_sessione, self.in_corso)
        try:
            if f.ritardo:
                await asyncio.sleep(f.ritardo)
            if f.errore:
                raise f.errore
            righe = f.righe.get((statement, chiave), f.righe.get(chiave, []))
        finally:
            self.in_corso -= 1
            f.insieme -= 1
        return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: righe))


class DbEsplicito:
    """Sessione passata a mano (come in test_piano_netto): una risposta per chiamata."""

    def __init__(self, per_chiamata):
        self.per_chiamata = list(per_chiamata)
        self.chiamate = 0

    async def execute(self, statement, params):
        self.chiamate += 1
        righe = self.per_chiamata.pop(0)
        return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: righe))


@pytest.fixture(autouse=True)
def cache_vuota(monkeypatch):
    # La copia del catalogo in memoria (lists._indice_prodotti) e' spenta: il
    # database finto risponde solo alle query delle voci. Le prove che la
    # riguardano la accendono da se'.
    monkeypatch.setattr(lists, "_indice_prodotti", None)
    lists._quick_cache.clear()
    yield
    lists._quick_cache.clear()
    assert not [t for t in lists._scaldature if not t.done()], "scaldature rimaste a meta'"


def _usa(monkeypatch, sessioni):
    monkeypatch.setattr(lists, "_quick_sessions", sessioni)
    return sessioni


def _body(voci, **altro):
    items = [v if isinstance(v, lists.QuickItem) else lists.QuickItem(query=v) for v in voci]
    return lists.QuickOptimizeRequest(items=items, **{"lat": 45.4, "lng": 9.3, **altro})


def _senza_tempi(risposta):
    return {k: v for k, v in risposta.items() if k not in ("timing_ms", "cache")}


VOCI = ["latte", "caffe", "pane", "pasta", "olio", "riso", "uova", "sale"]


def _catalogo(voci=VOCI):
    """Tre negozi per voce: due della stessa catena e uno online."""
    return {
        v: [
            _riga("f1", "famila", 10.0 + i, v),
            _riga("f2", "famila", 12.0 - i, v),
            _riga("e", "esselunga", 11.0, v, online=True),
        ]
        for i, v in enumerate(voci)
    }


# ── Stessa risposta, con e senza cache ──────────────────────────────────────

def test_stessa_risposta_con_e_senza_cache(monkeypatch):
    catalogo = _catalogo()
    sessioni = _usa(monkeypatch, Sessioni(catalogo))
    body = _body(VOCI)

    async def prova():
        fredda = await lists.optimize_quick(body)
        calda = await lists.optimize_quick(body)
        # Sessione esplicita: il percorso senza cache e senza corsie.
        diretta = await lists.optimize_quick(body, db=DbEsplicito([catalogo[v] for v in VOCI]))
        return fredda, calda, diretta

    fredda, calda, diretta = asyncio.run(prova())
    assert fredda["cache"] == {"hits": 0, "misses": 8}
    assert calda["cache"] == {"hits": 8, "misses": 0}
    assert diretta["cache"] == {"hits": 0, "misses": 8}
    assert _senza_tempi(fredda) == _senza_tempi(calda) == _senza_tempi(diretta)
    assert len(sessioni.letture) == 8  # la seconda chiamata non ha toccato il database
    json.dumps(fredda), json.dumps(calda)


def test_la_cache_non_viene_sporcata_da_chi_usa_la_risposta(monkeypatch):
    # Le righe in cache sono condivise tra le richieste: modificare una
    # risposta non deve cambiare la successiva.
    _usa(monkeypatch, Sessioni(_catalogo()))
    body = _body(VOCI)

    async def prova():
        prima = await lists.optimize_quick(body)
        copia = json.loads(json.dumps(_senza_tempi(prima)))
        for negozio in prima["single_ranking"]:
            negozio["items"].clear()
            negozio["total"] = -1
        prima["piano_netto"]["ritiro"]["singolo"]["negozi"][0]["articoli"].clear()
        dopo = await lists.optimize_quick(body)
        return copia, dopo

    copia, dopo = asyncio.run(prova())
    assert dopo["cache"]["hits"] == 8
    assert _senza_tempi(dopo) == copia


def test_timing_e_cache_nella_risposta(monkeypatch):
    _usa(monkeypatch, Sessioni(_catalogo(), ritardo=0.06))
    out = asyncio.run(lists.optimize_quick(_body(["latte", "caffe", "zz introvabile"])))
    # Margine largo: su Windows un asyncio.sleep puo' durare fino a 16 ms in meno.
    assert type(out["timing_ms"]) is int and 30 <= out["timing_ms"] < 5000
    assert set(out["cache"]) == {"hits", "misses"}
    assert out["cache"]["hits"] + out["cache"]["misses"] == out["n_items"] == 3
    assert out["not_found"] == ["zz introvabile"]
    # I campi di sempre ci sono tutti: i due nuovi si aggiungono in coda.
    assert list(out) == [
        "n_items", "n_findable", "strategy", "recommended_plan", "in_stock_count", "avviso",
        "best_single", "single_ranking", "multi_store", "not_found", "piano_netto",
        "timing_ms", "cache",
    ]


def test_voce_non_trovata_resta_in_cache(monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni({}))

    async def prova():
        await lists.optimize_quick(_body(["zz introvabile"]))
        return await lists.optimize_quick(_body(["zz introvabile"]))

    out = asyncio.run(prova())
    assert out["not_found"] == ["zz introvabile"] and out["cache"] == {"hits": 1, "misses": 0}
    # Due letture, una volta sola: la query normale e quella di riserva.
    assert len(sessioni.letture) == 2
    assert [st for st, _ in sessioni.parametri] == [lists._QUICK_ITEM_SQL, lists._QUICK_ITEM_ZONA_SQL]


# ── Parola comune: gli 80 nomi piu' simili non hanno prezzi in zona ─────────

def test_voce_comune_senza_righe_riprova_tra_i_prodotti_in_zona(monkeypatch):
    # "latte" e "birra" in produzione (2026-12-05): la query normale tornava
    # vuota perche' nessuno degli 80 candidati era in vendita in zona.
    sessioni = _usa(monkeypatch, Sessioni({
        (lists._QUICK_ITEM_ZONA_SQL, "latte"): [_riga("f1", "famila", 0.97, "latte")],
        "pane": [_riga("f1", "famila", 0.55, "pane")],
    }))

    async def prova():
        return await lists.optimize_quick(_body(["Latte", "pane"])), await lists.optimize_quick(_body(["Latte", "pane"]))

    prima, dopo = asyncio.run(prova())
    assert prima["not_found"] == [] and prima["n_findable"] == 2
    assert prima["best_single"]["items"][0]["match_type"] == "text"
    per_voce = {}
    for st, p in sessioni.parametri:
        per_voce.setdefault(p["q"], []).append((st, p))
    # La riserva parte solo per la voce rimasta vuota, con gli stessi parametri.
    assert [st for st, _ in per_voce["pane"]] == [lists._QUICK_ITEM_SQL]
    (st1, p1), (st2, p2) = per_voce["latte"]
    assert (st1, st2) == (lists._QUICK_ITEM_SQL, lists._QUICK_ITEM_ZONA_SQL)
    assert p1 == p2 and _bind(st2) == set(p2)
    # Tutte e due le letture restano in cache.
    assert prima["cache"] == {"hits": 0, "misses": 2} and dopo["cache"] == {"hits": 2, "misses": 0}
    assert len(sessioni.letture) == 3 and _senza_tempi(prima) == _senza_tempi(dopo)


def test_la_riserva_usa_la_copia_del_catalogo_e_la_sessione_esplicita(monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni({}))
    _accendi_indice(monkeypatch, TESTI, pronto=True)
    asyncio.run(lists.optimize_quick(_body(["latte"])))
    (st1, p1), (st2, p2) = sessioni.parametri
    assert (st1, st2) == (lists._QUICK_ITEM_IDS_SQL, lists._QUICK_ITEM_IDS_ZONA_SQL)
    assert p1 == p2 and _bind(st2) == set(p2) and p2["q_ids"] == [TESTI[0][0], TESTI[1][0]]
    # Con una sessione passata a mano: stessa regola, senza cache.
    db = DbEsplicito([[], [_riga("f1", "famila", 0.97, "latte")]])
    out = asyncio.run(lists.optimize_quick(_body(["latte"]), db=db))
    assert db.chiamate == 2 and out["not_found"] == []


@pytest.mark.parametrize("normale, riserva", [
    ("_QUICK_ITEM_SQL", "_QUICK_ITEM_ZONA_SQL"), ("_QUICK_ITEM_IDS_SQL", "_QUICK_ITEM_IDS_ZONA_SQL"),
])
def test_la_query_di_riserva_e_quella_normale_piu_il_prezzo_in_zona(normale, riserva):
    normale, riserva = getattr(lists, normale).text, getattr(lists, riserva).text
    assert lists._IN_ZONA_SQL not in normale and riserva.replace(lists._IN_ZONA_SQL, "") == normale
    sql = " ".join(riserva.split())
    in_zona = " ".join(lists._IN_ZONA_SQL.split())
    # La condizione sta tra i candidati, prima del taglio a 80...
    assert sql.index("!~ :required_re) " + in_zona) < sql.index("LIMIT 80")
    # ...guarda i prezzi per prodotto e solo nei negozi della zona, con le
    # stesse regole del SELECT finale, e resta una sottoquery (OFFSET 0).
    assert in_zona.startswith("AND EXISTS ( SELECT 1 FROM prices pr JOIN stores s")
    assert "WHERE pr.product_id = p.id AND pr.is_current = TRUE AND pr.store_id = ANY(ARRAY( SELECT zs.id" in in_zona
    for regola in (lists._PREZZO_VALIDO_SQL, lists._PROMO_NON_SCADUTA_SQL):
        regola = " ".join(regola.split())
        assert regola in in_zona and sql.count(regola) == 2
    assert in_zona.endswith("OFFSET 0 )")
    assert not re.search(r":[a-z_]+::", riserva)


# ── Letture in parallelo, ma poche ──────────────────────────────────────────

def test_le_voci_non_tornano_in_sequenza_su_una_sessione_sola(monkeypatch):
    """Fallisce se le voci tornano a essere lette una dopo l'altra.

    Otto voci da 50 ms: in sequenza su una sessione sono almeno 400 ms, con
    una lettura per volta. Qui devono partire insieme, su sessioni diverse.
    """
    sessioni = _usa(monkeypatch, Sessioni(_catalogo(), ritardo=0.05))
    body = _body(VOCI)

    async def prova():
        inizio = time.perf_counter()
        out = await lists.optimize_quick(body)
        return out, time.perf_counter() - inizio

    out, durata = asyncio.run(prova())
    assert out["n_findable"] == 8
    assert sessioni.picco_letture == lists._MAX_LETTURE_INSIEME  # piu' letture insieme...
    assert sessioni.aperte_in_tutto >= 2                         # ...su sessioni diverse...
    assert sessioni.picco_per_sessione == 1                      # ...mai due sulla stessa
    assert durata < 8 * 0.05 * 0.75, f"{durata:.3f}s: le voci sembrano lette in sequenza"


def test_mai_piu_letture_del_limite_anche_tra_richieste(monkeypatch):
    # Il limite vale per tutto il processo, non per richiesta: tre liste che
    # arrivano insieme si dividono le stesse corsie.
    voci = [f"voce{i:02d}" for i in range(24)]
    sessioni = _usa(monkeypatch, Sessioni(_catalogo(voci), ritardo=0.01))

    async def prova():
        return await asyncio.gather(*(
            lists.optimize_quick(_body(voci[n:n + 8])) for n in (0, 8, 16)
        ))

    esiti = asyncio.run(prova())
    assert [o["n_findable"] for o in esiti] == [8, 8, 8]
    assert len(sessioni.letture) == 24
    assert sessioni.picco_letture == lists._MAX_LETTURE_INSIEME
    assert sessioni.picco_sessioni == lists._MAX_LETTURE_INSIEME
    assert sessioni.picco_per_sessione == 1
    assert sessioni.aperte_ora == 0


def test_le_sessioni_servono_piu_voci_di_fila(monkeypatch):
    # Aprire una sessione costa viaggi di rete: 8 voci non aprono 8 sessioni.
    sessioni = _usa(monkeypatch, Sessioni(_catalogo(), ritardo=0.01))
    asyncio.run(lists.optimize_quick(_body(VOCI)))
    assert len(sessioni.letture) == 8
    assert sessioni.aperte_in_tutto == lists._MAX_LETTURE_INSIEME


def test_due_richieste_insieme_leggono_ogni_voce_una_volta(monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni(_catalogo(), ritardo=0.02))
    body = _body(VOCI)

    async def prova():
        return await asyncio.gather(lists.optimize_quick(body), lists.optimize_quick(body))

    a, b = asyncio.run(prova())
    assert sorted(sessioni.letture) == sorted(VOCI)  # single flight: 8 letture, non 16
    assert _senza_tempi(a) == _senza_tempi(b)
    # Nessuna delle due le ha trovate in memoria: hanno atteso la stessa lettura.
    assert a["cache"] == b["cache"] == {"hits": 0, "misses": 8}


def test_voce_ripetuta_nella_lista_si_legge_una_volta(monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni(_catalogo(), ritardo=0.01))
    out = asyncio.run(lists.optimize_quick(_body(["latte", "pane", "latte", "LATTE "])))
    assert sorted(sessioni.letture) == ["latte", "pane"]
    assert out["n_items"] == 4 and out["n_findable"] == 4


def test_errore_del_database_arriva_al_chiamante_e_non_resta_in_cache(monkeypatch):
    rotto = _usa(monkeypatch, Sessioni({}, errore=RuntimeError("database giu'")))
    with pytest.raises(RuntimeError):
        asyncio.run(lists.optimize_quick(_body(["latte", "pane"])))
    assert len(lists._quick_cache) == 0 and rotto.aperte_ora == 0

    sano = _usa(monkeypatch, Sessioni(_catalogo()))
    out = asyncio.run(lists.optimize_quick(_body(["latte", "pane"])))
    assert out["n_findable"] == 2 and out["cache"] == {"hits": 0, "misses": 2}
    assert sorted(sano.letture) == ["latte", "pane"]


def test_lettura_bloccata_non_tiene_la_corsia_per_sempre(monkeypatch):
    monkeypatch.setattr(lists, "_TEMPO_MASSIMO_LETTURA_S", 0.05)
    lento = _usa(monkeypatch, Sessioni(_catalogo(), ritardo=5))
    with pytest.raises(TimeoutError):
        asyncio.run(lists.optimize_quick(_body(["latte"])))
    assert lento.aperte_ora == 0 and len(lists._quick_cache) == 0


# ── Cosa entra nella chiave di cache ────────────────────────────────────────

def _letture_dopo(monkeypatch, primo, secondo):
    """Quante letture fa `secondo` dopo che `primo` ha scaldato la cache."""
    sessioni = _usa(monkeypatch, Sessioni(_catalogo()))

    async def prova():
        await lists.optimize_quick(primo)
        prima = len(sessioni.letture)
        await lists.optimize_quick(secondo)
        return len(sessioni.letture) - prima

    try:
        return asyncio.run(prova())
    finally:
        lists._quick_cache.clear()


def test_chiave_stessa_lista_stessa_zona_niente_letture(monkeypatch):
    assert _letture_dopo(monkeypatch, _body(["latte", "pane"]), _body(["latte", "pane"])) == 0
    # Maiuscole e spazi attorno non fanno una voce diversa.
    assert _letture_dopo(monkeypatch, _body(["latte", "pane"]), _body([" Latte", "PANE "])) == 0
    # Quantita' e soglie del piano non cambiano i prezzi letti.
    con_quantita = _body([lists.QuickItem(query="latte", quantity=6), "pane"], soglia_eur=1, max_negozi=3)
    assert _letture_dopo(monkeypatch, _body(["latte", "pane"]), con_quantita) == 0
    # "Meno negozi" legge le stesse righe di "prezzo piu' basso".
    assert _letture_dopo(monkeypatch, _body(["latte"]), _body(["latte"], strategy="fewest_stores")) == 0


def test_chiave_cambia_con_posizione_raggio_e_disponibilita(monkeypatch):
    base = _body(["latte", "pane"])
    assert _letture_dopo(monkeypatch, base, _body(["latte", "pane"], lat=45.5)) == 2
    assert _letture_dopo(monkeypatch, base, _body(["latte", "pane"], lng=9.2)) == 2
    assert _letture_dopo(monkeypatch, base, _body(["latte", "pane"], radius_km=10)) == 2
    # "availability" ordina diversamente le righe di ogni negozio.
    assert _letture_dopo(monkeypatch, base, _body(["latte", "pane"], strategy="availability")) == 2
    # Una voce nuova in una lista gia' calda legge solo quella.
    assert _letture_dopo(monkeypatch, base, _body(["latte", "pane", "olio"])) == 1


def test_chiave_cambia_con_le_catene_online_escluse(monkeypatch):
    # Stessa posizione, ma la copertura delle catene online e' cambiata.
    sessioni = _usa(monkeypatch, Sessioni(_catalogo()))

    async def prova():
        await lists.optimize_quick(_body(["latte"]))
        monkeypatch.setattr(lists, "unavailable_online_chains", lambda lat, lng: "esselunga")
        return await lists.optimize_quick(_body(["latte"]))

    out = asyncio.run(prova())
    assert out["cache"] == {"hits": 0, "misses": 1} and len(sessioni.letture) == 2
    assert sessioni.parametri[1][1]["no_online"] == "esselunga"


def test_a_mezzanotte_le_voci_di_ieri_non_si_servono(monkeypatch):
    # Il filtro sulle promo scadute dipende dal giorno italiano.
    sessioni = _usa(monkeypatch, Sessioni(_catalogo()))

    async def prova():
        monkeypatch.setattr(lists, "oggi_italia", lambda: date(2026, 11, 28))
        await lists.optimize_quick(_body(["latte"]))
        stesso_giorno = await lists.optimize_quick(_body(["latte"]))
        monkeypatch.setattr(lists, "oggi_italia", lambda: date(2026, 11, 29))
        giorno_dopo = await lists.optimize_quick(_body(["latte"]))
        return stesso_giorno, giorno_dopo

    stesso_giorno, giorno_dopo = asyncio.run(prova())
    assert stesso_giorno["cache"] == {"hits": 1, "misses": 0}
    assert giorno_dopo["cache"] == {"hits": 0, "misses": 1}
    assert len(sessioni.letture) == 2


def test_scadenza_della_cache(monkeypatch):
    ora = [0.0]
    monkeypatch.setattr(lists, "_quick_cache", QuickCache(
        ttl_s=lists._CACHE_TTL_S, peso=lambda valore: len(valore[1]), orologio=lambda: ora[0],
    ))
    sessioni = _usa(monkeypatch, Sessioni(_catalogo()))

    async def prova():
        esiti = []
        for passo in (0, lists._CACHE_TTL_S - 1, 2):  # subito, un attimo prima, dopo la scadenza
            ora[0] += passo
            esiti.append((await lists.optimize_quick(_body(["latte", "pane"])))["cache"])
        return esiti

    assert asyncio.run(prova()) == [
        {"hits": 0, "misses": 2}, {"hits": 2, "misses": 0}, {"hits": 0, "misses": 2},
    ]
    assert len(sessioni.letture) == 4
    assert 10 * 60 <= lists._CACHE_TTL_S <= 15 * 60


def test_tetto_di_memoria(monkeypatch):
    # Tre righe per voce e un tetto di 7 righe: in memoria ne stanno due voci.
    piccola = QuickCache(ttl_s=600, max_voci=100, max_peso=7, peso=lambda valore: len(valore[1]))
    monkeypatch.setattr(lists, "_quick_cache", piccola)
    sessioni = _usa(monkeypatch, Sessioni(_catalogo()))

    async def prova():
        await lists.optimize_quick(_body(VOCI))
        return await lists.optimize_quick(_body(VOCI))

    out = asyncio.run(prova())
    assert len(piccola) == 2 and piccola.peso_totale == 6
    # Il risultato non cambia: quello che non sta in memoria si rilegge.
    assert out["n_findable"] == 8
    assert out["cache"]["hits"] + out["cache"]["misses"] == 8 and out["cache"]["misses"] >= 6
    assert len(sessioni.letture) >= 8 + 6


def test_tetti_configurati_sulla_cache_vera():
    cache = lists._quick_cache
    assert cache.max_voci == lists._CACHE_MAX_VOCI <= 2000
    assert cache.max_peso == lists._CACHE_MAX_RIGHE <= 25_000
    assert cache.ttl_s == lists._CACHE_TTL_S
    # Il peso di una voce e' il suo numero di righe.
    compatta = lists._compatta([_riga("a", "famila", 1.0), _riga("b", "lidl", 2.0)])
    cache.put("prova", compatta)
    assert cache.peso_totale == 2
    assert lists._espandi(compatta) == [_riga("a", "famila", 1.0), _riga("b", "lidl", 2.0)]
    assert lists._compatta([]) == ((), ()) and lists._espandi(((), ())) == []


# ── Prodotto scelto (product_id) ────────────────────────────────────────────

def test_prodotto_scelto_confronto_esatto(monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni({
        PID: [_riga("f1", "famila", 2.0, "latte scelto")],
        "latte": [_riga("f1", "famila", 1.0, "latte")],
    }))
    body = _body([lists.QuickItem(query="latte", product_id=PID)])

    async def prova():
        return await lists.optimize_quick(body), await lists.optimize_quick(body)

    prima, dopo = asyncio.run(prova())
    assert sessioni.letture == [PID]  # il testo non viene nemmeno cercato
    voce = prima["best_single"]["items"][0]
    assert voce["match_type"] == "exact" and voce["price"] == 2.0
    assert prima["cache"] == {"hits": 0, "misses": 1} and dopo["cache"] == {"hits": 1, "misses": 0}
    assert _senza_tempi(prima) == _senza_tempi(dopo)


def test_prodotto_scelto_senza_prezzi_in_zona_ricade_sul_testo(monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni({"latte": [_riga("f1", "famila", 1.0, "latte")]}))
    body = _body([lists.QuickItem(query="Latte", product_id=PID.upper())])

    async def prova():
        return await lists.optimize_quick(body), await lists.optimize_quick(body)

    prima, dopo = asyncio.run(prova())
    assert sessioni.letture == [PID, "latte"]
    assert prima["best_single"]["items"][0]["match_type"] == "text"
    # Tutte e due le letture (per id, vuota, e per testo) restano in cache.
    assert prima["cache"] == {"hits": 0, "misses": 1} and dopo["cache"] == {"hits": 1, "misses": 0}


def test_product_id_non_valido_usa_il_testo(monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni({"latte": [_riga("f1", "famila", 1.0, "latte")]}))
    out = asyncio.run(lists.optimize_quick(_body([lists.QuickItem(query="latte", product_id="non-un-uuid")])))
    assert sessioni.letture == ["latte"]
    assert out["best_single"]["items"][0]["match_type"] == "text"


def test_testo_gia_in_cache_serve_anche_la_voce_con_prodotto_scelto(monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni({"latte": [_riga("f1", "famila", 1.0, "latte")]}))

    async def prova():
        await lists.optimize_quick(_body(["latte"]))
        return await lists.optimize_quick(_body([lists.QuickItem(query="latte", product_id=PID)]))

    out = asyncio.run(prova())
    # Per id va letto (non c'era), il testo no: e' una voce "letta dal database".
    assert sessioni.letture == ["latte", PID]
    assert out["cache"] == {"hits": 0, "misses": 1}


# ── Sessione esplicita: in sequenza e senza cache ───────────────────────────

def test_sessione_esplicita_in_sequenza_e_senza_cache(monkeypatch):
    def vietata():
        raise AssertionError("con una sessione esplicita non si aprono altre sessioni")

    monkeypatch.setattr(lists, "_quick_sessions", vietata)
    catalogo = _catalogo()
    body = _body(VOCI)

    async def prova():
        db1 = DbEsplicito([catalogo[v] for v in VOCI])
        db2 = DbEsplicito([catalogo[v] for v in VOCI])
        a = await lists.optimize_quick(body, db=db1)
        b = await lists.optimize_quick(body, db=db2)
        return a, b, db1, db2

    a, b, db1, db2 = asyncio.run(prova())
    assert db1.chiamate == db2.chiamate == 8      # una query per voce, ogni volta
    assert a["cache"] == b["cache"] == {"hits": 0, "misses": 8}
    assert len(lists._quick_cache) == 0           # un database esplicito non tocca la cache


# ── quick-warm ──────────────────────────────────────────────────────────────

async def _fine_scaldature():
    await asyncio.gather(*list(lists._scaldature))


def test_quick_warm_risponde_subito_e_scalda(monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni(_catalogo(), ritardo=0.03))
    body = _body(VOCI)

    async def prova():
        inizio = time.perf_counter()
        risposta = await lists.quick_warm(body)
        durata = time.perf_counter() - inizio
        letture_alla_risposta = len(sessioni.letture)
        await _fine_scaldature()
        letture_dopo = len(sessioni.letture)
        out = await lists.optimize_quick(body)
        return risposta, durata, letture_alla_risposta, letture_dopo, out

    risposta, durata, letture_alla_risposta, letture_dopo, out = asyncio.run(prova())
    assert risposta == {"accepted": 8}
    assert letture_alla_risposta == 0 and durata < 0.03  # non ha aspettato il database
    assert letture_dopo == 8
    assert out["cache"] == {"hits": 8, "misses": 0}      # "Calcola" trova tutto pronto
    assert len(sessioni.letture) == 8
    assert out["n_findable"] == 8


def test_quick_warm_due_volte_e_come_una(monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni(_catalogo(), ritardo=0.01))

    async def prova():
        a = await lists.quick_warm(_body(["latte", "pane"]))
        b = await lists.quick_warm(_body(["latte", "pane"]))  # mentre la prima sta leggendo
        await _fine_scaldature()
        c = await lists.quick_warm(_body(["latte", "pane", "olio"]))  # a cache calda: solo la voce nuova
        await _fine_scaldature()
        return a, b, c

    assert asyncio.run(prova()) == ({"accepted": 2}, {"accepted": 2}, {"accepted": 3})
    assert sorted(sessioni.letture) == ["latte", "olio", "pane"]


def test_quick_warm_e_calcola_insieme_una_sola_lettura(monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni(_catalogo(), ritardo=0.02))
    body = _body(VOCI)

    async def prova():
        await lists.quick_warm(body)
        await asyncio.sleep(0.005)  # la scaldatura e' partita, non finita
        out = await lists.optimize_quick(body)
        await _fine_scaldature()
        return out

    out = asyncio.run(prova())
    assert sorted(sessioni.letture) == sorted(VOCI)
    assert out["n_findable"] == 8


def test_quick_warm_rispetta_strategia_e_zona(monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni(_catalogo()))

    async def prova():
        await lists.quick_warm(_body(["latte"], strategy="availability", radius_km=20))
        await _fine_scaldature()
        stessa = await lists.optimize_quick(_body(["latte"], strategy="availability", radius_km=20))
        altra = await lists.optimize_quick(_body(["latte"], radius_km=20))
        return stessa, altra

    stessa, altra = asyncio.run(prova())
    assert stessa["cache"] == {"hits": 1, "misses": 0}
    assert altra["cache"] == {"hits": 0, "misses": 1}
    assert [p["prefer_stock"] for _, p in sessioni.parametri] == [True, False]


def test_quick_warm_senza_voci_valide(monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni(_catalogo()))

    async def prova():
        risposta = await lists.quick_warm(_body(["a", " "]))
        return risposta, len(lists._scaldature)

    assert asyncio.run(prova()) == ({"accepted": 0}, 0)
    assert sessioni.letture == []


def test_quick_warm_non_solleva_se_il_database_cade(monkeypatch):
    _usa(monkeypatch, Sessioni({}, errore=RuntimeError("database giu'")))

    async def prova():
        risposta = await lists.quick_warm(_body(["latte", "pane"]))
        await _fine_scaldature()  # nessuna eccezione esce dalla scaldatura
        return risposta

    assert asyncio.run(prova()) == {"accepted": 2}
    assert len(lists._quick_cache) == 0
    # Quando il database torna, "Calcola" legge normalmente.
    _usa(monkeypatch, Sessioni(_catalogo()))
    assert asyncio.run(lists.optimize_quick(_body(["latte", "pane"])))["n_findable"] == 2


def test_quick_warm_non_accoda_se_il_database_e_indietro(monkeypatch):
    monkeypatch.setattr(lists, "_MAX_IN_VOLO_PER_SCALDARE", 3)
    sessioni = _usa(monkeypatch, Sessioni(_catalogo(), ritardo=0.03))

    async def prova():
        prima = await lists.quick_warm(_body(VOCI[:4]))
        await asyncio.sleep(0.005)  # quattro letture in volo: oltre la soglia
        seconda = await lists.quick_warm(_body(VOCI[4:]))
        await _fine_scaldature()
        return prima, seconda

    assert asyncio.run(prova()) == ({"accepted": 4}, {"accepted": 0})
    assert sorted(sessioni.letture) == sorted(VOCI[:4])


def test_quick_warm_e_optimize_via_http(client, monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni(_catalogo(), ritardo=0.01))
    corpo = {"items": [{"query": v, "quantity": 1} for v in VOCI], "lat": 45.4, "lng": 9.3, "radius_km": 10}

    risposta = client.post("/api/v1/lists/quick-warm", json=corpo)
    assert risposta.status_code == 202
    assert risposta.json() == {"accepted": 8}

    scadenza = time.time() + 5
    while len(lists._quick_cache) < 8 and time.time() < scadenza:
        time.sleep(0.01)
    assert len(lists._quick_cache) == 8

    calcola = client.post("/api/v1/lists/optimize-quick", json=corpo)
    assert calcola.status_code == 200
    out = calcola.json()
    assert out["cache"] == {"hits": 8, "misses": 0} and isinstance(out["timing_ms"], int)
    assert out["n_findable"] == 8 and len(sessioni.letture) == 8
    # Un'altra lista passa dal database (finto) anche via HTTP: nessuna
    # sessione di richiesta, nessuna identita'.
    altra = client.post("/api/v1/lists/optimize-quick", json={**corpo, "items": [{"query": "zz introvabile"}]})
    assert altra.status_code == 200 and altra.json()["cache"] == {"hits": 0, "misses": 1}


def test_quick_warm_via_http_lista_vuota_o_sbagliata(client, monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni(_catalogo()))
    vuota = client.post("/api/v1/lists/quick-warm", json={"items": [], "lat": 45.4, "lng": 9.3})
    assert vuota.status_code == 202 and vuota.json() == {"accepted": 0}
    assert client.post("/api/v1/lists/quick-warm", json={"items": []}).status_code == 422
    # optimize-quick, invece, una lista vuota la rifiuta come prima.
    assert client.post("/api/v1/lists/optimize-quick", json={"items": [], "lat": 45.4, "lng": 9.3}).status_code == 400
    assert sessioni.letture == []


def test_quick_warm_tronca_come_optimize(monkeypatch):
    voci = [f"voce{i:02d}" for i in range(45)]
    sessioni = _usa(monkeypatch, Sessioni({}))

    async def prova():
        risposta = await lists.quick_warm(_body(voci))
        await _fine_scaldature()
        return risposta

    assert asyncio.run(prova()) == {"accepted": 40}
    # Nessuna voce ha righe: per ognuna anche la query di riserva.
    assert len(sessioni.letture) == 80 and len(set(sessioni.letture)) == 40


# ── articoli: i prodotti di ogni negozio del piano netto ────────────────────

def _scenario_due_negozi_stessa_catena():
    """f1 e f2 sono della stessa catena: single_ranking ne tiene uno solo,
    ma il piano diviso li usa tutti e due."""
    return {
        "latte": [
            _riga("f1", "famila", 10.0, "latte"), _riga("f2", "famila", 30.0, "latte"),
            _riga("e", "esselunga", 29.0, "latte", online=True),
        ],
        "caffe": [
            _riga("f1", "famila", 30.0, "caffe"), _riga("f2", "famila", 10.0, "caffe"),
            _riga("e", "esselunga", 28.0, "caffe", online=True),
        ],
        "pane": [_riga("f1", "famila", 12.0, "pane"), _riga("f2", "famila", 31.0, "pane")],
    }


def _controlla_articoli(out, catalogo, voci, quantita):
    """`articoli` corrisponde a `voci` e porta i dati del negozio GIUSTO."""
    negozi_visti = set()
    for modalita in ("ritiro", "consegna"):
        for opzione in ("singolo", "diviso"):
            piano = out["piano_netto"][modalita][opzione]
            if not piano:
                continue
            for negozio in piano["negozi"]:
                sid = negozio["store_id"]
                negozi_visti.add((opzione, sid))
                articoli = negozio["articoli"]
                assert [a["indice"] for a in articoli] == negozio["voci"]
                for a in articoli:
                    voce = voci[a["indice"]]
                    riga = next(r for r in catalogo[voce] if r["store_id"] == sid)
                    assert a == {
                        "indice": a["indice"],
                        "query": voce,
                        "quantity": quantita[a["indice"]],
                        "product_name": riga["product_name"],
                        "product_url": riga["product_url"],
                        "price": riga["price"],
                        "subtotal": round(riga["price"] * quantita[a["indice"]], 2),
                        "in_stock": riga["in_stock"],
                        "matched_product_id": riga["product_id"],
                        "matched_barcode": riga.get("barcode"),
                        "image_url": riga["image_url"],
                    }
                assert round(sum(a["subtotal"] for a in articoli), 2) == negozio["prodotti"]
    return negozi_visti


def test_articoli_corrispondono_a_voci_per_ogni_negozio_del_piano(monkeypatch):
    catalogo = _scenario_due_negozi_stessa_catena()
    voci = ["latte", "caffe", "pane"]
    _usa(monkeypatch, Sessioni(catalogo))
    body = _body([lists.QuickItem(query="latte", quantity=2), "caffe", lists.QuickItem(query="pane", quantity=3)])
    quantita = [2.0, 1.0, 3.0]

    async def prova():
        fredda = await lists.optimize_quick(body)
        calda = await lists.optimize_quick(body)
        diretta = await lists.optimize_quick(body, db=DbEsplicito([catalogo[v] for v in voci]))
        return fredda, calda, diretta

    fredda, calda, diretta = asyncio.run(prova())
    assert calda["cache"] == {"hits": 3, "misses": 0}
    for out in (fredda, calda, diretta):  # dal database, dalla cache, da sessione esplicita
        visti = _controlla_articoli(out, catalogo, voci, quantita)
        # Il piano diviso usa f1 e f2...
        assert {("diviso", "f1"), ("diviso", "f2")} <= visti
        diviso = out["piano_netto"]["ritiro"]["diviso"]
        per_negozio = {n["store_id"]: n for n in diviso["negozi"]}
        assert [a["query"] for a in per_negozio["f1"]["articoli"]] == ["latte", "pane"]
        assert [(a["query"], a["price"], a["product_url"]) for a in per_negozio["f2"]["articoli"]] == [
            ("caffe", 10.0, "https://f2.test/caffe"),
        ]
        # ...ma single_ranking tiene un solo negozio per catena: senza
        # `articoli` i prodotti dell'altro non sarebbero nella risposta.
        nel_ranking = {s["store_id"] for s in out["single_ranking"]}
        assert not {"f1", "f2"} <= nel_ranking
        # Le mappe di servizio non escono.
        for negozio in out["single_ranking"] + [out["best_single"]]:
            assert not [k for k in negozio if k.startswith("_")]
        json.dumps(out)
    assert _senza_tempi(fredda) == _senza_tempi(calda) == _senza_tempi(diretta)


def test_articoli_anche_con_un_solo_negozio_e_voci_mancanti(monkeypatch):
    catalogo = {"latte": [_riga("m", "md", 0.99, "latte", in_stock=None)], "caffe": []}
    _usa(monkeypatch, Sessioni(catalogo))
    out = asyncio.run(lists.optimize_quick(_body(["latte", "caffe"], strategy="fewest_stores")))
    assert out["not_found"] == ["caffe"]
    for modalita in ("ritiro", "consegna"):
        piano = out["piano_netto"][modalita]
        assert piano["diviso"] is None
        (negozio,) = piano["singolo"]["negozi"]
        assert negozio["voci"] == [0]
        (articolo,) = negozio["articoli"]
        assert articolo["indice"] == 0 and articolo["price"] == 0.99 and articolo["in_stock"] is None
        assert articolo["product_url"] == "https://m.test/latte"


def test_senza_negozi_il_piano_non_ha_articoli(monkeypatch):
    _usa(monkeypatch, Sessioni({}))
    out = asyncio.run(lists.optimize_quick(_body(["latte"])))
    for modalita in ("ritiro", "consegna"):
        assert out["piano_netto"][modalita]["singolo"] is None
        assert out["piano_netto"][modalita]["diviso"] is None


# ── Le query: parametri e forma ─────────────────────────────────────────────

def _bind(statement):
    return set(statement.compile().params)


def test_le_query_ricevono_tutti_e_soli_i_loro_parametri(monkeypatch):
    # Il database finto non legge l'SQL: un bind param dimenticato si vedrebbe
    # solo in produzione. Qui si confrontano i nomi nella query con quelli passati.
    sessioni = _usa(monkeypatch, Sessioni({}))
    asyncio.run(lists.optimize_quick(_body([lists.QuickItem(query="Caffè macinato", product_id=PID)])))
    (per_id, parametri_id), (per_testo, parametri_testo), (riserva, parametri_riserva) = sessioni.parametri
    assert riserva is lists._QUICK_ITEM_ZONA_SQL and _bind(riserva) == set(parametri_riserva)
    assert per_id is lists._QUICK_ITEM_BY_ID_SQL and per_testo is lists._QUICK_ITEM_SQL
    assert _bind(per_id) == set(parametri_id)
    assert _bind(per_testo) == set(parametri_testo)
    assert parametri_id["pid"] == PID
    assert parametri_testo["q"] == "caffè macinato" and parametri_testo["q_tsquery"] == "caffe macinato"
    assert parametri_testo["q_like"] == "%macinat%"
    assert parametri_testo["radius_m"] == 5000.0 and parametri_testo["prefer_stock"] is False


@pytest.mark.parametrize("query", [lists._QUICK_ITEM_SQL, lists._QUICK_ITEM_BY_ID_SQL])
def test_le_query_leggono_i_prezzi_solo_nei_negozi_della_zona(query):
    sql = " ".join(query.text.split())
    # I prezzi si cercano per coppia prodotto/negozio (indice product_id, store_id)...
    assert "pr.product_id = p.id AND pr.is_current = TRUE" in sql
    assert (
        "AND pr.store_id = ANY(ARRAY( SELECT zs.id FROM stores zs JOIN chains zc ON zs.chain_id = zc.id "
        "WHERE zs.is_active = TRUE AND"
    ) in sql
    # ...e l'elenco dei negozi usa la STESSA condizione di zona della query.
    zona_elenco = " ".join(lists._zona_sql("zs", "zc").split())
    zona_query = " ".join(lists._zona_sql("s", "c").split())
    assert zona_elenco in sql and zona_query in sql
    assert zona_elenco.replace("zs.", "s.").replace("zc.", "c.") == zona_query
    # Nessun cast scritto :param::tipo (il parser dei bind non lo regge).
    assert not re.search(r":[a-z_]+::", query.text)


def test_il_prefiltro_dei_candidati_viene_prima_delle_condizioni_costose():
    sql = " ".join(lists._QUICK_ITEM_SQL.text.split())
    prefiltro = sql.index("LIKE :q_like")
    recinto = sql.index("OFFSET 0 ) p WHERE (")
    espressioni_regolari = sql.index("p.nome_n ~ :q_word_re OR")
    full_text = sql.index("@@ plainto_tsquery('simple', :q_tsquery) ) AND NOT")
    assert prefiltro < recinto < espressioni_regolari < full_text
    assert sql.count("LIKE :q_like") == 1
    assert 'COLLATE "C"' in lists._PREFILTER_SQL and lists._PREFILTER_SQL in lists._QUICK_ITEM_SQL.text
    # Nome e marca senza accenti si calcolano una volta sola, dentro il recinto
    # del prefiltro: solo per le righe che lo hanno passato.
    assert lists._QUICK_ITEM_SQL.text.count(lists._norm_sql("pp.name")) == 1
    assert sql.index("AS nome_n") < recinto and "lower(p.name)" not in sql
    # Pareggi risolti sempre allo stesso modo.
    assert "p.updated_at DESC NULLS LAST, p.id LIMIT 80" in sql
    assert sql.rstrip().endswith("pr.price ASC, p.id, pr.id")
    assert " ".join(lists._QUICK_ITEM_BY_ID_SQL.text.split()).endswith("pr.price ASC, pr.id")


# ── Il prefiltro non deve mai scartare un prodotto che la ricerca accetta ───

@pytest.mark.parametrize("testo,atteso", [
    # Senza la vocale finale: li' puo' cadere un accento (vedi _prefilter_like).
    ("latte", "%latt%"),
    ("Latte", "%latt%"),
    ("pasta barilla", "%barill%"),         # la parola piu' lunga
    ("caffè", "%caff%"),                   # trova caffe, caffe' e caffè
    ("caffe", "%caff%"),
    ("caffè macinato", "%macinat%"),
    ("passata di pomodoro", "%pomodor%"),
    ("lavazza qualita rossa", "%lavazz%"),
    ("qualita oro", "%qualit%"),           # "Qualità"
    ("tè", "%t%"),                         # corta ma con l'accento: lenta, ma trova il tè
    ("ragu", "%rag%"),
    ("pane", "%pane%"),                    # corta e senza accento: resta intera
    ("riso scotti", "%scott%"),
    ("yogurt", "%yogurt%"),                # finisce per consonante
    ("muller", "%ller%"),                  # "Müller"
    ("olio extravergine", "%vergin%"),     # "extra vergine" e "extravergine"
    ("uova le naturelle", "%naturell%"),   # "le" non e' una parola chiave
    ("pasta alla norma", "%past%"),        # "alla" non e' richiesta: non puo' fare da ago
    ("con le", "%con%"),                   # solo parole vuote: si usano quelle
    ("olio 1l", "%olio%"),                 # le sigle con cifre non si usano
    ("7up", "%"),
    ("500 g", "%"),
    ("a b", "%"),                          # nessuna parola di almeno due lettere
    ("", "%"),
])
def test_prefilter_like(testo, atteso):
    assert lists._prefilter_like(testo) == atteso


@pytest.mark.parametrize("testo", [
    "latte", "caffè", "caffe decaffeinato", "pasta barilla", "tè verde", "olio extravergine",
    "coca-cola", "l'olio", "riso basmati 1kg", "acqua frizzante", "caffe caffe", "mele golden",
])
def test_la_parola_del_prefiltro_e_scritta_cosi_nella_ricerca(testo):
    # Se un domani _word_regex cercasse una parola in forma "morbida" (come gia'
    # fa con caffe -> "caff."), il prefiltro deve seguirla: la parola che
    # pretende deve comparire alla lettera nell'espressione regolare.
    ago = lists._prefilter_like(testo).strip("%")
    assert ago and ago.isalpha() and ago.isascii() and ago == ago.lower()
    assert ago in lists._word_regex(testo)


def _minuscolo_prefiltro(testo):
    """Quello che fa _PREFILTER_SQL: traduce i due caratteri speciali, poi abbassa solo A-Z."""
    testo = testo.replace("İ", "i").replace("K", "k")
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in testo)


# Il lower() di Postgres dipende da come e' stato creato il database: con ICU
# la I con il punto diventa "i" piu' un segno, con la libc diventa una "i"
# sola. Il prefiltro deve reggere in tutti e due i casi.
MINUSCOLI_DEL_DATABASE = {
    "icu": str.lower,
    "libc": lambda s: s.replace("İ", "i").lower(),
}


def _accettato_dalla_ricerca(testo, nome, marca, minuscolo=str.lower):
    """I tre rami della ricerca, rifatti in Python (`minuscolo` sta per il lower() di Postgres)."""
    classi = {"[^[:alnum:]_]": r"[^\w]", "[[:space:][:punct:]]": r"[\s\W_]"}
    regex = lists._word_regex(testo)
    for posix, python in classi.items():
        regex = regex.replace(posix, python)

    def pulito(valore):
        # _norm_sql: il lower() del database, poi via gli accenti
        return minuscolo(valore).translate(str.maketrans(lists._ACCENTATE, lists._SENZA_ACCENTO))

    nel_nome = re.search(regex, pulito(nome)) is not None
    nella_marca = re.search(regex, pulito(marca or "")) is not None
    parole_prodotto = set(re.findall(r"\w+", pulito(f"{nome} {marca or ''}")))
    chiave = lists._parole_chiave(testo)
    nel_full_text = bool(chiave) and set(chiave) <= parole_prodotto
    return nel_nome or nella_marca or nel_full_text


PRODOTTI = [
    ("Latte UHT Parzialmente Scremato 1 l", "Parmalat"),
    ("LATTE INTERO", None),
    ("Biscotti al latte", "Mulino Bianco"),
    ("CAFFÈ MACINATO QUALITÀ ORO", "LAVAZZA"),
    ("Caffe' Decaffeinato", "Kimbo"),
    ("Spaghetti n.5", "Barilla"),
    ("Pasta Fusilli 500 g", "BARILLA"),
    ("Tè verde in filtri", "Twinings"),
    ("Olio Extravergine di Oliva", "Monini"),
    ("Coca-Cola Zero 1,5 l", "Coca-Cola"),
    ("İstanbul kebab", "Sultan"),          # I con il punto: lower() la porta a "i"
    ("Acqua Kappa frizzante", None),       # simbolo del kelvin: lower() lo porta a "k"
    ("Riso Basmati", "Scotti"),
    ("Passata di Pomodoro", "MUTTI"),
    ("7UP Lattina", "7up"),
]
RICERCHE = [
    "latte", "caffè", "caffe macinato", "pasta barilla", "barilla", "tè", "olio", "coca cola",
    "istanbul", "kappa", "acqua kappa", "riso scotti", "passata di pomodoro", "mutti", "7up", "lavazza oro",
    "caffe lavazza", "lavazza qualita oro", "qualita oro", "te verde",
]


@pytest.mark.parametrize("database", sorted(MINUSCOLI_DEL_DATABASE))
def test_il_prefiltro_non_scarta_cio_che_la_ricerca_accetta(database):
    minuscolo = MINUSCOLI_DEL_DATABASE[database]
    accettati = []
    for testo in RICERCHE:
        ago = lists._prefilter_like(testo).strip("%")
        for nome, marca in PRODOTTI:
            if _accettato_dalla_ricerca(testo, nome, marca, minuscolo):
                accettati.append((testo, nome))
                assert ago in _minuscolo_prefiltro(f"{nome} {marca or ''}"), (testo, nome, marca)
    assert len(accettati) >= 15  # la prova non e' vuota
    # I due caratteri speciali sono davvero in gioco.
    assert ("kappa", "Acqua Kappa frizzante") in accettati
    # Gli accenti non contano: la voce arriva senza, il nome li ha.
    assert ("caffe lavazza", "CAFFÈ MACINATO QUALITÀ ORO") in accettati
    assert ("qualita oro", "CAFFÈ MACINATO QUALITÀ ORO") in accettati
    assert (("istanbul", "İstanbul kebab") in accettati) == (database == "libc")
    # E il prefiltro scarta davvero qualcosa.
    assert "latte" not in _minuscolo_prefiltro("Spaghetti n.5 Barilla")


# ── Copia del catalogo in memoria: candidati per id invece del LIKE ─────────

def _accendi_indice(monkeypatch, catalogo_testi, ritardo=0.0, errore=None, pronto=False):
    """Accende lists._indice_prodotti con un caricamento finto (niente database).

    `pronto`: la copia c'e' gia' (come dopo la prima lettura).
    """
    caricamenti = []

    async def carica():
        caricamenti.append(1)
        if ritardo:
            await asyncio.sleep(ritardo)
        if errore:
            raise errore
        return catalogo_testi

    indice = lists.IndiceTesti(ttl_s=900, max_eta_s=3600)
    if pronto:
        indice.imposta(catalogo_testi)
    monkeypatch.setattr(lists, "_indice_prodotti", indice)
    monkeypatch.setattr(lists, "_carica_indice", carica)
    return caricamenti


TESTI = [
    ("a0000000-0000-0000-0000-000000000001", "latte intero parmalat"),
    ("a0000000-0000-0000-0000-000000000002", "biscotti al latte mulino bianco"),
    ("a0000000-0000-0000-0000-000000000003", "caffe' macinato lavazza"),
]


def test_con_la_copia_del_catalogo_la_query_legge_solo_quegli_id(monkeypatch):
    catalogo = _catalogo(["latte", "caffe", "pane"])
    sessioni = _usa(monkeypatch, Sessioni(catalogo))
    caricamenti = _accendi_indice(monkeypatch, TESTI, pronto=True)
    out = asyncio.run(lists.optimize_quick(_body(["Latte", "caffe", "pane"])))
    assert caricamenti == []                                # copia fresca: nessuna rilettura
    per_voce = {p["q"]: (st, p) for st, p in sessioni.parametri}
    st, p = per_voce["latte"]
    assert st is lists._QUICK_ITEM_IDS_SQL and _bind(st) == set(p)
    assert p["q_ids"] == [TESTI[0][0], TESTI[1][0]] and p["q_like"] == "%latt%"
    assert per_voce["caffe"][1]["q_ids"] == [TESTI[2][0]]   # "caff", come _word_regex
    assert per_voce["pane"][1]["q_ids"] == []               # nessun prodotto: nessun candidato
    # Stessa risposta del percorso con il LIKE (le righe le decide il database).
    monkeypatch.setattr(lists, "_indice_prodotti", None)
    lists._quick_cache.clear()
    senza = asyncio.run(lists.optimize_quick(_body(["Latte", "caffe", "pane"])))
    assert _senza_tempi(out) == _senza_tempi(senza)


def test_la_query_per_id_conserva_il_like_e_il_resto(monkeypatch):
    con_id, con_like = lists._QUICK_ITEM_IDS_SQL.text, lists._QUICK_ITEM_SQL.text
    assert "pp.id = ANY(CAST(CAST(:q_ids AS text[]) AS uuid[]))" in con_id
    # Unica differenza: la condizione sugli id, in AND con il LIKE di sempre.
    assert con_id.replace("pp.id = ANY(CAST(CAST(:q_ids AS text[]) AS uuid[])) AND ", "") == con_like


def test_voce_in_cache_non_cerca_nella_copia(monkeypatch):
    _usa(monkeypatch, Sessioni(_catalogo(["latte"])))
    _accendi_indice(monkeypatch, TESTI, pronto=True)
    asyncio.run(lists.optimize_quick(_body(["latte"])))
    cercate = []
    originale = lists._indice_prodotti.cerca
    monkeypatch.setattr(lists._indice_prodotti, "cerca", lambda *a: cercate.append(a) or originale(*a))
    out = asyncio.run(lists.optimize_quick(_body(["latte"])))
    assert out["cache"] == {"hits": 1, "misses": 0} and cercate == []


def test_finche_la_copia_non_c_e_si_usa_il_like_senza_aspettare(monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni(_catalogo(["latte"])))
    _accendi_indice(monkeypatch, TESTI, ritardo=0.3)

    async def prova():
        primo = await lists.optimize_quick(_body(["latte"]))
        await asyncio.sleep(0.4)              # la rilettura finisce in background
        secondo = await lists.optimize_quick(_body(["latte"], radius_km=7))
        return primo, secondo

    primo, secondo = asyncio.run(prova())
    (st1, _), (st2, _) = sessioni.parametri
    assert st1 is lists._QUICK_ITEM_SQL and st2 is lists._QUICK_ITEM_IDS_SQL
    assert primo["single_ranking"] == secondo["single_ranking"]


def test_copia_che_non_si_carica_non_blocca_nulla(monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni(_catalogo(["latte"])))
    caricamenti = _accendi_indice(monkeypatch, TESTI, errore=ConnectionError("giu'"))
    out = asyncio.run(lists.optimize_quick(_body(["latte"])))
    assert caricamenti == [1] and out["not_found"] == []
    assert sessioni.parametri[0][0] is lists._QUICK_ITEM_SQL
    # Dopo l'errore non si riprova a ogni richiesta (pausa).
    asyncio.run(lists.optimize_quick(_body(["latte"], radius_km=7)))
    assert caricamenti == [1]


def test_quick_warm_carica_anche_la_copia(monkeypatch):
    sessioni = _usa(monkeypatch, Sessioni(_catalogo(["latte"])))
    caricamenti = _accendi_indice(monkeypatch, TESTI)

    async def prova():
        await lists.quick_warm(_body(["latte"]))
        await asyncio.gather(*list(lists._scaldature))

    asyncio.run(prova())
    # La scaldatura non aspetta la copia (usa il LIKE), ma la fa leggere.
    assert caricamenti == [1] and sessioni.parametri[0][0] is lists._QUICK_ITEM_SQL
    assert lists._indice_prodotti.pronto


def test_esclusioni_anche_con_piu_parole():
    """ "tonno rio mare" esclude il pate'; se l'utente lo scrive, no."""
    import re as _re

    from app.api.v1.endpoints.lists import _irrelevant_regex

    def esclude(query: str, nome: str) -> bool:
        posix = _irrelevant_regex(query)
        if posix == r"$^":
            return False
        py = posix.replace("[^[:alnum:]_]", r"\W").replace("[[:alnum:]_]", r"\w")
        return _re.search(py, nome.lower()) is not None

    assert esclude("tonno rio mare", "Rio Mare Paté Tonno 100 g")
    assert not esclude("tonno rio mare", "Rio Mare Tonno all'Olio di Oliva 3x80 g")
    assert not esclude("tonno rio mare pate", "Rio Mare Paté Tonno 100 g")
    assert not esclude("pasta sfoglia", "Pasta Sfoglia Rotonda 230 g")
    assert not esclude("caffe latte", "Caffe Latte 250 ml")
    assert esclude("latte", "Latte Detergente Corpo")


# ── Offerte nazionali dei discount: nel piano, sul punto vendita vicino ─────
# Lidl, Penny e Aldi tengono le offerte su un solo negozio nazionale
# ("lidl-offerte"...). La query le fa entrare se la catena ha un punto vendita
# nel raggio, e le attribuisce a quello: qui si prova com'e' scritta e che
# cosa ne fa la risposta. I numeri sono quelli veri di Crema il 2026-12-05.

_TUTTE_LE_QUERY = [
    "_QUICK_ITEM_SQL", "_QUICK_ITEM_IDS_SQL", "_QUICK_ITEM_ZONA_SQL",
    "_QUICK_ITEM_IDS_ZONA_SQL", "_QUICK_ITEM_BY_ID_SQL",
]


def _riga_lidl(price, voce, original_price=None, barcode="lidl_11151157"):
    """La riga che la query rende per un'offerta di lidl-offerte vista da Crema."""
    return {
        **_riga("lidl-crema", "lidl", price, voce),
        "store_name": "Lidl Crema", "external_id": "IT00371", "distance_km": 1.14,
        "source": "lidl", "original_price": original_price, "promo_label": "Offerta Lidl",
        "barcode": barcode,
    }


def _con_codice(riga, codice):
    return {**riga, "barcode": codice}


def test_negozi_offerte_nazionali_senza_md():
    from app.core import geo_coverage

    assert geo_coverage.NEGOZI_OFFERTE_NAZIONALI == ("aldi-offerte", "lidl-offerte", "penny-offerte")
    # MD Budrio e' un negozio vero: non e' (ancora) il volantino di tutta Italia.
    assert "md-pv-1" not in geo_coverage.NEGOZI_OFFERTE_NAZIONALI
    assert geo_coverage.negozi_offerte_param() == "aldi-offerte,lidl-offerte,penny-offerte"
    parametri, _chiave = lists._contesto_zona(45.3645, 9.6855, 5000.0, False)
    assert parametri["negozi_offerte"] == "aldi-offerte,lidl-offerte,penny-offerte"


def test_aggiungere_un_negozio_offerte_e_una_riga(monkeypatch):
    from app.core import geo_coverage

    monkeypatch.setattr(
        geo_coverage, "NEGOZI_OFFERTE_NAZIONALI", geo_coverage.NEGOZI_OFFERTE_NAZIONALI + ("md-pv-1",)
    )
    parametri, _chiave = lists._contesto_zona(45.3645, 9.6855, 5000.0, False)
    assert parametri["negozi_offerte"].split(",")[-1] == "md-pv-1"


@pytest.mark.parametrize("query", _TUTTE_LE_QUERY)
def test_la_zona_comprende_le_offerte_delle_catene_con_un_negozio_nel_raggio(query):
    sql = " ".join(getattr(lists, query).text.split())
    fisico = " ".join(lists._punto_vendita_nel_raggio_sql("vf").split())
    # Un punto vendita vero: attivo, nel raggio, ne' online ne' "offerte".
    assert fisico.startswith(
        "vf.is_active = TRUE AND vf.external_id NOT LIKE '%-online' "
        "AND vf.external_id NOT LIKE '%-offerte' AND ST_DWithin( vf.coordinates::geography,"
    )
    for s in ("zs", "s"):  # nell'elenco dei negozi e nella condizione finale
        assert (
            f"OR ({s}.external_id = ANY(string_to_array(:negozi_offerte, ',')) AND EXISTS ( "
            f"SELECT 1 FROM stores vf WHERE vf.chain_id = {s}.chain_id AND {fisico} ))"
        ) in sql
    # Il negozio "offerte" deve essere attivo anche lui (md-offerte non lo e').
    assert "JOIN stores s ON pr.store_id = s.id AND s.is_active = TRUE" in sql
    # Stesse regole di freschezza e di scadenza delle altre righe: una sola
    # WHERE finale, nessun ramo a parte per le offerte.
    assert sql.count("pr.scraped_at >= NOW() - make_interval(") == (2 if "_ZONA_" in query else 1)
    assert not re.search(r":[a-z_]+::", sql)


@pytest.mark.parametrize("query", _TUTTE_LE_QUERY)
def test_la_riga_di_un_offerta_nazionale_va_al_punto_vendita_piu_vicino(query):
    sql = " ".join(getattr(lists, query).text.split())
    vicino = " ".join(lists._punto_vendita_nel_raggio_sql("vicino").split())
    assert (
        "LEFT JOIN LATERAL ( SELECT vicino.id FROM stores vicino "
        "WHERE s.external_id = ANY(string_to_array(:negozi_offerte, ',')) "
        f"AND vicino.chain_id = s.chain_id AND {vicino} "
        "ORDER BY ST_Distance(vicino.coordinates::geography, ST_Point(:lng, :lat)::geography), vicino.id "
        "LIMIT 1 ) fisico ON TRUE JOIN stores n ON n.id = COALESCE(fisico.id, s.id)"
    ) in sql
    # Una riga per negozio MOSTRATO, e sono suoi id, nome, servizi e distanza.
    assert "SELECT DISTINCT ON (n.id) n.id::text AS store_id, n.name AS store_name," in sql
    assert "n.has_delivery AS has_delivery, n.has_click_collect AS has_click_collect," in sql
    assert "(n.external_id LIKE '%-online') AS is_online, n.external_id AS external_id," in sql
    assert "ST_Distance( n.coordinates::geography, ST_Point(:lng, :lat)::geography )" in sql
    assert " ORDER BY n.id, " in sql
    for vecchia in ("s.id::text", "s.name ", "s.has_delivery", "DISTINCT ON (s.id)", "ORDER BY s.id"):
        assert vecchia not in sql
    # La provenienza resta quella della riga di prezzo.
    assert "pr.source AS source, pr.promo_expires AS promo_expires," in sql


def test_offerta_lidl_nel_piano_sul_negozio_vicino(monkeypatch):
    catalogo = {
        "broccoli": [
            _riga_lidl(0.99, "broccoli", original_price=1.69),
            _con_codice(_riga("f1", "famila", 2.59, "broccoli"), "8003100831903"),
            _con_codice(_riga("e1", "esselunga", 2.99, "broccoli", online=True), "esselunga-747066"),
        ],
        # Senza prezzo barrato e senza scadenza la riga afferma un prezzo, non
        # uno sconto: resta "prezzo in negozio" (regola di price_origin).
        "carote": [
            _riga_lidl(1.19, "carote", barcode="lidl_11151143"),
            _con_codice(_riga("f1", "famila", 0.79, "carote"), "8015608000071"),
        ],
    }
    _usa(monkeypatch, Sessioni(catalogo))
    out = asyncio.run(lists.optimize_quick(_body(["broccoli", "carote"], lat=45.3645, lng=9.6855)))

    lidl = next(s for s in out["single_ranking"] if s["chain_slug"] == "lidl")
    assert (lidl["store_id"], lidl["store_name"], lidl["distance_km"], lidl["is_online"]) == (
        "lidl-crema", "Lidl Crema", 1.14, False,
    )
    broccoli, carote = lidl["items"]
    assert broccoli["origine"] == "volantino" and broccoli["origine_label"].startswith("offerta volantino")
    assert carote["origine"] == "negozio" and carote["origine_label"] == "prezzo in negozio"
    # Il negozio somma un'offerta a tempo e un prezzo di scaffale: lo dice.
    assert lidl["avviso"]
    # Nello split la voce piu' economica viene da Lidl, come un negozio qualunque.
    scelte = {i["query"]: s["store_name"] for s in out["multi_store"]["stores"] for i in s["items"]}
    assert scelte == {"broccoli": "Lidl Crema", "carote": "famila f1"}
    # Un negozio fisico per il piano netto: niente minimo, niente consegna.
    negozi_piano = {
        n["store_id"] for piano in out["piano_netto"].values()
        for opzione in ("singolo", "diviso") if piano.get(opzione)
        for n in piano[opzione]["negozi"]
    }
    assert negozi_piano  # il piano si calcola anche con Lidl tra i negozi
    json.dumps(out)


# ── matched_barcode ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("query", _TUTTE_LE_QUERY)
def test_ogni_query_legge_il_codice_a_barre(query):
    sql = " ".join(getattr(lists, query).text.split())
    assert sql.count("p.barcode AS barcode,") == 1


def test_matched_barcode_in_ogni_voce_della_risposta(monkeypatch):
    catalogo = {
        "latte": [
            _con_codice(_riga("f1", "famila", 1.0, "latte"), "8003100831903"),
            _con_codice(_riga("e1", "esselunga", 1.2, "latte", online=True), "esselunga-747066"),
        ],
        # Pseudo-codice interno: esce cosi' com'e'. Prodotto senza codice: None.
        "pane": [
            _con_codice(_riga("f1", "famila", 2.0, "pane"), "eurospin_123"),
            _con_codice(_riga("e1", "esselunga", 1.5, "pane", online=True), None),
        ],
        PID: [_riga_lidl(0.99, "broccoli", original_price=1.69)],
    }
    _usa(monkeypatch, Sessioni(catalogo))
    body = _body(["latte", "pane", lists.QuickItem(query="broccoli", product_id=PID)])

    async def prova():
        fredda = await lists.optimize_quick(body)
        calda = await lists.optimize_quick(body)
        diretta = await lists.optimize_quick(
            body, db=DbEsplicito([catalogo["latte"], catalogo["pane"], catalogo[PID]])
        )
        return fredda, calda, diretta

    fredda, calda, diretta = asyncio.run(prova())
    assert calda["cache"] == {"hits": 3, "misses": 0}
    # Dal database, dalla cache e da sessione esplicita: stessa risposta.
    assert _senza_tempi(fredda) == _senza_tempi(calda) == _senza_tempi(diretta)

    per_negozio = {s["store_id"]: {i["query"]: i["matched_barcode"] for i in s["items"]}
                   for s in fredda["single_ranking"]}
    assert per_negozio == {
        "f1": {"latte": "8003100831903", "pane": "eurospin_123"},
        "e1": {"latte": "esselunga-747066", "pane": None},
        "lidl-crema": {"broccoli": "lidl_11151157"},  # prodotto scelto (match esatto), riga da volantino
    }
    assert fredda["best_single"]["items"][0]["matched_barcode"] == "esselunga-747066"
    nello_split = {i["query"]: i["matched_barcode"] for s in fredda["multi_store"]["stores"] for i in s["items"]}
    assert nello_split == {"latte": "8003100831903", "pane": None, "broccoli": "lidl_11151157"}
    articoli = [
        a for piano in fredda["piano_netto"].values() for opzione in ("singolo", "diviso") if piano.get(opzione)
        for n in piano[opzione]["negozi"] for a in n["articoli"]
    ]
    assert articoli and all("matched_barcode" in a for a in articoli)
    for a in articoli:
        assert a["matched_barcode"] in ("8003100831903", "esselunga-747066", "eurospin_123", "lidl_11151157", None)


def test_matched_barcode_none_se_la_riga_non_lo_porta(monkeypatch):
    # Una riga senza la colonna (query vecchia in cache, database finto) non
    # rompe la risposta: il campo c'e' e vale None.
    _usa(monkeypatch, Sessioni({"latte": [_riga("f1", "famila", 1.0, "latte")]}))
    out = asyncio.run(lists.optimize_quick(_body(["latte"])))
    assert out["best_single"]["items"][0]["matched_barcode"] is None
    assert out["multi_store"]["stores"][0]["items"][0]["matched_barcode"] is None
