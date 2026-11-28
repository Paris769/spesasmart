"""Piano "1+1" con costi veri.

Il vecchio split multi-negozio prende ogni voce dove costa meno: ignora minimi
d'ordine, costi di consegna e la tappa in piu'. Qui si confrontano le
combinazioni da 1 a `max_negozi` negozi sullo STESSO paniere, si scartano
quelle non ordinabili (sotto il minimo) e si propone un negozio in piu' solo
se il risparmio netto supera una soglia o se trova prodotti che mancavano.

Solo calcolo in memoria sui prezzi gia' letti da optimize-quick: nessuna query
in piu' sul database, nessun modello linguistico.

Limiti noti, dichiarati:
- le fasce di costo della consegna (es. Carrefour gratis da 130 EUR) si
  applicano al subtotale che risulta, ma le voci non vengono spostate apposta
  per raggiungerle;
- i negozi online senza condizioni note restano nel confronto con costo
  ignoto: a parita' di copertura vince un piano con costi noti.
"""
from __future__ import annotations

from itertools import combinations
from typing import Iterable, Optional

from app.core.servizi_catene import condizioni

MODALITA_ONLINE = ("ritiro", "consegna")
# Negozi usati nelle combinazioni: i migliori per copertura (al massimo due
# per catena e canale) piu', per ogni voce, il negozio che la vende al prezzo
# piu' basso. Con 24 negozi e 3 tappe sono ~2.300 combinazioni da 40 voci.
MAX_PER_COPERTURA = 12
MAX_PER_GRUPPO = 2
MAX_CANDIDATI = 24


def _modalita(store: dict, modalita_online: str) -> str:
    if store.get("solo_consegna"):
        return "consegna"  # e-commerce senza ritiro (Pam a Casa, EasyCoop)
    return modalita_online if store.get("is_online") else "negozio"


def _servizio(store: dict, modalita: str):
    """(minimo, costo, costi_noti, condizioni) per un negozio nella modalita' data."""
    if modalita == "negozio":
        return None, (lambda _prodotti: 0.0), True, None
    cond = condizioni(store.get("chain_slug"))
    servizio = getattr(cond, modalita, None) if cond else None
    if servizio is None:
        return None, None, False, cond
    return servizio.minimo, servizio.costo, True, cond


def _gruppo(s: dict):
    # Online e punti vendita della stessa catena non si contendono i posti.
    return (s.get("chain_slug") or s["store_id"], bool(s.get("is_online") or s.get("solo_consegna")))


def _candidati(stores: list[dict], n_voci: int) -> list[dict]:
    """Negozi da combinare.

    I punti vendita di una stessa catena hanno quasi sempre gli stessi prezzi:
    tenerli tutti moltiplicherebbe le combinazioni senza dare alternative vere.
    Il negozio piu' economico per ogni voce entra sempre, cosi' un discount
    che ha poche voci (o l'unico che ne ha una) non viene tagliato.
    """
    ordinati = sorted(stores, key=lambda s: (-len(s["prezzi"]), sum(s["prezzi"].values())))
    per_gruppo: dict = {}
    scelti: dict[str, dict] = {}
    for s in ordinati:
        g = _gruppo(s)
        if per_gruppo.get(g, 0) >= MAX_PER_GRUPPO:
            continue
        per_gruppo[g] = per_gruppo.get(g, 0) + 1
        scelti[s["store_id"]] = s
        if len(scelti) >= MAX_PER_COPERTURA:
            break
    for i in range(n_voci):
        con_voce = [s for s in stores if i in s["prezzi"]]
        if con_voce and len(scelti) < MAX_CANDIDATI:
            migliore = min(con_voce, key=lambda s: s["prezzi"][i])
            scelti.setdefault(migliore["store_id"], migliore)
    return list(scelti.values())


