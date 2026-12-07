"""
Copertura geografica delle catene con spesa online.

Alcune catene (Esselunga, Carrefour, Conad) sono nel database con UN SOLO
"negozio online" nazionale: nelle query venivano quindi inclusi sempre, a
qualunque distanza. Risultato: un utente in Sardegna vedeva prezzi Esselunga —
catena che in Sardegna non ha punti vendita né consegna — a 507 km di distanza.

Qui teniamo, come dato esplicito e correggibile, in quali regioni ciascuna
catena online è effettivamente disponibile. Le regioni sono riconosciute da
lat/lng con riquadri (bounding box): approssimati sui confini interni, ma più
che sufficienti per il caso che conta davvero — isole e macro-aree.

Se un domani avremo le aree di consegna reali (per CAP), questo modulo è il
punto unico da sostituire.
"""
from typing import Optional

# ── Regioni italiane ────────────────────────────────────────────────────────
# (nome, lat_min, lat_max, lng_min, lng_max, lat_centro, lng_centro)
# I riquadri sono generosi e si sovrappongono (es. Milano cade sia nel riquadro
# lombardo sia in quello piemontese): fra i candidati vince quindi la regione
# con il CENTRO più vicino, non la prima dell'elenco.
_REGIONI: list[tuple[str, float, float, float, float, float, float]] = [
    ("sardegna", 38.80, 41.35, 8.10, 9.85, 40.10, 9.00),
    ("sicilia", 36.60, 38.35, 12.35, 15.70, 37.60, 14.00),
    ("calabria", 37.90, 40.15, 15.60, 17.25, 39.00, 16.40),
    ("puglia", 39.75, 42.25, 14.90, 18.55, 41.00, 16.60),
    ("basilicata", 39.85, 41.15, 15.30, 16.90, 40.50, 16.10),
    ("campania", 39.95, 41.55, 13.75, 15.80, 40.80, 14.80),
    ("molise", 41.35, 42.10, 14.10, 15.20, 41.70, 14.60),
    ("abruzzo", 41.65, 42.90, 13.00, 14.80, 42.20, 13.80),
    ("marche", 42.65, 43.98, 12.20, 13.95, 43.40, 13.10),
    ("umbria", 42.35, 43.65, 11.85, 13.30, 42.90, 12.50),
    ("lazio", 40.75, 42.85, 11.40, 14.05, 41.90, 12.60),
    ("toscana", 42.20, 44.50, 9.65, 12.40, 43.40, 11.20),
    ("emilia-romagna", 43.70, 45.15, 9.15, 12.80, 44.50, 11.20),
    ("liguria", 43.75, 44.70, 7.45, 10.10, 44.30, 8.80),
    ("piemonte", 44.05, 46.50, 6.60, 9.25, 45.00, 7.90),
    ("valle-aosta", 45.45, 46.00, 6.75, 7.95, 45.72, 7.40),
    ("lombardia", 44.65, 46.65, 8.45, 11.45, 45.60, 9.90),
    ("trentino", 45.65, 47.10, 10.35, 12.50, 46.40, 11.30),
    ("veneto", 44.75, 46.70, 10.60, 13.15, 45.60, 11.90),
    ("friuli", 45.55, 46.65, 12.30, 13.95, 46.10, 13.10),
]


def region_for(lat: Optional[float], lng: Optional[float]) -> Optional[str]:
    """Regione italiana per una coordinata (None se fuori dai riquadri noti)."""
    if lat is None or lng is None:
        return None
    candidate = [
        (nome, lat_c, lng_c)
        for nome, la_min, la_max, ln_min, ln_max, lat_c, lng_c in _REGIONI
        if la_min <= lat <= la_max and ln_min <= lng <= ln_max
    ]
    if not candidate:
        return None
    # Distanza approssimata (equirettangolare): alle latitudini italiane un
    # grado di longitudine vale circa 0,7 gradi di latitudine.
    def _dist(c: tuple[str, float, float]) -> float:
        return (lat - c[1]) ** 2 + ((lng - c[2]) * 0.7) ** 2

    return min(candidate, key=_dist)[0]


# ── Dove ciascuna catena "solo online" è realmente disponibile ───────────────
# Fonte: presenza dei punti vendita/aree di consegna dichiarate dalle insegne.
# Vale SOLO per le catene il cui store nel database è VIRTUALE, cioè ha
# `external_id LIKE '%-online'` (misurati: esselunga-online, carrefour-online,
# conad-online). Le altre (Famila, Eurospin, Iper, Il Gigante, Italmark…) sono
# già filtrate per distanza; per Coop e Pam, che consegnano ma hanno uno store
# fisico, vedi CONSEGNA_SU_NEGOZIO_FISICO qui sotto.
ONLINE_COVERAGE: dict[str, set[str]] = {
    # Esselunga non ha punti vendita al Sud, nelle isole né nel Nord-Est estremo.
    "esselunga": {
        "lombardia", "piemonte", "liguria", "veneto", "emilia-romagna",
        "toscana", "lazio", "marche",
    },
    # Carrefour: consegna a domicilio concentrata su Nord e Centro.
    "carrefour": {
        "lombardia", "piemonte", "liguria", "veneto", "emilia-romagna",
        "toscana", "lazio", "friuli", "trentino", "valle-aosta", "umbria",
        "marche", "abruzzo",
    },
    # Conad è presente in tutta Italia, isole comprese.
    "conad": {r[0] for r in _REGIONI},
}

