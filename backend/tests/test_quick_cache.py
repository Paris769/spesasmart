"""Cache e corsie di optimize-quick (app/services/quick_cache.py).

Nessun database: orologio e sessioni sono finti, i tempi sono asyncio.sleep.
"""
import asyncio

import pytest

from app.services.quick_cache import IndiceTesti, Lanes, QuickCache


class Orologio:
    """Tempo finto, da spostare a mano."""

    def __init__(self):
        self.ora = 1000.0

    def __call__(self):
        return self.ora

    def avanti(self, secondi):
        self.ora += secondi


# ── Valori, scadenza, tetti ─────────────────────────────────────────────────

def test_valore_salvato_e_riletto():
    cache = QuickCache()
    assert cache.get("latte") == (False, None)
    assert cache.put("latte", [1, 2, 3])
    assert cache.get("latte") == (True, [1, 2, 3])
    assert "latte" in cache and "pane" not in cache
    assert len(cache) == 1


def test_valore_vuoto_e_none_restano_in_cache():
    # "Nessun negozio ha questa voce" e' una risposta, e costa quanto le altre.
    cache = QuickCache()
    cache.put("introvabile", [])
    cache.put("nulla", None)
    assert cache.get("introvabile") == (True, [])
    assert cache.get("nulla") == (True, None)


def test_scadenza():
    orologio = Orologio()
    cache = QuickCache(ttl_s=600, orologio=orologio)
    cache.put("latte", "prezzi")
    orologio.avanti(599)
    assert cache.get("latte") == (True, "prezzi")
    orologio.avanti(1)
    assert cache.get("latte") == (False, None)
    assert len(cache) == 0 and cache.peso_totale == 0


def test_riscrivere_una_chiave_rinnova_la_scadenza():
    orologio = Orologio()
    cache = QuickCache(ttl_s=600, orologio=orologio)
    cache.put("latte", "vecchi")
    orologio.avanti(500)
    cache.put("latte", "nuovi")
    orologio.avanti(500)  # 1000 s dalla prima scrittura, 500 dalla seconda
    assert cache.get("latte") == (True, "nuovi")
    assert len(cache) == 1


def test_le_scadute_escono_alla_scrittura_successiva():
    # Senza questo una voce mai piu' richiesta resterebbe in memoria per sempre.
    orologio = Orologio()
    cache = QuickCache(ttl_s=600, orologio=orologio)
    for i in range(50):
        cache.put(("vecchia", i), "x")
    orologio.avanti(601)
    cache.put("nuova", "y")
    assert len(cache) == 1 and cache.peso_totale == 1
    assert cache.espulse == 0  # scadute, non espulse per mancanza di spazio


def test_tetto_sul_numero_di_voci():
    cache = QuickCache(max_voci=3)
    for chiave in "abcde":
        cache.put(chiave, chiave.upper())
    assert len(cache) == 3
    # Escono le piu' vecchie: sono anche quelle che scadrebbero per prime.
    assert [c in cache for c in "abcde"] == [False, False, True, True, True]
    assert cache.espulse == 2


def test_tetto_sul_peso():
    # Il peso e' il numero di righe: e' quello che occupa memoria.
    cache = QuickCache(max_voci=100, max_peso=10, peso=len)
    cache.put("a", [0] * 4)
    cache.put("b", [0] * 4)
    assert cache.peso_totale == 8
    cache.put("c", [0] * 4)  # 12 > 10: esce la piu' vecchia
    assert "a" not in cache and "b" in cache and "c" in cache
    assert cache.peso_totale == 8
    cache.put("d", [0] * 9)  # per farle posto devono uscire tutte e due
    assert [c in cache for c in "abcd"] == [False, False, False, True]
    assert cache.peso_totale == 9


def test_valore_piu_grande_del_tetto_non_viene_tenuto():
    cache = QuickCache(max_peso=10, peso=len)
    cache.put("piccola", [0] * 3)
    assert cache.put("enorme", [0] * 11) is False
    assert "enorme" not in cache
    assert "piccola" in cache and cache.peso_totale == 3
    # E se la chiave c'era gia', il valore vecchio non resta li' a mentire.
    assert cache.put("piccola", [0] * 11) is False
    assert "piccola" not in cache and cache.peso_totale == 0