def _assegna(combo: tuple[dict, ...], n_voci: int, modalita_online: str) -> dict[int, int]:
    """Voce -> posizione del negozio nella combinazione.

    Prima ogni voce va dove costa meno; poi, se un negozio online resta sotto
    il minimo d'ordine, gli si spostano le voci che costano meno spostare
    (differenza di prezzo piu' bassa) finche' il minimo non e' raggiunto.
    """
    assegnate: dict[int, int] = {}
    for i in range(n_voci):
        migliore = None
        for pos, s in enumerate(combo):
            prezzo = s["prezzi"].get(i)
            if prezzo is not None and (migliore is None or prezzo < combo[migliore]["prezzi"][i]):
                migliore = pos
        if migliore is not None:
            assegnate[i] = migliore

    for pos, s in enumerate(combo):
        minimo = _servizio(s, _modalita(s, modalita_online))[0]
        if minimo is None:
            continue
        subtotale = sum(s["prezzi"][i] for i, p in assegnate.items() if p == pos)
        if subtotale >= minimo:
            continue
        spostabili = sorted(
            (s["prezzi"][i] - combo[p]["prezzi"][i], i)
            for i, p in assegnate.items()
            if p != pos and i in s["prezzi"]
        )
        for _delta, i in spostabili:
            if subtotale >= minimo:
                break
            assegnate[i] = pos
            subtotale += s["prezzi"][i]
    return assegnate


def _valuta(combo: tuple[dict, ...], n_voci: int, modalita_online: str) -> Optional[dict]:
    assegnate = _assegna(combo, n_voci, modalita_online)
    negozi = []
    for pos, s in enumerate(combo):
        voci = sorted(i for i, p in assegnate.items() if p == pos)
        if not voci:
            return None  # un negozio senza voci non e' una vera tappa
        prodotti = round(sum(s["prezzi"][i] for i in voci), 2)
        modalita = _modalita(s, modalita_online)
        minimo, costo, noti, cond = _servizio(s, modalita)
        costo_servizio = costo(prodotti) if costo is not None else None
        if costo_servizio is None:
            noti = False
        manca = round(minimo - prodotti, 2) if minimo is not None and prodotti < minimo else 0.0
        negozi.append({
            "store_id": s["store_id"],
            "store_name": s.get("store_name"),
            "chain_name": s.get("chain_name"),
            "chain_slug": s.get("chain_slug"),
            "is_online": bool(s.get("is_online") or s.get("solo_consegna")),
            "distance_km": None if s.get("solo_consegna") else s.get("distance_km"),
            "modalita": modalita,
            "voci": voci,
            "prodotti": prodotti,
            "minimo": minimo,
            "sotto_minimo": manca > 0,
            "mancano_al_minimo": manca if manca > 0 else None,
            "costo_servizio": round(costo_servizio, 2) if costo_servizio is not None else None,
            "costi_noti": noti,
            "fonte_costi": cond.fonte if cond else None,
            "costi_verificati": cond.verificato if cond else None,
        })

    prodotti = round(sum(n["prodotti"] for n in negozi), 2)
    servizio = round(sum(n["costo_servizio"] or 0.0 for n in negozi), 2)
    return {
        "negozi": negozi,
        "coperte": len(assegnate),
        "prodotti": prodotti,
        "costi_servizio": servizio,
        "totale": round(prodotti + servizio, 2),
        "costi_noti": all(n["costi_noti"] for n in negozi),
        "ordinabile": not any(n["sotto_minimo"] for n in negozi),
    }


def _migliore(piani: list[dict]) -> Optional[dict]:
    if not piani:
        return None
    # Ordinabili, poi piu' voci coperte, poi costi noti (un costo ignoto non
    # deve vincere solo perche' conta zero), poi il totale piu' basso.
    return min(piani, key=lambda p: (not p["ordinabile"], -p["coperte"], not p["costi_noti"], p["totale"]))


def _conviene_aggiungere(base: dict, altro: dict, soglia_eur: float, soglia_pct: float) -> tuple[bool, float]:
    """Un negozio in piu' si giustifica se trova voci in piu' o fa risparmiare almeno la soglia."""
    soglia = round(max(soglia_eur, base["totale"] * soglia_pct / 100), 2)
    if altro["coperte"] > base["coperte"]:
        return True, soglia
    if altro["coperte"] < base["coperte"]:
        return False, soglia
    return round(base["totale"] - altro["totale"], 2) >= soglia, soglia


