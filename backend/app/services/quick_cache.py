"""Cache in memoria per le letture ripetute di optimize-quick.

Ogni voce della lista ("latte" vista da questa posizione) costa una query sul
database. I prezzi cambiano al massimo una volta al giorno: rileggerli a ogni
tocco dell'utente e' solo attesa. Qui stanno i due pezzi che servono per non
farlo, senza Redis e senza altri servizi:

- `QuickCache`: valori con scadenza, tetto di memoria e "single flight" (se
  due richieste vogliono la stessa chiave nello stesso momento, la lettura
  parte una volta sola e l'altra aspetta quel risultato);
- `Lanes`: le letture in coda, servite da poche sessioni aperte insieme;
- `IndiceTesti`: una copia compatta di (id, testo) di tutto il catalogo, per
  trovare in memoria quali prodotti contengono una parola invece di
  rileggere ogni volta l'intera tabella dal database.

Niente di tutto questo conosce SQL, FastAPI o i prezzi: chiavi e valori li
decide chi chiama (vedi api/v1/endpoints/lists.py).

Limiti dichiarati:
- la cache vive nel processo: si svuota a ogni riavvio e non e' condivisa tra
  piu' istanze del servizio (oggi ce n'e' una sola);
- si usa da un solo event loop alla volta, come tutto il codice asincrono del
  backend: non ci sono lock per i thread.
"""
from __future__ import annotations

import asyncio
import logging
import time
import weakref
from array import array
from bisect import bisect_right
from collections import OrderedDict, deque
from typing import Any, AsyncContextManager, Awaitable, Callable, Hashable, Optional

logger = logging.getLogger(__name__)

# Cosa tiene la cache per ogni chiave: (scadenza, valore, peso).
_Voce = tuple[float, Any, int]


def _consuma_eccezione(volo: "asyncio.Future[Any]") -> None:
    # Se tutti quelli che aspettavano se ne sono andati (richiesta annullata),
    # l'errore della lettura non lo legge nessuno e asyncio lo segnalerebbe
    # come "Task exception was never retrieved". Leggerlo qui lo evita.
    if not volo.cancelled():
        volo.exception()