# ── Consegna a domicilio appoggiata a un negozio FISICO ─────────────────────
# Coop e Pam stavano in ONLINE_COVERAGE ed erano configurazione MORTA: il
# filtro che usa quelle regioni (online_store_sql) si applica solo agli store
# con `external_id LIKE '%-online'`, e i loro due store non hanno quella
# forma. Misurati oggi: coop = "easycoop-c_901" (EasyCoop Emilia, Bologna),
# pam = "pam-a-casa" (Pam a Casa, Spinea VE). Sono quindi trattati come negozi
# fisici e filtrati per DISTANZA, non per regione: le regioni elencate non
# venivano lette da nessuno, e leggere ONLINE_COVERAGE come se fossero
# applicate era il modo di credere filtrata una copertura che non lo è.
#
# Tenerle qui fuori rende vero un invariante: ogni chiave di ONLINE_COVERAGE
# corrisponde a uno store virtuale `-online`. Il dato resta scritto perché è
# vero (sono le aree di consegna dichiarate dalle insegne) e serve il giorno in
# cui quei due store prendessero un external_id `-online`: allora la voce torna
# in ONLINE_COVERAGE e il filtro comincia a funzionare da sé.
# La rimozione non cambia nessuna riga servita: lo slug finisce nel bind param
# `no_online`, che è usato SOLO dentro il ramo `external_id LIKE '%-online'`.
CONSEGNA_SU_NEGOZIO_FISICO: dict[str, set[str]] = {
    # Coop/EasyCoop: consegna nelle regioni storiche di presenza.
    "coop": {
        "toscana", "emilia-romagna", "lombardia", "piemonte", "liguria",
        "veneto", "lazio", "umbria", "marche",
    },
    # Pam a Casa: aree urbane del Centro-Nord.
    "pam": {
        "lombardia", "veneto", "emilia-romagna", "toscana", "lazio", "piemonte",
        "friuli", "liguria",
    },
}


def online_store_sql(chain_alias: str = "c") -> str:
    """
    Frammento SQL da usare al posto del nudo `s.external_id LIKE '%-online'`.

    Un negozio online entra nei risultati solo se la sua catena serve davvero la
    zona dell'utente. Richiede il bind param `no_online`, che è una STRINGA di
    slug separati da virgola (vedi `unavailable_online_chains`): passare una
    lista Python a un cast `text[]` non funziona con questo driver.
    """
    return (
        f"(s.external_id LIKE '%-online' "
        f"AND NOT ({chain_alias}.slug = ANY(string_to_array(:no_online, ','))))"
    )


def unavailable_online_chains(lat: Optional[float], lng: Optional[float]) -> str:
    """
    Catene con spesa online da NON mostrare per quella posizione, come stringa
    "slug1,slug2" pronta per il bind param `no_online` (vedi online_store_sql).

    Se la regione non è riconosciuta (coordinate fuori Italia o in mare) non
    filtriamo nulla: meglio mostrare qualcosa in più che nascondere per errore.
    """
    regione = region_for(lat, lng)
    if regione is None:
        return ""
    return ",".join(
        slug for slug, regioni in ONLINE_COVERAGE.items() if regione not in regioni
    )


# ── Catene "da volantino": offerte valide nei punti vendita ──────────────────
# MD, Lidl, Penny e Aldi non fanno spesa online: le loro offerte sono quelle del
# volantino, valide nei negozi. Nel database stanno su un unico punto "offerte"
# con coordinate al Nord, quindi sparivano per chiunque non fosse lì — un utente
# in Sardegna non vedeva il Lidl che ha a 10 km. Vanno mostrate quando la catena
# ha davvero punti vendita nella zona.
FLYER_CHAINS = {"md", "lidl", "penny", "aldi"}

CHAINS_NEARBY_SQL = """
    SELECT DISTINCT c.slug
    FROM stores s
    JOIN chains c ON s.chain_id = c.id
    WHERE s.is_active
      AND s.external_id NOT LIKE '%-online'
      AND s.external_id NOT LIKE '%-offerte'
      AND ST_DWithin(
            s.coordinates::geography,
            ST_SetSRID(ST_Point(:lng, :lat), 4326)::geography,
            :radius_m
          )
"""


def offer_chains_param(chains_nearby: list[str]) -> str:
    """
    Catene da volantino da mostrare per questa posizione, come stringa
    "slug1,slug2" per il bind param `offer_chains`.
    """
    return ",".join(sorted(FLYER_CHAINS.intersection(chains_nearby)))


# ── Piani della spesa (lists.optimize-quick): il negozio "offerte" nazionale ──
# Nei piani non basta sapere che la catena e' in zona: ogni riga va attribuita a
# un negozio in cui si puo' andare. Qui stanno gli external_id dei negozi che
# raccolgono le offerte NAZIONALI di una catena: i loro prezzi entrano nel
# piano di chi ha un punto vendita di quella catena nel raggio, attribuiti al
# piu' vicino (vedi lists._zona_sql e lists._NEGOZIO_MOSTRATO_SQL).
# MD non c'e' apposta: le sue offerte stanno su "md-pv-1", che e' un negozio
# vero (MD Budrio); usarlo per tutta Italia e' una decisione di prodotto non
# ancora presa. Il giorno che lo fosse, basta aggiungere "md-pv-1" qui sotto.
# ("md-offerte" esiste ma e' disattivato: non servirebbe a nulla.)
NEGOZI_OFFERTE_NAZIONALI: tuple[str, ...] = (
    "aldi-offerte",
    "lidl-offerte",
    "penny-offerte",
)


def negozi_offerte_param() -> str:
    """
    I negozi qui sopra come stringa "id1,id2" per il bind param
    `negozi_offerte` (stessa forma di `no_online`: una lista Python passata a
    un cast `text[]` non funziona con questo driver).
    """
    return ",".join(NEGOZI_OFFERTE_NAZIONALI)