def calcola_piano(
    stores: Iterable[dict],
    voci: list[str],
    modalita_online: str = "ritiro",
    max_negozi: int = 2,
    soglia_eur: float = 5.0,
    soglia_pct: float = 5.0,
) -> dict:
    """Confronta il miglior negozio singolo con la miglior divisione su piu' negozi.

    `stores`: [{store_id, chain_slug, chain_name, store_name, is_online,
    solo_consegna, distance_km, prezzi: {indice_voce: subtotale}}].
    `voci`: testo delle voci, nell'ordine degli indici.
    """
    if modalita_online not in MODALITA_ONLINE:
        modalita_online = "ritiro"
    max_negozi = max(1, min(3, int(max_negozi)))
    n_voci = len(voci)
    tutti = [s for s in stores if s["prezzi"]]
    trovabili = {i for s in tutti for i in s["prezzi"]}

    # Singolo: tutti i negozi (costa poco); divisioni: solo i candidati.
    singoli = [p for s in tutti if (p := _valuta((s,), n_voci, modalita_online))]
    singolo = _migliore([p for p in singoli if p["ordinabile"]]) or _migliore(singoli)

    candidati = _candidati(tutti, n_voci)
    per_k: dict[int, Optional[dict]] = {}
    non_ordinabili = []
    for k in range(2, min(max_negozi, len(candidati)) + 1):
        ordinabili = []
        for combo in combinations(candidati, k):
            piano = _valuta(combo, n_voci, modalita_online)
            if piano is None:
                continue
            (ordinabili if piano["ordinabile"] else non_ordinabili).append(piano)
        per_k[k] = _migliore(ordinabili)

    # Da 2 a 3 negozi solo se il terzo si giustifica da solo, con la stessa
    # regola usata per passare da 1 a 2.
    diviso = per_k.get(2)
    for k in range(3, max_negozi + 1):
        altro = per_k.get(k)
        if altro and (diviso is None or _conviene_aggiungere(diviso, altro, soglia_eur, soglia_pct)[0]):
            diviso = altro

    consigliato = None
    soglia = None
    risparmio = None
    if singolo and diviso:
        ok, soglia = _conviene_aggiungere(singolo, diviso, soglia_eur, soglia_pct)
        if diviso["coperte"] == singolo["coperte"]:
            risparmio = round(singolo["totale"] - diviso["totale"], 2)
        consigliato = "diviso" if ok or not singolo["ordinabile"] else "singolo"
    elif singolo:
        consigliato = "singolo"
    elif diviso:
        consigliato = "diviso"

    for piano in (singolo, diviso):
        if piano:
            coperte = {i for n in piano["negozi"] for i in n["voci"]}
            # Le voci che nessun negozio ha sono gia' in `not_found`.
            piano["mancanti"] = [voci[i] for i in sorted(trovabili - coperte)]

    proposto = diviso if consigliato == "diviso" else singolo
    # Spiegazioni per cio' che si e' scartato per il minimo d'ordine, solo se
    # avrebbe trovato piu' prodotti del piano proposto.
    copertura = proposto["coperte"] if proposto else 0
    completo = _migliore([p for p in singoli if not p["ordinabile"] and p["coperte"] > copertura])
    scartato = _migliore([p for p in non_ordinabili if p["coperte"] > copertura])

    solo_prodotti = any(p and not p["costi_noti"] for p in (singolo, diviso))
    return {
        "modalita_online": modalita_online,
        "max_negozi": max_negozi,
        "soglia_eur": soglia_eur,
        "soglia_pct": soglia_pct,
        "soglia_applicata": soglia,
        "consigliato": consigliato,
        "singolo": singolo,
        "diviso": diviso,
        "risparmio_netto": risparmio,
        "risparmio_solo_prodotti": solo_prodotti,
        "messaggio": _messaggio(singolo, diviso, consigliato, risparmio, soglia, solo_prodotti, completo, scartato),
    }