def test_peso_minimo_uno():
    # Anche una voce senza righe occupa un posto: il tetto sul peso vale.
    cache = QuickCache(max_voci=100, max_peso=3, peso=len)
    for i in range(5):
        cache.put(i, [])
    assert len(cache) == 3 and cache.peso_totale == 3


def test_clear():
    cache = QuickCache(peso=len)
    cache.put("a", [1, 2])
    cache.clear()
    assert len(cache) == 0 and cache.peso_totale == 0 and "a" not in cache


@pytest.mark.parametrize("argomenti", [{"ttl_s": 0}, {"max_voci": 0}, {"max_peso": 0}])
def test_parametri_non_validi(argomenti):
    with pytest.raises(ValueError):
        QuickCache(**argomenti)


# ── Single flight ───────────────────────────────────────────────────────────

def test_get_or_load_carica_una_volta_e_poi_serve_dalla_cache():
    async def prova():
        cache = QuickCache()
        chiamate = []

        async def carica():
            chiamate.append(1)
            return "prezzi"

        primo = await cache.get_or_load("latte", carica)
        secondo = await cache.get_or_load("latte", carica)
        return primo, secondo, len(chiamate), cache.stats()

    primo, secondo, chiamate, stats = asyncio.run(prova())
    assert primo == ("prezzi", False)   # ha atteso il database
    assert secondo == ("prezzi", True)  # servito dalla memoria
    assert chiamate == 1
    assert stats["hits"] == 1 and stats["misses"] == 1 and stats["caricamenti"] == 1


def test_single_flight_richieste_insieme_una_sola_lettura():
    async def prova():
        cache = QuickCache()
        chiamate = []

        async def carica():
            chiamate.append(1)
            await asyncio.sleep(0.02)
            return "prezzi"

        esiti = await asyncio.gather(*(cache.get_or_load("latte", carica) for _ in range(20)))
        return esiti, len(chiamate), cache.in_volo

    esiti, chiamate, in_volo = asyncio.run(prova())
    assert chiamate == 1
    # Nessuno l'ha trovato in cache: tutti hanno atteso la stessa lettura.
    assert esiti == [("prezzi", False)] * 20
    assert in_volo == 0


def test_single_flight_chiavi_diverse_letture_diverse():
    async def prova():
        cache = QuickCache()
        lette = []

        def carica(chiave):
            async def _carica():
                lette.append(chiave)
                await asyncio.sleep(0.01)
                return chiave.upper()
            return _carica

        esiti = await asyncio.gather(*(cache.get_or_load(c, carica(c)) for c in "abcab"))
        return esiti, sorted(lette)

    esiti, lette = asyncio.run(prova())
    assert lette == ["a", "b", "c"]
    assert [valore for valore, _ in esiti] == ["A", "B", "C", "A", "B"]


def test_errore_arriva_a_tutti_e_non_va_in_cache():
    async def prova():
        cache = QuickCache()
        chiamate = []

        async def carica():
            chiamate.append(1)
            await asyncio.sleep(0.01)
            if len(chiamate) == 1:
                raise RuntimeError("database giu'")
            return "prezzi"

        esiti = await asyncio.gather(
            *(cache.get_or_load("latte", carica) for _ in range(3)), return_exceptions=True
        )
        dopo = await cache.get_or_load("latte", carica)  # si riprova: niente errore in cache
        return esiti, dopo, len(chiamate), cache.in_volo

    esiti, dopo, chiamate, in_volo = asyncio.run(prova())
    assert all(isinstance(e, RuntimeError) for e in esiti)
    assert dopo == ("prezzi", False)
    assert chiamate == 2 and in_volo == 0


def test_chi_parte_e_se_ne_va_non_ferma_la_lettura():
    # Il client chiude la richiesta a meta': la lettura finisce lo stesso e il
    # valore resta in cache per la richiesta dopo (e' cosi' che quick-warm
    # scalda anche se nessuno aspetta).
    async def prova():
        cache = QuickCache()
        chiamate = []

        async def carica():
            chiamate.append(1)
            await asyncio.sleep(0.05)
            return "prezzi"

        primo = asyncio.ensure_future(cache.get_or_load("latte", carica))
        await asyncio.sleep(0.01)
        secondo = asyncio.ensure_future(cache.get_or_load("latte", carica))
        await asyncio.sleep(0.01)
        primo.cancel()
        with pytest.raises(asyncio.CancelledError):
            await primo
        return await secondo, cache.get("latte"), len(chiamate)

    secondo, in_cache, chiamate = asyncio.run(prova())
    assert secondo == ("prezzi", False)
    assert in_cache == (True, "prezzi")
    assert chiamate == 1