class QuickCache:
    """Valori con scadenza, tetto di memoria e single flight.

    `ttl_s`     dopo quanti secondi un valore non e' piu' servito.
    `max_voci`  quante chiavi al massimo.
    `max_peso`  somma massima dei pesi (per le voci di optimize-quick il peso
                e' il numero di righe: e' quello che occupa memoria davvero,
                perche' una voce puo' avere 3 righe o 300).
    `peso`      funzione valore -> peso (minimo 1). Di default ogni valore
                pesa 1.
    `orologio`  sorgente del tempo, sostituibile nei test.

    Quando un tetto e' superato escono le voci piu' vecchie. Con una scadenza
    uguale per tutte, l'ordine di inserimento e' anche l'ordine di scadenza:
    in testa c'e' sempre la voce che scadrebbe per prima.
    """

    def __init__(
        self,
        ttl_s: float = 900.0,
        max_voci: int = 1500,
        max_peso: int = 20_000,
        peso: Optional[Callable[[Any], int]] = None,
        orologio: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_s <= 0 or max_voci < 1 or max_peso < 1:
            raise ValueError("ttl_s, max_voci e max_peso devono essere positivi")
        self.ttl_s = float(ttl_s)
        self.max_voci = int(max_voci)
        self.max_peso = int(max_peso)
        self._peso = peso or (lambda _valore: 1)
        self._orologio = orologio
        self._voci: "OrderedDict[Hashable, _Voce]" = OrderedDict()
        self._peso_totale = 0
        self._in_volo: dict[Hashable, "asyncio.Future[Any]"] = {}
        # Contatori dalla nascita del processo (solo diagnostica).
        self.hits = 0
        self.misses = 0
        self.caricamenti = 0
        self.espulse = 0

    # ── Lettura e scrittura dirette ─────────────────────────────────────────

    def get(self, chiave: Hashable) -> tuple[bool, Any]:
        """(trovata, valore). Una voce scaduta non c'e' piu'."""
        voce = self._voci.get(chiave)
        if voce is None:
            return False, None
        scadenza, valore, _peso = voce
        if self._orologio() >= scadenza:
            self._togli(chiave)
            return False, None
        return True, valore

    def put(self, chiave: Hashable, valore: Any) -> bool:
        """Salva il valore. False se da solo supera il tetto e non viene tenuto."""
        self._togli(chiave)
        peso = max(1, int(self._peso(valore)))
        if peso > self.max_peso:
            return False
        ora = self._orologio()
        self._voci[chiave] = (ora + self.ttl_s, valore, peso)
        self._peso_totale += peso
        self._sfoltisci(ora)
        return True

    def clear(self) -> None:
        """Svuota i valori. Le letture in corso finiscono e salvano il loro."""
        self._voci.clear()
        self._peso_totale = 0

    def __len__(self) -> int:
        return len(self._voci)

    def __contains__(self, chiave: Hashable) -> bool:
        return self.get(chiave)[0]

    @property
    def peso_totale(self) -> int:
        return self._peso_totale

    @property
    def in_volo(self) -> int:
        """Letture partite e non ancora finite."""
        return len(self._in_volo)

    def stats(self) -> dict[str, int]:
        return {
            "voci": len(self._voci),
            "peso": self._peso_totale,
            "in_volo": len(self._in_volo),
            "hits": self.hits,
            "misses": self.misses,
            "caricamenti": self.caricamenti,
            "espulse": self.espulse,
        }

    # ── Single flight ───────────────────────────────────────────────────────

    async def get_or_load(
        self, chiave: Hashable, carica: Callable[[], Awaitable[Any]]
    ) -> tuple[Any, bool]:
        """(valore, dalla_cache).

        Se il valore non c'e', `carica()` parte UNA volta sola anche se lo
        chiedono in tanti insieme: gli altri aspettano lo stesso risultato
        (per loro `dalla_cache` e' False: hanno comunque atteso il database).

        La lettura gira in un task suo e non viene annullata se chi l'ha
        fatta partire se ne va: il valore finisce in cache lo stesso, pronto
        per la richiesta dopo. Un errore di `carica()` arriva a tutti quelli
        che aspettano e non viene messo in cache.
        """
        trovata, valore = self.get(chiave)
        if trovata:
            self.hits += 1
            return valore, True
        self.misses += 1

        volo = self._in_volo.get(chiave)
        # Un volo nato in un altro event loop (succede solo nei test, che ne
        # aprono uno per prova) non si puo' attendere da qui: si riparte.
        if volo is None or volo.get_loop() is not asyncio.get_running_loop():
            volo = asyncio.ensure_future(self._carica(chiave, carica))
            volo.add_done_callback(_consuma_eccezione)
            self._in_volo[chiave] = volo
        return await asyncio.shield(volo), False

    async def _carica(self, chiave: Hashable, carica: Callable[[], Awaitable[Any]]) -> Any:
        try:
            valore = await carica()
            self.caricamenti += 1
            self.put(chiave, valore)
            return valore
        finally:
            # Solo se in volo c'e' ancora QUESTA lettura (vedi sopra: un'altra
            # puo' averne preso il posto).
            if self._in_volo.get(chiave) is asyncio.current_task():
                del self._in_volo[chiave]

    # ── Interni ─────────────────────────────────────────────────────────────

    def _togli(self, chiave: Hashable) -> None:
        voce = self._voci.pop(chiave, None)
        if voce is not None:
            self._peso_totale -= voce[2]

    def _sfoltisci(self, ora: float) -> None:
        """Toglie dalla testa le voci scadute e quelle oltre i tetti."""
        while self._voci:
            chiave, (scadenza, _valore, _peso) = next(iter(self._voci.items()))
            scaduta = ora >= scadenza
            troppe = len(self._voci) > self.max_voci or self._peso_totale > self.max_peso
            if not (scaduta or troppe):
                break
            self._togli(chiave)
            if not scaduta:
                self.espulse += 1


class _StatoCorsie:
    """Coda e corsie di UN event loop (vedi Lanes._stato)."""

    def __init__(self) -> None:
        self.coda: "deque[tuple[Callable[[Any], Awaitable[Any]], asyncio.Future[Any]]]" = deque()
        self.attive = 0
        self.task: set = set()


class Lanes:
    """Coda di lavori servita da al massimo `massimo` risorse aperte insieme.

    Pensata per le sessioni del database, per due motivi:
    - il pooler concede poche connessioni, da dividere con il resto del
      backend: piu' di `massimo` non se ne aprono, in tutto il processo;
    - aprire una sessione costa diversi viaggi di rete (il controllo della
      connessione ne fa tre da solo), e il database puo' essere lontano dal
      backend. Per questo una corsia non apre una sessione per lavoro: ne apre
      una, serve i lavori in coda uno dopo l'altro e la chiude solo quando la
      coda e' vuota. Su una sessione non girano mai due lavori insieme.

    `apri()` restituisce un context manager asincrono (per esempio una
    sessione SQLAlchemy); `run(lavoro)` aspetta il proprio turno ed esegue
    `await lavoro(risorsa)`. I lavori partono nell'ordine di arrivo.

    Se un lavoro fallisce, l'errore arriva a chi lo aspettava e la risorsa
    viene chiusa (puo' essere rimasta a meta'): i lavori dopo ne usano una
    nuova.
    """

    def __init__(self, massimo: int, apri: Callable[[], AsyncContextManager[Any]]) -> None:
        if massimo < 1:
            raise ValueError("massimo deve essere almeno 1")
        self.massimo = int(massimo)
        self._apri = apri
        # Uno stato per event loop: coda e future appartengono al loop in cui
        # nascono, e i test ne aprono uno per prova.
        self._stati: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _StatoCorsie]" = (
            weakref.WeakKeyDictionary()
        )

    def _stato(self) -> _StatoCorsie:
        loop = asyncio.get_running_loop()
        stato = self._stati.get(loop)
        if stato is None:
            stato = self._stati[loop] = _StatoCorsie()
        return stato

    async def run(self, lavoro: Callable[[Any], Awaitable[Any]]) -> Any:
        """Mette il lavoro in coda e ne restituisce l'esito (o ne solleva l'errore)."""
        stato = self._stato()
        esito: "asyncio.Future[Any]" = asyncio.get_running_loop().create_future()
        stato.coda.append((lavoro, esito))
        if stato.attive < self.massimo:
            stato.attive += 1
            task = asyncio.ensure_future(self._corsia(stato))
            # asyncio tiene dei task solo un riferimento debole.
            stato.task.add(task)
            task.add_done_callback(stato.task.discard)
        return await esito

    async def _corsia(self, stato: _StatoCorsie) -> None:
        try:
            while stato.coda:
                await self._servi(stato)
        except BaseException:
            # La corsia viene chiusa da fuori (spegnimento): chi e' in coda
            # non deve restare ad aspettare per sempre.
            while stato.coda:
                stato.coda.popleft()[1].cancel()
            raise
        finally:
            # Tra l'ultimo controllo della coda e questa riga non ci sono
            # attese: un lavoro che arriva dopo trova il conto gia' aggiornato
            # e fa partire una corsia nuova.
            stato.attive -= 1

    async def _servi(self, stato: _StatoCorsie) -> None:
        """Apre una risorsa e serve i lavori in coda finche' ce ne sono."""
        in_corso: "Optional[asyncio.Future[Any]]" = None
        aperta = False
        try:
            async with self._apri() as risorsa:
                aperta = True
                while stato.coda:
                    lavoro, in_corso = stato.coda.popleft()
                    if in_corso.done():  # chi lo aspettava se n'e' andato
                        in_corso = None
                        continue
                    valore = await lavoro(risorsa)
                    if not in_corso.done():
                        in_corso.set_result(valore)
                    in_corso = None
        except Exception as exc:
            if in_corso is None and not aperta and stato.coda:
                # Non si e' riusciti nemmeno ad aprire: l'errore va al lavoro
                # in testa. Uno solo, cosi' la coda si consuma comunque e non
                # si resta a riprovare all'infinito.
                in_corso = stato.coda.popleft()[1]
            if in_corso is not None and not in_corso.done():
                in_corso.set_exception(exc)
            elif in_corso is None:
                logger.debug("corsia: errore fuori da un lavoro (%s)", type(exc).__name__)
        except BaseException:
            if in_corso is not None:
                in_corso.cancel()
            raise