def _eur(v: float) -> str:
    return f"{v:.2f}".replace(".", ",") + " EUR"


def _nome(n: dict) -> str:
    return n["chain_name"] or n["store_name"] or "negozio"


def _nomi(piano: dict) -> str:
    return " + ".join(_nome(n) for n in piano["negozi"])


def _servizio_testo(n: dict) -> str:
    return "il ritiro" if n["modalita"] == "ritiro" else "la consegna"


def _prodotti(k: int) -> str:
    return f"{k} prodott{'o' if k == 1 else 'i'}"


def _nota_minimo(proposto: Optional[dict], completo: Optional[dict], scartato: Optional[dict]) -> str:
    """Perche' non si propone il piano che troverebbe piu' prodotti."""
    if completo:
        n = completo["negozi"][0]
        return (
            f" {_nome(n)} ne ha {completo['coperte']}, ma mancano {_eur(n['mancano_al_minimo'])} "
            f"al minimo d'ordine di {_eur(n['minimo'])} per {_servizio_testo(n)}."
        )
    if scartato:
        gia = {i for n in proposto["negozi"] for i in n["voci"]} if proposto else set()
        sotto = [n for n in scartato["negozi"] if n["sotto_minimo"]]
        # Il negozio da citare e' quello che porta le voci che mancano.
        n = next((n for n in sotto if set(n["voci"]) - gia), sotto[0])
        return (
            f" {_nome(n)} avrebbe altri prodotti, ma solo per {_eur(n['prodotti'])}: "
            f"sotto il minimo d'ordine di {_eur(n['minimo'])} per {_servizio_testo(n)}."
        )
    return ""


def _messaggio(singolo, diviso, consigliato, risparmio, soglia, solo_prodotti, completo=None, scartato=None) -> str:
    if not singolo and not diviso:
        return "Nessun negozio in zona ha i prodotti della lista."
    proposto = diviso if consigliato == "diviso" else singolo
    return _testo(singolo, diviso, consigliato, risparmio, soglia, solo_prodotti) + _nota_minimo(proposto, completo, scartato)


def _testo(singolo, diviso, consigliato, risparmio, soglia, solo_prodotti) -> str:
    nota = " (sui soli prodotti: alcuni costi di ritiro o consegna non sono noti)" if solo_prodotti else ""
    if consigliato == "diviso":
        if singolo and diviso["coperte"] > singolo["coperte"]:
            extra = diviso["coperte"] - singolo["coperte"]
            return f"Con {_nomi(diviso)} trovi {_prodotti(extra)} in piu' che in un solo negozio."
        if singolo and not singolo["ordinabile"]:
            return f"Da solo {_nomi(singolo)} non arriva al minimo d'ordine: conviene {_nomi(diviso)}."
        if risparmio is not None:
            return f"Dividendo tra {_nomi(diviso)} risparmi {_eur(risparmio)} netti{nota}."
        return f"Conviene {_nomi(diviso)}."
    if not singolo["ordinabile"]:
        n = next(n for n in singolo["negozi"] if n["sotto_minimo"])
        return (
            f"{_nomi(singolo)} ha {_prodotti(singolo['coperte'])} della lista, ma mancano "
            f"{_eur(n['mancano_al_minimo'])} al minimo d'ordine di {_eur(n['minimo'])} per {_servizio_testo(n)}."
        )
    if singolo["mancanti"]:
        tot = singolo["coperte"] + len(singolo["mancanti"])
        return f"Il negozio piu' completo e' {_nomi(singolo)}: {_prodotti(singolo['coperte'])} su {tot}."
    base = f"Conviene fare tutto da {_nomi(singolo)}"
    if diviso and risparmio is not None and risparmio > 0:
        return (
            f"{base}: dividendo risparmieresti solo {_eur(risparmio)}{nota}, "
            f"meno della soglia di {_eur(soglia)} che giustifica un negozio in piu'."
        )
    return base + "."