def test_dopo_la_scadenza_si_rilegge():
    orologio = Orologio()

    async def prova():
        cache = QuickCache(ttl_s=600, orologio=orologio)
        chiamate = []

        async def carica():
            chiamate.append(1)
            return f"prezzi {len(chiamate)}"

        a = await cache.get_or_load("latte", carica)
        orologio.avanti(601)
        b = await cache.get_or_load("latte", carica)
        c = await cache.get_or_load("latte", carica)
        return a, b, c

    assert asyncio.run(prova()) == (("prezzi 1", False), ("prezzi 2", False), ("prezzi 2", True))


def test_la_stessa_cache_regge_piu_event_loop():
    # I test (e solo loro) aprono un event loop per prova sulla stessa cache.
    cache = QuickCache()

    async def carica():
        await asyncio.sleep(0)
        return "prezzi"

    assert asyncio.run(cache.get_or_load("a", carica)) == ("prezzi", False)
    assert asyncio.run(cache.get_or_load("b", carica)) == ("prezzi", False)
    assert asyncio.run(cache.get_or_load("a", carica)) == ("prezzi", True)


# ── Corsie ──────────────────────────────────────────────────────────────────

class Risorse:
    """Fabbrica di risorse finte (stanno per le sessioni del database)."""

    def __init__(self, errore_apertura=None):
        self.aperte_in_tutto = 0
        self.aperte_ora = 0
        self.picco_aperte = 0
        self.errore_apertura = errore_apertura  # lista di errori da sollevare, in ordine

    def __call__(self):
        return _Risorsa(self)


class _Risorsa:
    def __init__(self, fabbrica):
        self.fabbrica = fabbrica
        self.lavori_insieme = 0
        self.picco_lavori_insieme = 0
        self.lavori = 0

    async def __aenter__(self):
        f = self.fabbrica
        if f.errore_apertura:
            raise f.errore_apertura.pop(0)
        f.aperte_in_tutto += 1
        f.aperte_ora += 1
        f.picco_aperte = max(f.picco_aperte, f.aperte_ora)
        return self

    async def __aexit__(self, *exc):
        self.fabbrica.aperte_ora -= 1
        return False


def _lavoro(durata=0.01, esito=None, errore=None, registro=None):
    async def lavoro(risorsa):
        risorsa.lavori += 1
        risorsa.lavori_insieme += 1
        risorsa.picco_lavori_insieme = max(risorsa.picco_lavori_insieme, risorsa.lavori_insieme)
        try:
            if registro is not None:
                registro.append(("inizio", esito))
            await asyncio.sleep(durata)
            if errore:
                raise errore
            return esito, risorsa
        finally:
            risorsa.lavori_insieme -= 1
    return lavoro


def test_corsie_mai_piu_del_massimo_insieme_e_sessioni_riusate():
    async def prova():
        risorse = Risorse()
        corsie = Lanes(3, risorse)
        esiti = await asyncio.gather(*(corsie.run(_lavoro(esito=i)) for i in range(10)))
        return risorse, esiti

    risorse, esiti = asyncio.run(prova())
    assert [e for e, _ in esiti] == list(range(10))
    assert risorse.picco_aperte == 3          # il tetto e' rispettato e viene usato tutto
    assert risorse.aperte_in_tutto == 3       # 10 lavori su 3 sessioni, non 10 sessioni
    assert risorse.aperte_ora == 0            # a coda vuota le sessioni si chiudono
    usate = {id(r): r for _, r in esiti}.values()
    assert sum(r.lavori for r in usate) == 10
    # Su una sessione non girano mai due lavori insieme.
    assert all(r.picco_lavori_insieme == 1 for r in usate)