class IndiceTesti:
    """(id, testo) di un intero catalogo, in memoria, con ricerca per sottostringa.

    Serve a optimize-quick (vedi lists.py, _QUICK_ITEM_IDS_SQL): per ogni voce
    la query doveva leggere TUTTI i prodotti per tenere quelli che contengono
    la parola cercata. Il database ha poca memoria e quella tabella esce
    spesso dalla cache: ogni voce costava una lettura completa dal disco
    (misurato: ~3.400 blocchi, ~3 s per voce). Qui la stessa scrematura si fa
    in memoria, e al database si chiedono solo gli id rimasti, per chiave
    primaria.

    `ttl_s`        dopo quanto la copia va riletta (la rilettura parte in
                   background, intanto si usa quella vecchia).
    `max_eta_s`    oltre questa eta' la copia non si usa piu' (per esempio se
                   le riletture falliscono): `cerca()` risponde None e chi
                   chiama torna al metodo di prima.
    `pausa_errore_s` dopo una rilettura fallita, quanto aspettare prima di
                   riprovare.

    I testi sono tenuti come un'unica sequenza di byte UTF-8, uno per riga:
    per ~90 mila prodotti sono pochi MB. La ricerca accetta solo parole
    ASCII (lettere e cifre), per cui cercare nei byte UTF-8 equivale a
    cercare nei caratteri.

    Una copia non aggiornata puo' solo far MANCARE un prodotto nato o
    rinominato dopo la lettura (per al massimo `ttl_s` piu' il tempo della
    rilettura): chi chiama applica comunque al database le condizioni vere.
    """

    def __init__(
        self,
        ttl_s: float = 900.0,
        max_eta_s: float = 3600.0,
        pausa_errore_s: float = 60.0,
        orologio: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl_s = float(ttl_s)
        self.max_eta_s = float(max_eta_s)
        self.pausa_errore_s = float(pausa_errore_s)
        self._orologio = orologio
        self._testi = b""
        self._inizi = array("L")      # inizio di ogni testo in _testi
        self._ids: list[str] = []
        self._letto_alle: Optional[float] = None
        self._errore_alle: Optional[float] = None
        self._in_corso: "Optional[asyncio.Future[Any]]" = None
        self.letture = 0

    def __len__(self) -> int:
        return len(self._ids)

    @property
    def pronto(self) -> bool:
        """C'e' una copia abbastanza recente da usare."""
        return self._letto_alle is not None and self._orologio() - self._letto_alle < self.max_eta_s

    @property
    def in_corso(self) -> bool:
        """Una rilettura e' partita e non e' ancora finita."""
        return self._in_corso is not None and not self._in_corso.done()

    def da_rileggere(self) -> bool:
        """Nessuna copia, o copia scaduta, e nessuna rilettura in corso o in pausa."""
        if self.in_corso:
            return False
        ora = self._orologio()
        if self._errore_alle is not None and ora - self._errore_alle < self.pausa_errore_s:
            return False
        return self._letto_alle is None or ora - self._letto_alle >= self.ttl_s

    def imposta(self, righe) -> None:
        """Sostituisce la copia con le righe date: iterabile di (id, testo)."""
        parti: list[bytes] = []
        inizi = array("L")
        ids: list[str] = []
        pos = 0
        for id_, testo in righe:
            # L'a capo separa i testi. Toglierlo non cambia nessuna ricerca:
            # si cercano solo lettere e cifre.
            dato = (testo or "").replace("\n", " ").encode("utf-8")
            inizi.append(pos)
            parti.append(dato)
            ids.append(str(id_))
            pos += len(dato) + 1
        self._testi = b"\n".join(parti)
        self._inizi = inizi
        self._ids = ids
        self._letto_alle = self._orologio()
        self._errore_alle = None

    def cerca(self, ago: str, massimo: int) -> Optional[list[str]]:
        """Gli id dei testi che contengono `ago`, nell'ordine del catalogo.

        None quando la ricerca in memoria non si puo' usare e chi chiama deve
        fare come prima: copia assente o troppo vecchia, parola non ASCII o
        vuota, oppure piu' di `massimo` risultati (una lista di id cosi' lunga
        non farebbe risparmiare nulla al database).
        """
        if not self.pronto or not ago or not ago.isascii() or not ago.isalnum():
            return None
        cercato = ago.encode("ascii")
        trovati: list[str] = []
        testi, inizi, ids = self._testi, self._inizi, self._ids
        pos = testi.find(cercato)
        while pos != -1:
            riga = bisect_right(inizi, pos) - 1
            trovati.append(ids[riga])
            if len(trovati) > massimo:
                return None
            # Un testo conta una volta sola: si riparte dal testo dopo.
            if riga + 1 >= len(inizi):
                break
            pos = testi.find(cercato, inizi[riga + 1])
        return trovati

    def rileggi(self, carica: Callable[[], Awaitable[Any]]) -> "asyncio.Future[Any]":
        """Fa partire (una volta sola) la rilettura e ne restituisce il task.

        `carica()` restituisce le righe (id, testo). Un errore non solleva:
        viene registrato, la copia vecchia resta, e per `pausa_errore_s` non
        si riprova.
        """
        if self.in_corso:
            return self._in_corso
        self._in_corso = asyncio.ensure_future(self._rileggi(carica))
        return self._in_corso

    async def _rileggi(self, carica: Callable[[], Awaitable[Any]]) -> None:
        try:
            righe = await carica()
            self.imposta(righe)
            self.letture += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._errore_alle = self._orologio()
            logger.warning("indice dei testi: rilettura fallita (%s)", type(exc).__name__)