def test_corsie_un_lavoro_alla_volta_se_il_massimo_e_uno():
    async def prova():
        risorse = Risorse()
        corsie = Lanes(1, risorse)
        registro = []
        await asyncio.gather(*(corsie.run(_lavoro(esito=i, registro=registro)) for i in range(5)))
        return risorse, registro

    risorse, registro = asyncio.run(prova())
    assert risorse.picco_aperte == 1 and risorse.aperte_in_tutto == 1
    assert [esito for _, esito in registro] == [0, 1, 2, 3, 4]  # ordine di arrivo


def test_corsie_il_limite_vale_tra_richieste_diverse():
    # Due "richieste" che arrivano insieme si dividono le stesse corsie.
    async def prova():
        risorse = Risorse()
        corsie = Lanes(2, risorse)

        async def richiesta(n):
            return await asyncio.gather(*(corsie.run(_lavoro(esito=(n, i))) for i in range(4)))

        await asyncio.gather(richiesta("a"), richiesta("b"))
        return risorse

    risorse = asyncio.run(prova())
    assert risorse.picco_aperte == 2


def test_corsie_dopo_una_pausa_riaprono():
    async def prova():
        risorse = Risorse()
        corsie = Lanes(2, risorse)
        await corsie.run(_lavoro(esito="a"))
        chiuse_dopo_il_primo = risorse.aperte_ora
        await corsie.run(_lavoro(esito="b"))
        return risorse, chiuse_dopo_il_primo

    risorse, chiuse_dopo_il_primo = asyncio.run(prova())
    assert chiuse_dopo_il_primo == 0
    assert risorse.aperte_in_tutto == 2 and risorse.aperte_ora == 0


def test_corsie_errore_di_un_lavoro_non_ferma_gli_altri():
    async def prova():
        risorse = Risorse()
        corsie = Lanes(1, risorse)
        esiti = await asyncio.gather(
            corsie.run(_lavoro(esito="a")),
            corsie.run(_lavoro(errore=RuntimeError("query fallita"))),
            corsie.run(_lavoro(esito="c")),
            return_exceptions=True,
        )
        return risorse, esiti

    risorse, esiti = asyncio.run(prova())
    assert esiti[0][0] == "a" and esiti[2][0] == "c"
    assert isinstance(esiti[1], RuntimeError)
    # Dopo l'errore la sessione viene buttata: il lavoro dopo ne usa una nuova.
    assert esiti[0][1] is not esiti[2][1]
    assert risorse.aperte_in_tutto == 2 and risorse.aperte_ora == 0


def test_corsie_se_la_sessione_non_si_apre_la_coda_non_resta_ferma():
    async def prova():
        risorse = Risorse(errore_apertura=[ConnectionError("pooler pieno")])
        corsie = Lanes(1, risorse)
        esiti = await asyncio.wait_for(
            asyncio.gather(
                corsie.run(_lavoro(esito="a")),
                corsie.run(_lavoro(esito="b")),
                return_exceptions=True,
            ),
            timeout=5,
        )
        return risorse, esiti

    risorse, esiti = asyncio.run(prova())
    # L'errore va a UN lavoro (quello in testa); il successivo riprova e passa.
    assert isinstance(esiti[0], ConnectionError)
    assert esiti[1][0] == "b"
    assert risorse.aperte_ora == 0


def test_corsie_lavoro_abbandonato_non_viene_eseguito():
    async def prova():
        risorse = Risorse()
        corsie = Lanes(1, risorse)
        registro = []
        primo = asyncio.ensure_future(corsie.run(_lavoro(durata=0.05, esito="a", registro=registro)))
        secondo = asyncio.ensure_future(corsie.run(_lavoro(esito="b", registro=registro)))
        terzo = asyncio.ensure_future(corsie.run(_lavoro(esito="c", registro=registro)))
        await asyncio.sleep(0.01)
        secondo.cancel()  # se ne va mentre e' ancora in coda
        esiti = await asyncio.gather(primo, secondo, terzo, return_exceptions=True)
        return registro, esiti

    registro, esiti = asyncio.run(prova())
    assert [esito for _, esito in registro] == ["a", "c"]
    assert isinstance(esiti[1], asyncio.CancelledError)
    assert esiti[0][0] == "a" and esiti[2][0] == "c"


def test_corsie_reggono_piu_event_loop():
    risorse = Risorse()
    corsie = Lanes(2, risorse)

    async def giro():
        return await asyncio.gather(*(corsie.run(_lavoro(esito=i)) for i in range(5)))

    assert [e for e, _ in asyncio.run(giro())] == [0, 1, 2, 3, 4]
    assert [e for e, _ in asyncio.run(giro())] == [0, 1, 2, 3, 4]
    assert risorse.picco_aperte == 2 and risorse.aperte_ora == 0


def test_corsie_massimo_non_valido():
    with pytest.raises(ValueError):
        Lanes(0, Risorse())



# ── Copia del catalogo in memoria (IndiceTesti) ─────────────────────────────

CATALOGO = [
    ("p1", "latte intero parmalat"),
    ("p2", "biscotti al latte mulino bianco"),
    ("p3", "caffÈ macinato lavazza"),      # non ASCII: resta com'e'
    ("p4", "latte\nlatte di capra"),          # a capo nel nome: un testo solo
    ("p5", None),                             # nome mancante
    ("p6", "spaghetti n.5 barilla"),
]


def test_indice_cerca_per_sottostringa_una_volta_per_testo():
    indice = IndiceTesti()
    assert not indice.pronto and indice.cerca("latte", 100) is None
    indice.imposta(CATALOGO)
    assert indice.pronto and len(indice) == 6
    assert indice.cerca("latte", 100) == ["p1", "p2", "p4"]
    assert indice.cerca("caff", 100) == ["p3"]
    assert indice.cerca("barilla", 100) == ["p6"]
    assert indice.cerca("pane", 100) == []
    # Il confine tra due testi non crea corrispondenze.
    assert indice.cerca("barillalatte", 100) == []
    assert indice.cerca("bianco", 100) == ["p2"] and indice.cerca("caffe", 100) == []


def test_indice_none_quando_non_conviene_o_non_si_puo():
    indice = IndiceTesti()
    indice.imposta(CATALOGO)
    assert indice.cerca("latte", 2) is None     # troppi risultati: meglio il LIKE
    assert indice.cerca("latte", 3) == ["p1", "p2", "p4"]
    assert indice.cerca("", 10) is None
    assert indice.cerca("caffè", 10) is None   # solo parole ASCII
    assert indice.cerca("n.5", 10) is None      # solo lettere e cifre


def test_indice_coincide_con_la_ricerca_ingenua():
    testi = [(f"id{i}", t) for i, t in enumerate(
        ["aaa", "a", "", "banana", "ananas", "xanax", "na", "an", "nanàna", "zz"] * 3
    )]
    indice = IndiceTesti()
    indice.imposta(testi)
    for ago in ["a", "an", "na", "nan", "ana", "z", "zz", "aaa", "x", "q"]:
        atteso = [i for i, t in testi if ago in t]
        assert indice.cerca(ago, 1000) == atteso, ago


def test_indice_rilettura_scadenza_ed_errori():
    orologio = Orologio()
    indice = IndiceTesti(ttl_s=900, max_eta_s=3600, pausa_errore_s=60, orologio=orologio)
    chiamate = []

    async def carica_ok():
        chiamate.append("ok")
        await asyncio.sleep(0.01)
        return CATALOGO

    async def carica_ko():
        chiamate.append("ko")
        raise ConnectionError("giu'")

    async def prova():
        assert indice.da_rileggere()
        primo = indice.rileggi(carica_ok)
        assert indice.rileggi(carica_ok) is primo   # una rilettura alla volta
        assert indice.in_corso and not indice.da_rileggere()
        await primo
        assert indice.pronto and not indice.da_rileggere() and chiamate == ["ok"]

        orologio.avanti(901)                         # scaduta: si rilegge...
        assert indice.da_rileggere() and indice.pronto   # ...ma intanto si usa
        await indice.rileggi(carica_ko)              # fallita: non solleva
        assert indice.pronto and indice.cerca("latte", 10) == ["p1", "p2", "p4"]
        assert not indice.da_rileggere()             # pausa dopo l'errore
        orologio.avanti(61)
        assert indice.da_rileggere()

        orologio.avanti(3600)                        # troppo vecchia: non si usa
        assert not indice.pronto and indice.cerca("latte", 10) is None
        await indice.rileggi(carica_ok)
        assert indice.pronto and indice.letture == 2

    asyncio.run(prova())
    assert chiamate == ["ok", "ko", "ok"]
