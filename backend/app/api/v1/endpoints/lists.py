import asyncio
import json
import logging
import re
import time
import unicodedata
from typing import Annotated, Optional
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from app.core.freshness import fresh_price_sql
from app.db.session import engine, get_db
from app.core.feature_gates import block_personal_features
from app.core.geo_coverage import negozi_offerte_param, unavailable_online_chains
from app.core.price_origin import (
    _oggi_italia as oggi_italia,
    avviso as avviso_origini,
    descrizione_di,
    origine_di,
)
from app.core.servizi_catene import SOLO_CONSEGNA
from app.services.piano_netto import MODALITA_ONLINE, calcola_piano
from app.services.quick_cache import IndiceTesti, Lanes, QuickCache

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/lists", tags=["lists"])

MIN_VALID_PRICE = 0.10


def _origine_riga(r) -> tuple[str, str]:
    """
    Origine e etichetta di una singola riga prezzo.

    Sta qui perche' la decisione si prende per RIGA e non per sola sorgente:
    original_price e promo_expires sono la prova che una riga di catena
    discount e' davvero un'offerta. origine_di/descrizione_di leggono la riga
    con .get(), quindi la funzione sopravvive a una query che non selezioni
    uno dei campi invece di esplodere con KeyError.
    """
    return origine_di(r), descrizione_di(r)


def _strip_accents(value: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", value) if not unicodedata.combining(ch)
    )

def _search_tokens(q: str) -> list[str]:
    normalized = _strip_accents(q.lower())
    # "extra vergine" e "extravergine" sono la stessa parola: le catene la
    # scrivono in tutti e due i modi (Esselunga staccata, Famila attaccata).
    # Lo stesso si fa sul nome del prodotto (vedi _norm_sql).
    normalized = re.sub(r"extra[ -]vergine", "extravergine", normalized)
    return [tok for tok in re.findall(r"[a-z0-9]+", normalized) if len(tok) >= 2]


# Parole che non dicono quale prodotto e': articoli e preposizioni. Non sono
# richieste nel nome ("tonno all'olio d'oliva" trova anche "Tonno in Olio di
# Oliva") e non sono mai la "testa" della voce.
_PAROLE_VUOTE = frozenset(
    "di da del dello della dei degli delle il lo la le gli un uno una ed in "
    "al allo alla all ai agli alle col con per".split()
)

# Marcatori di ingrediente / scopo / assenza. Nel NOME di un prodotto, cio'
# che viene dopo uno di questi non e' il prodotto ma un suo ingrediente o il
# suo uso: "Tigelle CON olio extravergine", "Biscotti AL latte", "Sugo PER
# pasta", "Pepsi ZERO zucchero", "Maionese SENZA uova". Le ultime sono inizi
# di parola (ripieno, ripiena, farciti...).
_MARCATORI = (
    "con", "col", "al", "allo", "alla", "all", "ai", "agli", "alle", "per",
    "senza", "zero", "gusto", "aroma", "sapore",
)
_MARCATORI_INIZI = ("ripien", "farcit", "aromatizzat", "ricopert")

# Parole che nel nome segnalano una VARIANTE del prodotto e non il prodotto
# "liscio": chi scrive "coca cola" non vuole la Zero, chi scrive "caffe
# lavazza" non vuole il decaffeinato, chi scrive "tonno rio mare" non vuole il
# "tonno per pasta". Non escludono nulla: a parita' di negozio il prodotto
# senza queste parole passa davanti (vedi `classe` in _quick_item_sql). Una
# variante che l'utente ha scritto lui non conta ("coca cola zero").
_VARIANTI = ("con", "per", "senza", "zero", "light", "gusto", "aroma", "sapore")
_VARIANTI_INIZI = (
    "decaf", "integral", "vegan", "vegetal", "ripien", "farcit", "aromatizzat",
    "ricopert", "essiccat",
)

# Quantita' e unita' di misura: in un nome non aggiungono nulla al "che cos'e'".
_QUANTITA_RE = r"[0-9]+(g|gr|kg|ml|cl|l|lt)?|x|g|gr|kg|ml|cl|l|lt|pz|pezzi"


def _parole_chiave(q: str) -> list[str]:
    """Le parole che il prodotto DEVE avere (nel nome o nella marca).

    Sono le parole della voce meno articoli e preposizioni. Se la voce e'
    fatta solo di quelle, restano tutte: meglio una ricerca rigida che vuota.
    """
    tokens = _search_tokens(q)
    return [tok for tok in tokens if tok not in _PAROLE_VUOTE] or tokens


def _testa(q: str) -> Optional[str]:
    """La "testa" della voce: la prima parola che dice che cosa si vuole.

    "uova le naturelle" -> uova; "tonno all'olio d'oliva rio mare" -> tonno
    (olio e oliva vengono dopo "all'": li ha messi li' l'utente). None se
    prima c'e' un marcatore ("senza glutine pasta"): in quel caso non si puo'
    dire quale parola sia il prodotto, e la regola della testa non si applica.
    """
    for tok in _search_tokens(q):
        if tok in _MARCATORI or tok.startswith(_MARCATORI_INIZI):
            return None
        if tok in _PAROLE_VUOTE or not tok.isalpha():
            continue
        return tok
    return None


def _parola_regex(tok: str) -> str:
    # "caffe" resta "caff.": copre anche caffe' e caffè su testi non ripuliti.
    return r"caff." if tok == "caffe" else re.escape(tok)


def _frase_regex(q: str) -> str:
    """Le parole della voce, in fila, separate da spazi o punteggiatura."""
    return r"[[:space:][:punct:]]+".join(_parola_regex(tok) for tok in _search_tokens(q))


def _word_regex(q: str) -> str:
    if not _search_tokens(q):
        return r"$^"
    return r"(^|[^[:alnum:]_])" + _frase_regex(q) + r"([^[:alnum:]_]|$)"


def _start_regex(q: str) -> str:
    """Il nome COMINCIA con la voce ("latte" -> "Latte Milano ...")."""
    if not _search_tokens(q):
        return r"$^"
    return r"^[^[:alnum:]_]*" + _frase_regex(q) + r"([^[:alnum:]_]|$)"


def _pure_regex(q: str) -> str:
    """Il nome e' SOLO la voce piu' quantita': "Nutella 750 g", "Banane".

    E' il segnale piu' forte che il prodotto e' proprio quello chiesto e non
    un derivato ("Nutella Biscuits", "Banane a fette essiccate").
    """
    tokens = _search_tokens(q)
    if not tokens:
        return r"$^"
    parole = "|".join(dict.fromkeys(_parola_regex(tok) for tok in tokens))
    return r"^(\W*\y(" + parole + "|" + _QUANTITA_RE + r")\y)+\W*$"


def _marker_regex(q: str) -> str:
    """Cio' che, PRIMA della testa della voce, fa del prodotto un derivato.

    Un marcatore di ingrediente/scopo (_MARCATORI), oppure la testa come voce
    non prima di un elenco: subito dopo "e", una virgola, "+" o "&" ("Crepes
    mozzarella E prosciutto cotto", "Pollo con riso, uova, mela"). Si applica
    al pezzo di nome catturato da _head_prefix_regex.

    Un marcatore che l'utente ha scritto lui non conta: per "mozzarella senza
    lattosio", "Santa Lucia Senza Lattosio Mozzarella" e' il prodotto chiesto.
    """
    tokens = _search_tokens(q)
    parole = [p for p in _MARCATORI if p not in tokens]
    inizi = [p for p in _MARCATORI_INIZI if not any(tok.startswith(p) for tok in tokens)]
    parts = [r"(\ye|[,+&])\W*$"]
    if parole or inizi:
        interi = [r"(" + "|".join(parole) + r")\y"] if parole else []
        monchi = [r"(" + "|".join(inizi) + r")"] if inizi else []
        parts.insert(0, r"\y(" + "|".join(interi + monchi) + r")")
    return "|".join(parts)


def _head_prefix_regex(q: str) -> str:
    """Cattura cio' che nel nome sta PRIMA della testa della voce.

    Se in quel pezzo c'e' un marcatore (_marker_regex) il prodotto e' un
    DERIVATO: per "olio extravergine", in "Tigelle con olio extravergine" la
    testa "olio" arriva dopo "con". Vale la prima volta che la testa compare
    ("Latte con cacao e latte" non e' un derivato del latte). Se la testa non
    e' nel nome (sta solo nella marca) l'espressione non cattura nulla e il
    prodotto non e' un derivato.
    """
    testa = _testa(q)
    if not testa:
        return r"$^"
    return r"^(.*?)\y" + re.escape(testa) + r"\y"


def _has_head(q: str) -> bool:
    return _testa(q) is not None


def _variant_regex(q: str) -> str:
    """Una parola di variante (_VARIANTI) che l'utente NON ha chiesto.

    Non conta se l'ha scritta lui ("coca cola zero", "pasta integrale") ne' se
    introduce una parola della voce: per "detersivo piatti", in "Detersivo per
    piatti" quel "per" lega le due parole chieste, non aggiunge una variante.
    """
    tokens = _search_tokens(q)
    parole = [p for p in _VARIANTI if p not in tokens]
    inizi = [
        p for p in _VARIANTI_INIZI
        if not any(tok.startswith(p) or p.startswith(tok) for tok in tokens)
    ]
    parts: list[str] = []
    if parole:
        chieste = "|".join(re.escape(tok) for tok in _parole_chiave(q))
        dopo = r"(?!\W+(" + chieste + r")\y)" if chieste else ""
        parts.append(r"(" + "|".join(parole) + r")\y" + dopo)
    if inizi:
        parts.append(r"(" + "|".join(inizi) + r")")
    if not parts:
        return r"$^"
    return r"\y(" + "|".join(parts) + r")"


def _has_variant(q: str) -> bool:
    return _variant_regex(q) != r"$^"


# Il caffe' in capsule o cialde serve solo a chi ha QUELLA macchina: chi lo
# vuole lo scrive ("capsule lavazza a modo mio"). Senza, si intende il caffe'
# macinato o in grani. "compatibil*" toglie anche le capsule di ALTRE marche
# "compatibili Lavazza", che contengono la parola cercata e costano meno.
_FORMATI_CAFFE = [
    r"capsul[[:alnum:]_]*", r"caps", r"ciald[[:alnum:]_]*", r"compatibil[[:alnum:]_]*",
    r"nespresso", r"a modo mio", r"dolce gusto", r"macchina",
]
_LAVASTOVIGLIE = [r"lavastoviglie", r"pastiglie", r"tabs", r"caps", r"capsule"]
_DERIVATI_UOVA = [
    r"sode", r"sodo", r"sgusciat[[:alnum:]_]*", r"sorpresa", r"kinder", r"pasqua", r"cioccolat[[:alnum:]_]*",
    r"lompo", r"salmone", r"storione", r"quagli[ae]", r"maionese", r"insalat[[:alnum:]_]*",
    r"tramezzin[[:alnum:]_]*", r"biscott[[:alnum:]_]*", r"fettuccine", r"tagliatelle", r"tagliolini",
    r"pasta", r"lasagn[[:alnum:]_]*", r"gatto", r"gatti", r"cane", r"cani",
]


def _irrelevant_regex(q: str) -> str:
    tokens = _search_tokens(q)
    if not tokens:
        return r"$^"
    exclusions = {
        "caffe": [
            r"caffeina", r"yogurt", r"kefir", r"gelat[[:alnum:]_]*", r"cono", r"coppa", r"coppe", r"coppette",
            r"crema fredda", r"macchina", r"macchine", r"decalcificante", r"disincrostante",
            r"tazzin[[:alnum:]_]*", r"bicchier[[:alnum:]_]*", r"latte", r"ginseng", r"variegato", r"dessert", r"budino",
            r"affogato", r"fruyo", r"grisb.*", r"zero grassi", r"vasetto", r"mousse", r"cookies",
            r"cioccolato", r"cremosi", r"nocciola", r"vaniglia", r"stracciatella",
            r"yomo", r"muller", r"mÃƒÆ’Ã†â€™Ãƒâ€šÃ‚Â¼ller", r"fage", r"sorbissimo", r"panna", r"gelateria",
            r"senza peccato", r"crema di", r"zuppalatte", r"colussi", r"cereali", r"orzo",
            r"biscott[[:alnum:]_]*", r"liquore", r"estratto", r"cacao", r"amaro",
        ],
        "latte": [r"panna", r"dessert",
            r"detergente", r"corpo", r"crema", r"bagnoschiuma", r"pan", r"biscott",
            r"gelat", r"yogurt", r"kefir", r"cioccolat", r"macchiato", r"fiocco", r"fiocchi",
            # Formaggi il cui nome commerciale INIZIA con "Latte ..." (es. "Latte
            # Montagna Alto Adige Stelvio DOP", ~20 EUR): il match testuale li
            # prendeva come latte, falsando il piano.
            r"stelvio", r"dop", r"formagg[[:alnum:]_]*", r"stagionat[[:alnum:]_]*",
            r"asiago", r"fontina", r"caciotta", r"toma",
        ],
        "acqua": [r"bibita", r"energy drink", r"red bull", r"fruity", r"aromatizzat[[:alnum:]_]*", r"limone", r"micellare", r"profumo", r"detergente", r"colonia", r"ossigenata", r"patch", r"hydrogel", r"contorno occhi", r"peonia", r"mask", r"demineralizzat[[:alnum:]_]*", r"bagnodoccia", r"doccia", r"shampoo", r"cetriolo"],
        "pasta": [r"bris.e", r"sfoglia", r"frolla", r"pizza", r"lievitat[[:alnum:]_]*", r"raviol[[:alnum:]_]*", r"tortell[[:alnum:]_]*", r"cappellett[[:alnum:]_]*", r"gnocch[[:alnum:]_]*", r"ripien[[:alnum:]_]*", r"pappa", r"pastina", r"lasagn[[:alnum:]_]*", r"cannellon[[:alnum:]_]*", r"dentifric[[:alnum:]_]*", r"placca", r"carie", r"antitartaro", r"collutor[[:alnum:]_]*", r"capitano"],
        "olio": [r"motor[[:alnum:]_]*", r"motore", r"benzina", r"diesel", r"15w", r"10w", r"5w", r"lubrificant[[:alnum:]_]*", r"shell", r"helix", r"detergente", r"doccia", r"eucerin"],
        "riso": [r"aceto", r"salsa", r"chips", r"gallo.s chips", r"gallette", r"snack", r"barrett[[:alnum:]_]*", r"soffiato", r"gatto", r"gatti", r"cane", r"cani", r"purina", r"gourmet", r"mao", r"pat[eé]", r"bao", r"filettini", r"senior", r"almo", r"nature", r"hydration", r"hfc", r"noodles", r"fusian", r"maggi", r"croccant[[:alnum:]_]*", r"pet[[:alnum:]_]*"],
        "pollo": [r"saikebon", r"noodle[[:alnum:]_]*", r"noodles", r"instant", r"adoc", r"day by day", r"gattin[[:alnum:]_]*", r"gatto", r"gatti", r"pet food", r"wurstel", r"w.rstel", r"tacchino", r"gatto", r"gatti", r"cane", r"cani", r"purina", r"gourmet", r"mao", r"pat[eé]", r"bao", r"filettini", r"senior", r"almo", r"nature", r"hydration", r"hfc", r"noodles", r"fusian", r"maggi", r"croccant[[:alnum:]_]*", r"pet[[:alnum:]_]*"],
        "petto": [r"saikebon", r"noodle[[:alnum:]_]*", r"noodles", r"instant", r"adoc", r"day by day", r"gattin[[:alnum:]_]*", r"gatto", r"gatti", r"cane", r"cani", r"purina", r"gourmet", r"mao", r"pat[eé]", r"bao", r"filettini", r"senior", r"almo", r"nature", r"hydration", r"hfc", r"noodles", r"fusian", r"maggi", r"croccant[[:alnum:]_]*", r"pet[[:alnum:]_]*"],
        "tonno": [r"gatto", r"gatti", r"cane", r"cani", r"purina", r"gourmet", r"mao", r"pat[eé]", r"bao", r"filettini", r"senior", r"almo", r"nature", r"hydration", r"hfc", r"croccant[[:alnum:]_]*", r"pet[[:alnum:]_]*", r"petfriends", r"surimi", r"granchio"],
        "insalata": [r"russa", r"capricciosa", r"maionese", r"di riso", r"di pasta", r"gatto", r"gatti", r"cane", r"cani", r"purina", r"gourmet", r"mao", r"pat[eé]", r"bao", r"filettini", r"senior", r"almo", r"nature", r"hydration", r"hfc", r"croccant[[:alnum:]_]*", r"pet[[:alnum:]_]*"],
        "pomodori": [r"gatto", r"gatti", r"cane", r"cani", r"purina", r"gourmet", r"mao", r"pat[eé]", r"bao", r"filettini", r"senior", r"almo", r"nature", r"hydration", r"hfc", r"noodles", r"fusian", r"maggi", r"croccant[[:alnum:]_]*", r"pet[[:alnum:]_]*"],
        "mele": [r"aceto", r"salsa", r"succo", r"nettare", r"omogeneizzat[[:alnum:]_]*", r"confettura", r"composta", r"biscott[[:alnum:]_]*", r"grancereale", r"mirtilli", r"nocciol[[:alnum:]_]*"],
        # Derivati che la regola generale (testa della voce prima di "con",
        # "al", "per"...: vedi _head_prefix_regex) non puo' riconoscere,
        # perche' nel nome la parola cercata sta proprio all'inizio.
        # Uova: chi scrive "uova" vuole la confezione di uova fresche, non le
        # uova sode sgusciate (erano le piu' economiche: vincevano sempre),
        # gli ovetti con sorpresa, le uova di pesce o la pasta all'uovo.
        "uova": _DERIVATI_UOVA,
        "uovo": _DERIVATI_UOVA,
        # Nutella: il barattolo, non i prodotti che ne portano il nome.
        "nutella": [
            r"biscuits", r"ready", r"go", r"cookies", r"croissant", r"gelato", r"donut",
            r"crepe[[:alnum:]_]*", r"pain", r"muffin", r"plant based", r"snack",
            # le monoporzioni da 15 g ("Nutella 6 x 15 g") costano meno del
            # barattolo piu' piccolo e vincerebbero sempre
            r"x 15 g",
        ],
        # "detersivo piatti" e' il detersivo a mano: le pastiglie per
        # lavastoviglie si chiamano spesso "... Detersivo Piatti ...".
        "piatti": _LAVASTOVIGLIE,
        "banane": [r"essiccat[[:alnum:]_]*", r"disidratat[[:alnum:]_]*", r"chips", r"succo", r"nettare", r"omogeneizzat[[:alnum:]_]*", r"yogurt", r"frullato"],
        # Marche di caffe': senza la parola "caffe" nella voce ("lavazza
        # qualita rossa") valgono comunque i formati qui sotto.
        **{marca: _FORMATI_CAFFE for marca in ("lavazza", "kimbo", "illy", "borbone", "vergnano", "segafredo")},
    }
    # riso gia' cotto o risotto pronto con il suo condimento, non il riso
    exclusions["riso"] = exclusions["riso"] + [r"cotto", r"pronto", r"tartufo", r"funghi", r"zafferano"]
    exclusions["caffe"] = exclusions["caffe"] + _FORMATI_CAFFE + [r"caramell[[:alnum:]_]*"]
    exclusions["tonno"] = exclusions["tonno"] + [
        # piatti pronti e condimenti a base di tonno, non la scatoletta
        r"per pasta", r"sugo", r"sughi", r"ragu", r"condimento", r"insalatissim[[:alnum:]_]*",
        r"insalat[[:alnum:]_]*", r"tramezzin[[:alnum:]_]*", r"pizza",
    ]
    # Le esclusioni valgono anche con piu' parole ("tonno rio mare" non deve
    # diventare il pate' di tonno), tranne quelle che l'utente ha scritto lui
    # stesso ("tonno pate'", "pasta sfoglia", "caffe latte").
    frase = " ".join(tokens)

    def richiesta(escl: str) -> bool:
        py = escl.replace("[[:alnum:]_]", r"\w")
        try:
            return re.search(r"(^|\W)(" + py + r")(\W|$)", frase) is not None
        except re.error:
            return False

    parts: list[str] = []
    for tok in tokens:
        for escl in exclusions.get(tok, []):
            if not richiesta(escl) and escl not in parts:
                parts.append(escl)
    # Esclusioni che descrivono lo STESSO tipo di prodotto con piu' parole
    # ("Uova Sode Sgusciate", "Capsule Compatibili Nespresso 10 Caps"): se
    # l'utente ne ha scritta una vuole quel tipo, e cadono tutte insieme.
    for famiglia in (_FORMATI_CAFFE, _DERIVATI_UOVA, _LAVASTOVIGLIE):
        if any(richiesta(escl) for escl in famiglia):
            parts = [escl for escl in parts if escl not in famiglia]
    if not parts:
        return r"$^"
    return r"(^|[^[:alnum:]_])(" + "|".join(parts) + r")([^[:alnum:]_]|$)"


def _has_irrelevant_terms(q: str) -> bool:
    return _irrelevant_regex(q) != r"$^"


def _required_regex(q: str) -> str:
    tokens = _search_tokens(q)
    if len(tokens) != 1:
        return r"$^"
    required = {
        "caffe": [
            r"arabica", r"grani", r"macinat[[:alnum:]_]*", r"solubil[[:alnum:]_]*",
            r"espresso", r"ciald[[:alnum:]_]*", r"capsul[[:alnum:]_]*", r"classico",
            r"classic", r"filtro", r"tradition", r"deka", r"decaffeinat[[:alnum:]_]*",
            r"americano", r"coffee",
        ],
        "riso": [r"riso", r"risott[[:alnum:]_]*", r"carnaroli", r"arborio", r"basmati", r"roma", r"originario", r"parboiled"],
        "pollo": [r"pollo", r"petto", r"cosc[[:alnum:]_]*", r"sovracos[[:alnum:]_]*", r"fusi", r"bocconcini", r"filett[[:alnum:]_]*", r"arrosto"],
        "tonno": [r"tonno", r"filett[[:alnum:]_]*", r"tranc[[:alnum:]_]*", r"rio mare", r"nostromo", r"mareblu", r"as do mar"],
        "insalata": [r"insalat[[:alnum:]_]*", r"lattuga", r"gentile", r"iceberg", r"misticanza", r"rucola", r"valeriana", r"songino", r"belga"],
        "pomodori": [r"pomodor[[:alnum:]_]*", r"pelati", r"passata", r"datterini", r"ciliegini"],
        "mele": [r"mele", r"mela", r"golden", r"gala", r"fuji", r"renetta", r"granny"],
        "acqua": [r"acqua", r"naturale", r"frizzante", r"effervescente", r"minerale"],
    }
    parts = required.get(tokens[0], [])
    if not parts:
        return r"$^"
    return r"(^|[^[:alnum:]_])(" + "|".join(parts) + r")([^[:alnum:]_]|$)"


def _has_required_terms(q: str) -> bool:
    return _required_regex(q) != r"$^"


# ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ Schemi ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬

class ListCreate(BaseModel):
    name: str = "Lista spesa"


class ItemAdd(BaseModel):
    product_id: Optional[str] = None
    product_name: Optional[str] = None
    quantity: float = 1
    unit: Optional[str] = None


class OptimizeRequest(BaseModel):
    lat: float
    lng: float
    radius_km: float = 5.0
    max_stores: int = 2          # quanti negozi al massimo nella soluzione


class QuickItem(BaseModel):
    query: str                   # testo libero, es. "latte", "pasta barilla"
    quantity: float = 1
    # Se l'utente ha SCELTO un prodotto reale dall'autocomplete, ne arriva l'id:
    # in quel caso confrontiamo ESATTAMENTE quel prodotto tra i negozi (apples
    # to apples), invece del match testuale "il piu' economico che assomiglia".
    product_id: Optional[str] = None


class QuickOptimizeRequest(BaseModel):
    items: list[QuickItem]
    lat: float
    lng: float
    radius_km: float = 5.0
    # Strategia di ottimizzazione (Fase 1 auto-carrello):
    #   "cheapest"      → minimizza il totale (split multi-negozio): default
    #   "fewest_stores" → preferisci un solo negozio (best_single)
    #   "availability"  → preferisci prodotti disponibili (in_stock) poi prezzo
    # Nota: cheapest e fewest_stores sono già entrambi nel risultato; strategy
    # cambia solo la selezione per-voce quando è "availability" e viene rimandata
    # al client come suggerimento su quale piano evidenziare.
    strategy: str = "cheapest"
    # Piano "1+1" con costi veri (services/piano_netto.py): quanti negozi al
    # massimo e quale risparmio netto giustifica un negozio in piu'.
    max_negozi: int = Field(2, ge=1, le=3)
    soglia_eur: float = Field(5.0, ge=0, le=100)
    soglia_pct: float = Field(5.0, ge=0, le=50)


# ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ Endpoint ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬

@router.get("/", dependencies=[Depends(block_personal_features)])
async def get_lists(user_id: str = Query(...), db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        text("SELECT * FROM shopping_lists WHERE user_id = :uid ORDER BY created_at DESC"),
        {"uid": user_id},
    )
    return [dict(r) for r in result.mappings().all()]


@router.post("/", dependencies=[Depends(block_personal_features)])
async def create_list(body: ListCreate, user_id: str = Query(...), db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        text("INSERT INTO shopping_lists (user_id, name) VALUES (:uid, :name) RETURNING *"),
        {"uid": user_id, "name": body.name},
    )
    await db.commit()
    return dict(result.mappings().first())


@router.get("/{list_id}", dependencies=[Depends(block_personal_features)])
async def get_list(list_id: str, db: AsyncSession = Depends(get_db)):
    lst = await db.execute(
        text("SELECT * FROM shopping_lists WHERE id = :id"),
        {"id": list_id},
    )
    row = lst.mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Lista non trovata")

    items = await db.execute(
        text("""
            SELECT li.*, p.name AS product_name_db, p.image_url, p.unit AS product_unit
            FROM list_items li
            LEFT JOIN products p ON li.product_id = p.id
            WHERE li.list_id = :lid
            ORDER BY li.sort_order
        """),
        {"lid": list_id},
    )
    return {**dict(row), "items": [dict(i) for i in items.mappings().all()]}


@router.post("/{list_id}/items", dependencies=[Depends(block_personal_features)])
async def add_item(list_id: str, body: ItemAdd, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        text("""
            INSERT INTO list_items (list_id, product_id, product_name, quantity, unit)
            VALUES (:lid, :pid, :pname, :qty, :unit)
            RETURNING *
        """),
        {
            "lid": list_id,
            "pid": body.product_id,
            "pname": body.product_name,
            "qty": body.quantity,
            "unit": body.unit,
        },
    )
    await db.commit()
    return dict(result.mappings().first())


@router.delete("/{list_id}/items/{item_id}", status_code=204, dependencies=[Depends(block_personal_features)])
async def remove_item(list_id: str, item_id: str, db: AsyncSession = Depends(get_db)):
    await db.execute(
        text("DELETE FROM list_items WHERE id = :iid AND list_id = :lid"),
        {"iid": item_id, "lid": list_id},
    )
    await db.commit()


# Igiene dati (vedi core/freshness): nei piani di ottimizzazione entrano solo
# prezzi non in quarantena e abbastanza freschi per la loro catena. Il
# frammento SQL e i suoi bind param sono deterministici: costruiti una volta
# a livello di modulo e riusati a ogni richiesta.
_FRESH_PARAMS: dict = {}
_FRESH_SQL = fresh_price_sql(_FRESH_PARAMS, price_alias="pr", chain_alias="c")


def _punto_vendita_nel_raggio_sql(f: str) -> str:
    """Un negozio in cui si puo' entrare, attivo e nel raggio (alias dato).

    Non gli online e non i negozi "offerte": servono punti vendita veri.
    """
    return f"""{f}.is_active = TRUE
                      AND {f}.external_id NOT LIKE '%-online'
                      AND {f}.external_id NOT LIKE '%-offerte'
                      AND ST_DWithin(
                            {f}.coordinates::geography,
                            ST_Point(:lng, :lat)::geography,
                            :radius_m
                          )"""


def _zona_sql(s: str, c: str) -> str:
    """Condizione "questo negozio serve la zona dell'utente", sugli alias dati.

    Negozio online (se la catena consegna in questa regione), negozio entro
    il raggio, oppure negozio "offerte" nazionale di una catena che nel
    raggio ha un punto vendita. Sta in una funzione perche' ogni query la usa
    due volte, e le due copie devono restare identiche (vedi _NEGOZI_ZONA_SQL).

    Il terzo caso: Lidl, Penny e Aldi pubblicano solo le offerte del
    volantino, e nel database stanno tutte su UN negozio per catena
    ("lidl-offerte"...: l'elenco e' geo_coverage.NEGOZI_OFFERTE_NAZIONALI),
    che non e' online e non e' nel raggio di nessuno. Chi aveva un Lidl a un
    chilometro non ne vedeva mai le offerte nel piano (visto il 2026-12-05 a
    Crema). Valgono in tutti i punti vendita della catena: entrano se ce n'e'
    uno nel raggio, e la riga viene poi attribuita a quello piu' vicino
    (_NEGOZIO_MOSTRATO_SQL). La sottoquery si calcola solo per i negozi
    dell'elenco (tre righe), e cerca nell'indice spaziale.
    """
    return f"""(
            ({s}.external_id LIKE '%-online' AND NOT ({c}.slug = ANY(string_to_array(:no_online, ','))))
            OR ST_DWithin(
                 {s}.coordinates::geography,
                 ST_Point(:lng, :lat)::geography,
                 :radius_m
               )
            OR ({s}.external_id = ANY(string_to_array(:negozi_offerte, ','))
                AND EXISTS (
                    SELECT 1
                    FROM stores vf
                    WHERE vf.chain_id = {s}.chain_id
                      AND {_punto_vendita_nel_raggio_sql("vf")}
                ))
          )"""


_ZONA_SQL = _zona_sql("s", "c")

# Gli id dei negozi della zona, in un array. Non dipende dalle righe attorno:
# Postgres lo calcola una volta sola per query (InitPlan) leggendo `stores`,
# che ha poche migliaia di righe.
_NEGOZI_ZONA_SQL = f"""ARRAY(
            SELECT zs.id
            FROM stores zs
            JOIN chains zc ON zs.chain_id = zc.id
            WHERE zs.is_active = TRUE
              AND {_zona_sql("zs", "zc")}
        )"""

# Il negozio che si MOSTRA per una riga di prezzo (`n`), dato quello in cui il
# prezzo e' registrato (`s`). Sono lo stesso negozio, tranne che per le offerte
# nazionali di una catena (vedi _zona_sql): quelle si attribuiscono al punto
# vendita della catena piu' vicino nel raggio, perche' e' li' che si va a
# comprarle. Nome, distanza e servizi della risposta sono i suoi; se quel
# negozio ha anche prezzi suoi, per ogni voce resta la riga migliore delle due
# (DISTINCT ON (n.id)). La provenienza resta quella della riga (pr.source,
# sconto, scadenza): l'etichetta "offerta volantino" la decide price_origin.
# La sottoquery ha una condizione che non guarda `vicino`: per tutte le altre
# righe Postgres non la esegue nemmeno (One-Time Filter).
_NEGOZIO_MOSTRATO_SQL = f"""LEFT JOIN LATERAL (
        SELECT vicino.id
        FROM stores vicino
        WHERE s.external_id = ANY(string_to_array(:negozi_offerte, ','))
          AND vicino.chain_id = s.chain_id
          AND {_punto_vendita_nel_raggio_sql("vicino")}
        ORDER BY ST_Distance(vicino.coordinates::geography, ST_Point(:lng, :lat)::geography),
                 vicino.id
        LIMIT 1
    ) fisico ON TRUE
    JOIN stores n ON n.id = COALESCE(fisico.id, s.id)"""

# Le colonne del negozio nella risposta: sempre quelle del negozio mostrato.
_COLONNE_NEGOZIO_SQL = """n.id::text          AS store_id,
        n.name              AS store_name,
        c.name              AS chain_name,
        c.slug              AS chain_slug,
        c.shop_url          AS shop_url,
        n.has_delivery      AS has_delivery,
        n.has_click_collect AS has_click_collect,
        (n.external_id LIKE '%-online') AS is_online,
        n.external_id       AS external_id,
        CASE WHEN n.external_id LIKE '%-online' THEN NULL
             ELSE ROUND(ST_Distance(
                    n.coordinates::geography,
                    ST_Point(:lng, :lat)::geography
                  )::numeric / 1000, 2)
        END                 AS distance_km"""

# Nome e marca del prodotto in minuscolo, per il prefiltro dei candidati (vedi
# il punto 1 qui sotto e _prefilter_like). Il minuscolo e' quello "solo ASCII"
# (COLLATE "C"): abbassa soltanto A-Z, senza passare dalle regole della lingua
# del database, ed e' quindi piu' leggero: conta, perche' questa espressione
# e' l'unica calcolata su TUTTI i prodotti. Basta, perche' la parola cercata
# e' fatta di sole lettere a-z. Gli unici due caratteri non ASCII che il
# lower() vero trasforma in una lettera ASCII (la I con il punto, U+0130, e
# il simbolo del kelvin, U+212A) vengono tradotti prima: cosi' il prefiltro
# non scarta mai una riga che il resto della query accetterebbe.
# Se cambia, va ricreato l'indice proposto in infra/proposta_indici_quick.sql
# (se nel frattempo e' stato creato).
_PREFILTER_SQL = (
    "lower(translate(pp.name || ' ' || COALESCE(pp.brand, ''), chr(304) || chr(8490), 'ik')"
    ' COLLATE "C")'
)

# Lettere accentate che si incontrano nei nomi dei prodotti, e la lettera
# semplice che le sostituisce nel confronto (vedi _norm_sql). Solo minuscole:
# si applica dopo lower(). Corta apposta: translate() costa in proporzione a
# questa lista (misurato il 2026-12-05: con 52 lettere, su tutti i prodotti,
# 1,2 s invece di 0,15). Per questo NON sta nel prefiltro qui sopra, che e'
# l'unica espressione calcolata su tutto il catalogo: li' gli accenti restano
# e a tenerne conto e' la parola cercata (vedi _prefilter_like).
_ACCENTATE = "éèàùìüäòáóúêëí"      # quelle presenti nel catalogo, dalla piu' frequente
_SENZA_ACCENTO = "eeauiuaoaoueei"


def _norm_sql(espressione: str) -> str:
    """Il testo su cui si confrontano le parole: minuscolo e senza accenti.

    Le parole della voce arrivano senza accenti (_search_tokens). Finche' il
    nome li teneva, "caffe lavazza" non trovava "Lavazza Caffè Macinato" e
    "lavazza qualita rossa" non trovava "Qualità Rossa": la voce risultava
    "non trovata" con decine di prodotti a scaffale (visto il 2026-12-05).
    "extra vergine" diventa "extravergine", come in _search_tokens.
    """
    return (
        f"regexp_replace(translate(lower({espressione}), '{_ACCENTATE}', '{_SENZA_ACCENTO}'), "
        "'extra[ -]vergine', 'extravergine', 'g')"
    )

# Query SQL: per ogni negozio, il prodotto che E' la voce chiesta; tra quelli,
# il piu' economico. DISTINCT ON (s.id) + ORDER BY s.id, classe, match_rank,
# prezzo = 1 riga per negozio.
#
# CHE COSA VUOL DIRE "E' LA VOCE". Prima vinceva il piu' economico tra tutti i
# prodotti che contenevano le parole, che spesso e' un DERIVATO: "uova" dava
# le uova sode sgusciate, "olio extravergine" le tigelle con olio
# extravergine, "nutella" i Nutella Biscuits (visto il 2026-12-05 a Crema).
# Ora ogni candidato ha una `classe`:
#   0 = derivato: la testa della voce (_testa) compare nel nome solo dopo un
#       marcatore di ingrediente o scopo ("Tigelle CON olio", "Biscotti AL
#       latte", "Zero zucchero"). Si mostra solo se tra i candidati non c'e'
#       nient'altro: meglio "in questo negozio non c'e'" di un prodotto
#       sbagliato nel carrello;
#   1 = variante non chiesta ("senza lattosio", "zero", "decaffeinato", "per
#       pasta"): si prende solo se nel negozio non c'e' il prodotto liscio;
#   2 = il prodotto.
# Dentro la classe resta match_rank (10 = il nome e' solo la voce piu' la
# quantita': "Nutella 750 g"; 9 = il nome comincia con la voce; 8 = la voce e'
# nel nome; 7 = nella marca; 6 = le parole ci sono tutte, sparse) e poi il
# prezzo. "Negozio" e' quello che si mostra (n, vedi _NEGOZIO_MOSTRATO_SQL):
# di solito quello del prezzo, per le offerte nazionali il punto vendita
# vicino. In piu' le esclusioni per parola di _irrelevant_regex, per i
# derivati che nessuna regola generale riconosce ("Uova sode").
# Tutti i confronti si fanno sul testo senza accenti (_norm_sql).
#
# PERCHE' E' SCRITTA COSI'. Una lista di 10 voci impiegava da 24 a 40 secondi
# (misurato il 2026-11-28, Pantigliate MI, raggio 10 km); ora circa 2. Il
# tempo andava in due posti, e per ciascuno c'e' qui una condizione in piu'.
# Tutte e due sono IMPLICATE dalle condizioni che c'erano gia': non tolgono e
# non aggiungono nessuna riga, dicono solo a Postgres da dove partire.
#
# 1. Il prefiltro `LIKE :q_like` sui candidati (circa 2,4 s per voce, anche a
#    database caldo: era la parte piu' grossa). Senza, per ognuno degli ~87
#    mila prodotti si calcolavano tre espressioni regolari e un to_tsvector.
#    Ma un prodotto accettato dalla ricerca contiene per forza, nel nome o
#    nella marca, le parole cercate: si controlla prima quello, con un LIKE
#    che costa una frazione, e il resto si calcola solo sulle righe rimaste.
#
# 2. `pr.store_id = ANY(negozi della zona)` sui prezzi (altri 15 s circa a
#    database freddo). Senza, per ognuno degli 80 candidati venivano letti i
#    prezzi correnti di TUTTI i negozi d'Italia (un centinaio di righe sparse
#    sul disco, nella stima di Postgres) e solo dopo si scartavano quelli
#    fuori zona. Con l'elenco dei negozi pronto, l'indice parziale su
#    prices(product_id, store_id) WHERE is_current legge soltanto le coppie
#    prodotto/negozio che servono. La condizione di zona in fondo alla query
#    resta: e' lei la definizione, questa e' la stessa cosa detta in una forma
#    che l'indice sa usare.
#
# 3. Anche con il LIKE, ogni voce leggeva TUTTI i prodotti (~87 mila righe,
#    ~2.900 blocchi). Il database ha poca memoria e quella tabella ne esce
#    spesso: misurato il 2026-11-28, una voce costava ~3.400 blocchi letti dal
#    disco e ~3 s. Per questo la scrematura del punto 1 si fa, quando si
#    puo', su una copia in memoria del catalogo (_indice_prodotti), e la query
#    legge per chiave primaria solo gli id rimasti (_QUICK_ITEM_IDS_SQL, con
#    il LIKE ancora in AND). Lista di 10 voci a freddo: da ~8 s a ~4,4 s.
#
# Gli ORDER BY finiscono con gli id: a parita' di pertinenza e di prezzo la
# scelta era lasciata al caso, e la stessa lista poteva dare due prodotti
# diversi in due chiamate di seguito (visto succedere). Ora e' stabile.
#
# 4. `LIMIT 80` taglia i candidati PRIMA di guardare i prezzi: restano gli 80
#    nomi piu' simili alla voce in tutto il catalogo nazionale, che abbiano o
#    no un prezzo nei negozi della zona. Per una parola sola e molto comune
#    ("latte", "birra": migliaia di prodotti) quegli 80 sono i nomi piu' corti
#    e generici, e puo' non essercene nessuno in vendita qui: la voce
#    risultava "non trovata" pur con decine di prodotti a scaffale (visto il
#    2026-12-05 a Crema e a Milano). Quando la query torna vuota la si ripete
#    quindi con `solo_in_zona` (vedi _leggi_voce): tra i candidati entra solo
#    chi ha almeno un prezzo valido in zona, e gli 80 si scelgono tra quelli.
#    Costa un accesso all'indice dei prezzi per OGNI prodotto che contiene la
#    parola, per questo non e' la query di tutti i giorni.
_PREZZO_VALIDO_SQL = f"""pr.price >= :min_valid_price
      AND NOT pr.quarantined
      AND {_FRESH_SQL}"""
_PROMO_NON_SCADUTA_SQL = """(
            pr.promo_expires IS NULL
            OR pr.promo_expires >= (now() AT TIME ZONE 'Europe/Rome')::date
          )"""
# "Ha almeno un prezzo che la query accetterebbe in un negozio della zona":
# le stesse condizioni del SELECT finale. OFFSET 0 la tiene una sottoquery
# valutata prodotto per prodotto, sull'indice prices(product_id, store_id):
# senza, Postgres puo' trasformarla in un join e leggere tutti i prezzi
# correnti. Sta in fondo al WHERE dei candidati: si calcola solo per i
# prodotti che hanno gia' passato il match sul testo.
_IN_ZONA_SQL = f"""
          AND EXISTS (
              SELECT 1
              FROM prices pr
              JOIN stores s ON pr.store_id = s.id AND s.is_active = TRUE
              JOIN chains c ON s.chain_id = c.id
              WHERE pr.product_id = p.id AND pr.is_current = TRUE
                AND pr.store_id = ANY({_NEGOZI_ZONA_SQL})
                AND {_PREZZO_VALIDO_SQL}
                AND {_PROMO_NON_SCADUTA_SQL}
              OFFSET 0
          )"""


def _quick_item_sql(prefiltro: str, solo_in_zona: bool = False):
    """La query di una voce, con il prefiltro dei candidati dato (vedi sotto).

    Con `solo_in_zona` i candidati sono solo prodotti con un prezzo valido in
    un negozio della zona (punto 4 del commento sopra).
    """
    in_zona = _IN_ZONA_SQL if solo_in_zona else ""
    return text(f"""
    WITH candidates AS MATERIALIZED (
        SELECT p.*,
               -- 0 derivato, 1 variante non chiesta, 2 il prodotto (vedi sopra).
               -- substring() rende cio' che sta prima della testa della voce:
               -- NULL se la testa non e' nel nome, e allora non e' un derivato.
               CASE
                   WHEN :has_head AND substring(p.nome_n from :head_prefix_re) ~ :marker_re THEN 0
                   WHEN :has_variant AND p.nome_n ~ :variant_re THEN 1
                   ELSE 2
               END AS classe,
               CASE
                   WHEN p.nome_n ~ :q_pure_re THEN 10
                   WHEN p.nome_n ~ :q_start_re THEN 9
                   WHEN p.nome_n ~ :q_word_re THEN 8
                   WHEN p.marca_n ~ :q_word_re THEN 7
                   ELSE 6
               END AS match_rank
        FROM (
            -- Prefiltro (punto 1 del commento sopra). OFFSET 0 lo tiene
            -- separato dal resto: prima si scarta, poi si calcola. Nome e
            -- marca ripuliti (_norm_sql) si calcolano qui una volta sola,
            -- e solo per le righe che hanno passato il prefiltro.
            SELECT pp.*,
                   {_norm_sql("pp.name")} AS nome_n,
                   {_norm_sql("COALESCE(pp.brand, '')")} AS marca_n
            FROM products pp
            WHERE {prefiltro}
            OFFSET 0
        ) p
        WHERE (
              p.nome_n ~ :q_word_re
              OR p.marca_n ~ :q_word_re
              OR to_tsvector('simple', p.nome_n || ' ' || p.marca_n)
                    @@ plainto_tsquery('simple', :q_tsquery)
            )
          AND NOT (:has_irrelevant AND (p.nome_n || ' ' || p.marca_n) ~ :irrelevant_re)
          AND NOT (:has_required AND (p.nome_n || ' ' || p.marca_n) !~ :required_re){in_zona}
        ORDER BY classe DESC, match_rank DESC, similarity(p.name, :q) DESC, p.updated_at DESC NULLS LAST, p.id
        LIMIT 80
    )
    SELECT DISTINCT ON (n.id)
        {_COLONNE_NEGOZIO_SQL},
        pr.price            AS price,
        pr.price_per_unit   AS price_per_unit,
        pr.product_url      AS product_url,
        p.id::text          AS product_id,
        p.name              AS product_name,
        -- il codice a barre cosi' com'e' in catalogo (anche gli pseudo-codici
        -- interni tipo "eurospin_..."): va nella risposta come matched_barcode
        p.barcode           AS barcode,
        p.image_url         AS image_url,
        pr.in_stock         AS in_stock,
        pr.source           AS source,
        pr.promo_expires    AS promo_expires,
        -- prova che la riga e' davvero un'offerta e non il prezzo di
        -- scaffale: serve a price_origin per decidere l'origine per RIGA
        pr.original_price   AS original_price,
        NULLIF(TRIM(pr.promo_label), '') AS promo_label
    FROM candidates p
    JOIN prices pr ON pr.product_id = p.id AND pr.is_current = TRUE
                  AND pr.store_id = ANY({_NEGOZI_ZONA_SQL})
    JOIN stores s  ON pr.store_id = s.id   AND s.is_active = TRUE
    JOIN chains c  ON s.chain_id = c.id
    {_NEGOZIO_MOSTRATO_SQL}
    WHERE {_PREZZO_VALIDO_SQL}
      -- Una promo SCADUTA non entra nel piano carrello. La selezione e'
      -- `ORDER BY pr.price ASC`, quindi la riga piu' economica vince: senza
      -- questo filtro un'offerta finita ma ancora is_current e fresca veniva
      -- scelta, sommata nel totale e nel risparmio dichiarato, e poi la
      -- pagina le stampava accanto il badge rosso "offerta scaduta". Stesso
      -- filtro di offers.py e offers_rebuild.py, sullo stesso calendario
      -- civile italiano che usa price_origin (CURRENT_DATE sarebbe il fuso
      -- della sessione Postgres, UTC su Supabase).
      AND {_PROMO_NON_SCADUTA_SQL}
      AND {_ZONA_SQL}
      -- Un derivato (classe 0) entra solo se tra i candidati non c'e' altro.
      AND (p.classe > 0 OR NOT EXISTS (SELECT 1 FROM candidates altri WHERE altri.classe > 0))
    -- Prima la classe e la pertinenza, poi il prezzo: il piu' economico si
    -- sceglie solo tra i prodotti che sono davvero la voce chiesta.
    -- Con strategia "availability" (:prefer_stock) il prodotto in stock vince a
    -- parità di pertinenza; altrimenti conta solo prezzo. NULL trattato come
    -- disponibile (nessuna info negativa).
    ORDER BY n.id,
             p.classe DESC,
             p.match_rank DESC,
             (CASE WHEN :prefer_stock THEN COALESCE(pr.in_stock, TRUE) ELSE TRUE END) DESC,
             pr.price ASC,
             p.id, pr.id
""")

_PREFILTRO_LIKE = f"{_PREFILTER_SQL} LIKE :q_like"
_QUICK_ITEM_SQL = _quick_item_sql(_PREFILTRO_LIKE)
# Stessa query, con i candidati gia' scremati in memoria (vedi _indice_prodotti):
# invece di leggere tutti i prodotti si leggono, per chiave primaria, solo
# quelli che contengono la parola. Il LIKE resta come condizione: e' gratis
# sulle poche righe lette, e cosi' una copia in memoria non aggiornata puo'
# al massimo far mancare un prodotto, mai aggiungerne uno.
_PREFILTRO_IDS = f"pp.id = ANY(CAST(CAST(:q_ids AS text[]) AS uuid[])) AND {_PREFILTRO_LIKE}"
_QUICK_ITEM_IDS_SQL = _quick_item_sql(_PREFILTRO_IDS)
# Le due query di riserva per quando quelle sopra tornano vuote (punto 4):
# stessi parametri, candidati scelti solo tra i prodotti in vendita in zona.
_QUICK_ITEM_ZONA_SQL = _quick_item_sql(_PREFILTRO_LIKE, solo_in_zona=True)
_QUICK_ITEM_IDS_ZONA_SQL = _quick_item_sql(_PREFILTRO_IDS, solo_in_zona=True)


# Variante per prodotto SCELTO: stesso prodotto (p.id) confrontato tra i negozi.
_QUICK_ITEM_BY_ID_SQL = text(f"""
    SELECT DISTINCT ON (n.id)
        {_COLONNE_NEGOZIO_SQL},
        pr.price            AS price,
        pr.price_per_unit   AS price_per_unit,
        pr.product_url      AS product_url,
        p.id::text          AS product_id,
        p.name              AS product_name,
        -- il codice a barre cosi' com'e' in catalogo (anche gli pseudo-codici
        -- interni tipo "eurospin_..."): va nella risposta come matched_barcode
        p.barcode           AS barcode,
        p.image_url         AS image_url,
        pr.in_stock         AS in_stock,
        pr.source           AS source,
        pr.promo_expires    AS promo_expires,
        pr.original_price   AS original_price,
        NULLIF(TRIM(pr.promo_label), '') AS promo_label
    FROM products p
    JOIN prices pr ON pr.product_id = p.id AND pr.is_current = TRUE
                  -- Come in _QUICK_ITEM_SQL (punto 2): solo i negozi della zona.
                  AND pr.store_id = ANY({_NEGOZI_ZONA_SQL})
    JOIN stores s  ON pr.store_id = s.id   AND s.is_active = TRUE
    JOIN chains c  ON s.chain_id = c.id
    {_NEGOZIO_MOSTRATO_SQL}
    WHERE pr.price >= :min_valid_price
      AND NOT pr.quarantined
      AND {_FRESH_SQL}
      AND p.id = :pid
      -- Come in _QUICK_ITEM_SQL: le promo scadute non entrano nel piano.
      AND (
            pr.promo_expires IS NULL
            OR pr.promo_expires >= (now() AT TIME ZONE 'Europe/Rome')::date
          )
      AND {_ZONA_SQL}
    ORDER BY n.id,
             (CASE WHEN :prefer_stock THEN COALESCE(pr.in_stock, TRUE) ELSE TRUE END) DESC,
             pr.price ASC,
             pr.id
""")


# Parole che nel nome possono essere scritte in un altro modo: il prefiltro
# ne cerca un pezzo che c'e' di sicuro ("extra vergine", "Müller").
_AGHI_SPECIALI = {"extravergine": "vergine", "muller": "ller"}
# Parole corte con l'accento sull'ultima lettera (tè, ragù, purè...): per
# quelle piu' lunghe la regola e' generale, vedi _prefilter_like.
_ACCENTO_FINALE = frozenset({"te", "ragu", "pure", "piu", "menu", "rose", "pate", "sake"})


def _prefilter_like(q: str) -> str:
    """Schema LIKE del prefiltro dei candidati (_QUICK_ITEM_SQL, punto 1).

    I tre modi in cui un prodotto entra tra i candidati (frase nel nome,
    frase nella marca, tutte le parole chiave nel full-text di nome + marca)
    chiedono tutti che ogni parola chiave (_parole_chiave) compaia nel nome o
    nella marca. Basta quindi pretenderne una: la piu' lunga, che scarta di
    piu'.

    Si usano solo le parole fatte di sole lettere: per quelle il full-text
    'simple' tiene la parola cosi' com'e', mentre di una sigla con cifre
    ("7up", "500g") non si puo' dire lo stesso senza provarlo.

    Il resto della query confronta senza accenti (_norm_sql), il prefiltro no
    (costerebbe troppo: vedi _ACCENTATE). In italiano l'accento scritto cade
    sull'ultima lettera (caffè, qualità, ragù): alla parola si toglie quindi
    la vocale finale, e "qualit" trova sia "qualita" sia "qualità". Per le
    parole corte si fa solo se sono note (_ACCENTO_FINALE): "pane" senza la
    "e" lascerebbe passare mezzo catalogo. Limite noto: un accento IN MEZZO
    alla parola scelta ("crepes" per "Crêpes") non si trova, come prima.
    "tè" diventa "t" e lascia passare quasi tutto: la voce e' lenta (qualche
    secondo, una volta ogni _CACHE_TTL_S) ma trova il tè, che prima non
    trovava.
    Senza una parola adatta il prefiltro lascia passare tutto ("%"): la query
    torna lenta come prima, ma il risultato e' lo stesso.
    """
    parole = [tok for tok in _parole_chiave(q) if tok.isalpha()]
    if not parole:
        return "%"
    ago = max(parole, key=len)
    ago = _AGHI_SPECIALI.get(ago, ago)
    if ago[-1] in "aeiou" and (len(ago) >= 5 or ago in _ACCENTO_FINALE):
        ago = ago[:-1]
    return f"%{ago}%"


# ── Letture veloci: cache per voce, corsie di lettura ───────────────────────
# Con le due condizioni qui sopra una voce costa decimi di secondo invece di
# secondi. Il resto del tempo si toglie cosi':
# - le voci si leggono INSIEME e non una dopo l'altra. Una AsyncSession non
#   regge due query alla volta, quindi le letture passano da poche "corsie",
#   ognuna con la sua sessione (vedi quick_cache.Lanes);
# - le corsie sono al massimo _MAX_LETTURE_INSIEME in tutto il processo (non
#   per richiesta): il pooler di Supabase concede poche connessioni e servono
#   anche al resto del backend;
# - il risultato di ogni voce resta in memoria per _CACHE_TTL_S. I prezzi
#   cambiano al massimo una volta al giorno, e l'app chiama quick-warm a ogni
#   modifica della lista: quando l'utente preme "Calcola" le voci sono gia' li'.
_CACHE_TTL_S = 15 * 60
# Tetti di memoria (il servizio gira con 512 MB). Una riga in cache occupa
# circa 1,7 KB: 20.000 righe sono al massimo ~35 MB, qualunque sia la zona.
# Il tetto sulle voci da solo non basterebbe: in una zona con 300 negozi una
# voce pesa cento volte una voce di una zona con 3.
_CACHE_MAX_VOCI = 1500
_CACHE_MAX_RIGHE = 20_000
# Il testo della voce fa parte della chiave, e i tetti qui sopra contano le
# righe, non le chiavi: una "voce" di un megabyte ripetuta 1.500 volte li
# aggirerebbe. Una voce vera e' di poche parole: oltre questa lunghezza si
# legge lo stesso, ma senza tenere nulla in memoria.
_CACHE_MAX_TESTO = 200
_MAX_LETTURE_INSIEME = 4
# Una lettura bloccata terrebbe occupata una corsia per sempre: oltre questo
# tempo si annulla (la query normale sta sotto il secondo).
_TEMPO_MASSIMO_LETTURA_S = 60.0
# quick-warm non accoda altro lavoro se il database e' gia' indietro di tanto.
_MAX_IN_VOLO_PER_SCALDARE = 80

_quick_cache = QuickCache(
    ttl_s=_CACHE_TTL_S,
    max_voci=_CACHE_MAX_VOCI,
    max_peso=_CACHE_MAX_RIGHE,
    peso=lambda valore: len(valore[1]),  # (colonne, righe): vedi _compatta
)
# Fabbrica delle sessioni delle corsie. E' un nome di modulo perche' i test lo
# sostituiscono con un database finto. Le sessioni sono in AUTOCOMMIT: fanno
# solo SELECT singole, e senza transazione esplicita si risparmiano BEGIN e
# ROLLBACK, cioe' due viaggi verso il database per ogni sessione aperta.
_quick_sessions = async_sessionmaker(
    engine.execution_options(isolation_level="AUTOCOMMIT"), expire_on_commit=False
)
# `lambda` e non `_quick_sessions` diretto: il nome va riletto a ogni apertura,
# altrimenti la sostituzione fatta dai test non avrebbe effetto.
_quick_lanes = Lanes(_MAX_LETTURE_INSIEME, lambda: _quick_sessions())
# Copia in memoria di (id, nome + marca in minuscolo) di tutti i prodotti: la
# scrematura dei candidati di ogni voce si fa qui invece che sul database
# (vedi _QUICK_ITEM_IDS_SQL). Si rilegge in background ogni _CACHE_TTL_S;
# oltre un'ora senza riletture riuscite non si usa piu' e si torna al LIKE.
# Occupa pochi MB (una sequenza di byte e una lista di id). I test la
# spengono mettendo None.
_indice_prodotti: Optional[IndiceTesti] = IndiceTesti(ttl_s=_CACHE_TTL_S, max_eta_s=3600.0)
# Oltre questo numero di prodotti che contengono la parola si usa il LIKE:
# leggerli tutti per chiave primaria costerebbe quanto leggere la tabella.
_INDICE_MAX_ID = 8000
_INDICE_SQL = text(f"SELECT pp.id::text AS id, {_PREFILTER_SQL} AS testo FROM products pp")
# Scaldature in corso. asyncio tiene dei task solo un riferimento debole:
# senza questo insieme potrebbero essere raccolti a meta' lavoro.
_scaldature: set = set()


async def _nessuna_sessione() -> None:
    """Dependency di optimize-quick: via HTTP non c'e' una sessione di richiesta.

    Le voci si leggono sulle corsie (vedi _leggi_dal_database). Il parametro
    `db` resta per chi chiama la funzione da Python con una sessione esplicita
    (i test con il database finto, services/assistant_tools.py); dichiararlo
    come dependency serve solo a non farlo leggere a FastAPI dalla richiesta.
    """
    return None


def _compatta(righe) -> tuple:
    """Righe del database -> (colonne, tuple di valori), per la cache.

    Le tuple occupano meno dei dict e non si possono modificare: quello che
    sta in cache e' condiviso tra le richieste e deve restare com'e'.
    """
    if not righe:
        return (), ()
    colonne = tuple(righe[0].keys())
    return colonne, tuple(tuple(r[c] for c in colonne) for r in righe)


def _espandi(valore: tuple) -> list[dict]:
    """Inverso di _compatta: dict nuovi a ogni richiesta."""
    colonne, righe = valore
    return [dict(zip(colonne, r)) for r in righe]


async def _leggi_dal_database(sql, params: dict) -> tuple:
    """Una lettura: aspetta il turno su una corsia e legge dalla sua sessione."""
    in_coda = time.perf_counter()

    async def lavoro(sessione) -> tuple:
        partenza = time.perf_counter()
        async with asyncio.timeout(_TEMPO_MASSIMO_LETTURA_S):
            esito = await sessione.execute(sql, params)
        valore = _compatta(esito.mappings().all())
        logger.debug(
            "quick: %s -> %d righe in %.0f ms (in coda %.0f ms)",
            params.get("pid") or params.get("q"), len(valore[1]),
            (time.perf_counter() - partenza) * 1000, (partenza - in_coda) * 1000,
        )
        return valore

    return await _quick_lanes.run(lavoro)


async def _leggi_con_cache(chiave: tuple, prepara) -> tuple[list, bool]:
    """(righe, dalla_cache) passando da cache e single flight.

    `chiave` e' (tipo, testo della voce oppure product_id, zona...).
    `prepara()` restituisce (query, bind param) e viene chiamata solo se si
    va davvero al database (per il testo cerca nella copia del catalogo:
    inutile farlo quando la voce e' gia' in cache).
    """
    if len(chiave[1]) > _CACHE_MAX_TESTO:
        return _espandi(await _leggi_dal_database(*prepara())), False
    valore, dalla_cache = await _quick_cache.get_or_load(
        chiave, lambda: _leggi_dal_database(*prepara())
    )
    return _espandi(valore), dalla_cache


async def _carica_indice() -> list:
    """Legge (id, testo del prefiltro) di tutti i prodotti.

    Su una sessione sua e non su una corsia: dura qualche secondo (misurato
    ~6 s a database freddo, quasi tutto trasferimento) e non deve togliere
    una corsia alle voci. E' una sola alla volta (vedi IndiceTesti.rileggi):
    al massimo una connessione in piu' delle corsie.
    """
    async with _quick_sessions() as sessione:
        async with asyncio.timeout(_TEMPO_MASSIMO_LETTURA_S):
            esito = await sessione.execute(_INDICE_SQL, {})
        return [(r[0], r[1]) for r in esito.all()]


def _prepara_indice() -> bool:
    """True se le voci di questa richiesta possono usare _indice_prodotti.

    Non aspetta mai: se la copia va letta o riletta, la lettura parte in
    background. Finche' non c'e' (i primi secondi dopo un riavvio) le voci
    usano il LIKE, come prima; quick-warm, che l'app chiama a ogni modifica
    della lista, di solito la fa arrivare prima di "Calcola".
    """
    indice = _indice_prodotti
    if indice is None:
        return False
    if indice.da_rileggere():
        indice.rileggi(_carica_indice)
    return indice.pronto


def _lettore_diretto(db):
    """Lettura su una sessione data da chi chiama: niente cache.

    Una sessione esplicita e' una sorgente di dati esplicita (nei test un
    database finto): i suoi risultati non vanno mescolati con quelli veri.
    """
    async def leggi(_chiave: tuple, prepara) -> tuple[list, bool]:
        return (await db.execute(*prepara())).mappings().all(), False
    return leggi


def _voci_valide(body: QuickOptimizeRequest) -> list[QuickItem]:
    return [it for it in body.items if it.query and len(it.query.strip()) >= 2][:40]


def _strategia(body: QuickOptimizeRequest) -> str:
    return body.strategy if body.strategy in ("cheapest", "fewest_stores", "availability") else "cheapest"


def _contesto_zona(lat: float, lng: float, radius_m: float, prefer_stock: bool) -> tuple[dict, tuple]:
    """Cio' che vale per tutte le voci di una richiesta.

    Restituisce i bind param comuni e il pezzo di chiave di cache che ne
    deriva. Nella chiave entra tutto quello che cambia le righe: posizione e
    raggio cosi' come arrivano (decidono i negozi e le distanze), le catene
    online escluse, l'ordinamento per disponibilita' e il giorno italiano
    (il filtro sulle promo scadute cambia a mezzanotte: una voce letta ieri
    non va servita oggi).
    """
    # Catene con spesa online che non servono questa zona (es. Esselunga in
    # Sardegna): vanno escluse, altrimenti comparirebbero a centinaia di km.
    no_online = unavailable_online_chains(lat, lng)
    parametri = {
        "lat": lat, "lng": lng, "radius_m": radius_m, "min_valid_price": MIN_VALID_PRICE,
        "no_online": no_online,
        # Costante (non dipende dalla zona): QUALI punti vendita ci sono nel
        # raggio lo decide la query da lat/lng/raggio, gia' nella chiave.
        "negozi_offerte": negozi_offerte_param(),
        "prefer_stock": prefer_stock,
        **_FRESH_PARAMS,
    }
    return parametri, (lat, lng, radius_m, no_online, prefer_stock, oggi_italia())


def _parametri_testo(ql: str) -> dict:
    """Bind param del match testuale per una voce gia' ripulita e in minuscolo.

    Dipendono solo da `ql`, che e' anche la chiave di cache della voce: "Latte"
    e "latte" danno la stessa query (similarity() di pg_trgm non distingue
    maiuscole e minuscole, tutto il resto lavora gia' sul minuscolo).
    """
    return {
        "q": ql,
        "q_tsquery": " ".join(_parole_chiave(ql)) or ql,
        "q_word_re": _word_regex(ql),
        "q_start_re": _start_regex(ql),
        "q_pure_re": _pure_regex(ql),
        "q_like": _prefilter_like(ql),
        "irrelevant_re": _irrelevant_regex(ql),
        "has_irrelevant": _has_irrelevant_terms(ql),
        "required_re": _required_regex(ql),
        "has_required": _has_required_terms(ql),
        # Classe del candidato: derivato / variante / il prodotto.
        "head_prefix_re": _head_prefix_regex(ql),
        "has_head": _has_head(ql),
        "marker_re": _marker_regex(ql),
        "variant_re": _variant_regex(ql),
        "has_variant": _has_variant(ql),
    }


def _query_testo(ql: str, usa_indice: bool, solo_in_zona: bool = False) -> tuple:
    """(query, bind param) del match testuale di una voce.

    Con `usa_indice` i candidati si scremano in memoria e la query legge solo
    quegli id; altrimenti (o se la ricerca in memoria non si puo' usare) e'
    la query con il LIKE su tutti i prodotti. Il risultato e' lo stesso: la
    chiave di cache non cambia.

    `solo_in_zona` chiede la query di riserva (_QUICK_ITEM_ZONA_SQL): stessi
    parametri, risultato diverso, e quindi un'altra chiave di cache.
    """
    parametri = _parametri_testo(ql)
    if usa_indice and _indice_prodotti is not None:
        ago = parametri["q_like"].strip("%")
        ids = _indice_prodotti.cerca(ago, _INDICE_MAX_ID) if ago else None
        if ids is not None:
            sql = _QUICK_ITEM_IDS_ZONA_SQL if solo_in_zona else _QUICK_ITEM_IDS_SQL
            return sql, {**parametri, "q_ids": ids}
    return (_QUICK_ITEM_ZONA_SQL if solo_in_zona else _QUICK_ITEM_SQL), parametri


async def _leggi_voce(
    it: QuickItem, parametri: dict, chiave_zona: tuple, leggi, usa_indice: bool = False,
) -> tuple[list, str, bool]:
    """Righe di una voce: (righe, match_type, dalla_cache).

    match_type: "exact" = confronto sul product_id scelto dal client;
    "text" = match testuale (campo additivo, il frontend lo legge opzionale).
    """
    dalla_cache = True
    # Prodotto scelto dall'utente -> confronto esatto per id (se l'id e' un
    # UUID valido). Se non trova prezzi nel raggio, ricade sul match testuale.
    pid = None
    if it.product_id:
        try:
            pid = str(UUID(it.product_id))
        except (ValueError, AttributeError, TypeError):
            pid = None
    if pid:
        righe, dalla_cache = await leggi(
            ("id", pid) + chiave_zona, lambda: (_QUICK_ITEM_BY_ID_SQL, {"pid": pid, **parametri})
        )
        if righe:
            return righe, "exact", dalla_cache

    ql = it.query.strip().lower()

    def prepara(solo_in_zona: bool = False) -> tuple:
        sql, parametri_testo = _query_testo(ql, usa_indice, solo_in_zona)
        return sql, {**parametri_testo, **parametri}

    righe, testo_dalla_cache = await leggi(("testo", ql) + chiave_zona, prepara)
    dalla_cache = dalla_cache and testo_dalla_cache
    if not righe:
        # Nessuno degli 80 nomi piu' simili ha un prezzo in zona: succede con
        # le parole piu' comuni ("latte", "birra"). Si riprova scegliendo i
        # candidati solo tra i prodotti in vendita qui (vedi il punto 4 sopra
        # _quick_item_sql). Anche questo esito resta in cache, vuoto compreso.
        righe, zona_dalla_cache = await leggi(
            ("testo-zona", ql) + chiave_zona, lambda: prepara(solo_in_zona=True)
        )
        dalla_cache = dalla_cache and zona_dalla_cache
    return righe, "text", dalla_cache


async def _leggi_voci(
    items: list[QuickItem], lat: float, lng: float, radius_m: float, prefer_stock: bool,
    db: Optional[AsyncSession] = None,
) -> list[tuple[list, str, bool]]:
    """Le righe di tutte le voci, nell'ordine della lista.

    Senza `db`: tutte insieme, ognuna dalla cache o dal database (sulle
    corsie). Con `db`: una dopo l'altra su quella sessione, senza cache.
    """
    parametri, chiave_zona = _contesto_zona(lat, lng, radius_m, prefer_stock)
    if db is not None:
        leggi = _lettore_diretto(db)
        return [await _leggi_voce(it, parametri, chiave_zona, leggi) for it in items]
    usa_indice = _prepara_indice()
    return list(await asyncio.gather(
        *(_leggi_voce(it, parametri, chiave_zona, _leggi_con_cache, usa_indice) for it in items)
    ))


def _articolo(indice: int, riga: dict) -> dict:
    """Una voce del piano netto con i dati che servono per metterla nel carrello."""
    return {
        "indice": indice,
        "query": riga["query"],
        "quantity": riga["quantity"],
        "product_name": riga["product_name"],
        "product_url": riga["product_url"],
        "price": riga["price"],
        "subtotal": riga["subtotal"],
        "in_stock": riga["in_stock"],
        "matched_product_id": riga["matched_product_id"],
        "matched_barcode": riga["matched_barcode"],
        "image_url": riga["image_url"],
    }


def _aggiungi_articoli(piano_netto: dict, stores: dict[str, dict]) -> None:
    """Aggiunge `articoli` a ogni negozio dei piani `singolo` e `diviso`.

    Il piano netto dice solo QUALI voci prendere in ogni negozio (`voci`,
    indici della richiesta). I prodotti stanno in single_ranking, che pero'
    tiene un negozio per catena e puo' non contenere quello del piano: chi
    deve riempire il carrello (l'app) non avrebbe da dove prenderli.
    `articoli` ha un elemento per ogni indice di `voci`, nello stesso ordine,
    con la riga scelta per QUEL negozio.
    """
    for piano in piano_netto.values():
        for opzione in ("singolo", "diviso"):
            scelta = piano.get(opzione)
            if not scelta:
                continue
            for negozio in scelta["negozi"]:
                righe = stores[negozio["store_id"]]["_righe"]
                negozio["articoli"] = [_articolo(i, righe[i]) for i in negozio["voci"]]


@router.post("/optimize-quick")
async def optimize_quick(
    body: QuickOptimizeRequest,
    db: Annotated[Optional[AsyncSession], Depends(_nessuna_sessione)] = None,
):
    """
    Ottimizzatore STATELESS della lista (nessun login, nessuna lista salvata).
    Input: lista di voci in testo libero + posizione. Per ogni voce trova il
    prodotto piu' economico che la soddisfa in ciascun negozio vicino (o online),
    poi calcola:
      - best_single: il negozio singolo che copre piu' voci al minor costo;
      - single_ranking: i primi negozi per costo totale (trasparenza);
      - multi_store: split goloso, ogni voce dal negozio piu' economico;
      - savings: risparmio del multi rispetto al miglior singolo.
    Ogni voce porta il deep-link al prodotto (product_url) per l'acquisto 1-tap.

    In coda alla risposta: `timing_ms` (tempo del calcolo sul server) e
    `cache` = {hits, misses}: quante voci erano gia' in memoria e quante hanno
    atteso il database (vedi quick-warm).
    """
    inizio = time.perf_counter()
    items = _voci_valide(body)
    if not items:
        raise HTTPException(status_code=400, detail="Fornire almeno una voce valida")

    strategy = _strategia(body)
    prefer_stock = strategy == "availability"
    letture = await _leggi_voci(items, body.lat, body.lng, body.radius_km * 1000, prefer_stock, db)

    # stores[sid] = meta + righe per voce; per_item[i] = miglior prezzo globale
    stores: dict[str, dict] = {}
    per_item_best: list[Optional[dict]] = []
    not_found: list[str] = []

    for idx, it in enumerate(items):
        q = it.query.strip()
        qty = float(it.quantity or 1)
        rows, match_type, _dalla_cache = letture[idx]

        if not rows:
            not_found.append(q)
            per_item_best.append(None)
            continue

        # miglior riga globale per questa voce (per lo split multi-negozio).
        # Con strategia "availability" prima gli in-stock, poi il prezzo.
        def _rank(r):
            in_stock = r["in_stock"] if r["in_stock"] is not None else True
            stock_pen = 0 if in_stock else 1
            return (stock_pen, float(r["price"])) if prefer_stock else (float(r["price"]),)
        best_row = min(rows, key=_rank)
        # _rank ordina per prezzo puro: il volantino batte sempre il listino,
        # quindi lo split multi-negozio e' sistematicamente popolato da prezzi
        # volantino. Senza etichetta sembra invece il prezzo di scaffale.
        best_orig, best_orig_label = _origine_riga(best_row)
        per_item_best.append({
            "query": q, "quantity": qty,
            "origine": best_orig,
            "origine_label": best_orig_label,
            "price": float(best_row["price"]),
            "price_per_unit": float(best_row["price_per_unit"]) if best_row["price_per_unit"] is not None else None,
            "subtotal": round(float(best_row["price"]) * qty, 2),
            "store_id": best_row["store_id"],
            "chain_name": best_row["chain_name"],
            "chain_slug": best_row["chain_slug"],
            "store_name": best_row["store_name"],
            "shop_url": best_row["shop_url"],
            "has_delivery": best_row["has_delivery"],
            "has_click_collect": best_row["has_click_collect"],
            "product_url": best_row["product_url"],
            "product_name": best_row["product_name"],
            "in_stock": best_row["in_stock"],
            "match_type": match_type,
            "matched_product_id": best_row["product_id"],
            # Codice a barre del prodotto scelto (products.barcode, cosi'
            # com'e'; None se manca): serve all'app per ritrovare lo stesso
            # prodotto sul sito di una catena. Campo aggiunto, opzionale.
            "matched_barcode": best_row.get("barcode"),
            "matched_product_name": best_row["product_name"],
        })

        for r in rows:
            sid = r["store_id"]
            st = stores.setdefault(sid, {
                "store_id": sid,
                "store_name": r["store_name"],
                "chain_name": r["chain_name"],
                "chain_slug": r["chain_slug"],
                "shop_url": r["shop_url"],
                "has_delivery": r["has_delivery"],
                "has_click_collect": r["has_click_collect"],
                "is_online": r["is_online"],
                "distance_km": float(r["distance_km"]) if r["distance_km"] is not None else None,
                "total": 0.0,
                "covered": 0,
                "items": [],
                # Subtotale per indice di voce: serve al piano "1+1" e non
                # va nella risposta (le chiavi int diventerebbero stringhe).
                "_prezzi": {},
                # Riga scelta per indice di voce: serve a dare gli `articoli`
                # ai negozi del piano netto (vedi _aggiungi_articoli).
                "_righe": {},
                "_solo_consegna": r["external_id"] in SOLO_CONSEGNA,
                # Chiave di servizio: il TOTALE del negozio e' la somma di
                # prezzi di origine diversa, e va dichiarato a livello di
                # negozio, non solo di riga. Chiusa in "avviso" piu' sotto.
                "_origini": set(),
            })
            orig, orig_label = _origine_riga(r)
            sub = round(float(r["price"]) * qty, 2)
            voce_negozio = {
                "query": q, "quantity": qty,
                "origine": orig,
                "origine_label": orig_label,
                "price": float(r["price"]), "subtotal": sub,
                "price_per_unit": float(r["price_per_unit"]) if r["price_per_unit"] is not None else None,
                "product_name": r["product_name"],
                "product_url": r["product_url"],
                "image_url": r["image_url"],
                "in_stock": r["in_stock"],
                "match_type": match_type,
                "matched_product_id": r["product_id"],
                "matched_barcode": r.get("barcode"),
                "matched_product_name": r["product_name"],
            }
            st["total"] = round(st["total"] + sub, 2)
            st["covered"] += 1
            st["_prezzi"][idx] = sub
            st["_righe"][idx] = voce_negozio
            st["_origini"].add(orig)
            st["items"].append(voce_negozio)

    # Piano "1+1" con costi veri, per ritiro e per consegna: e' solo calcolo
    # sui prezzi gia' letti, cosi' la pagina cambia modalita' senza richiamare
    # il backend.
    voci = [it.query.strip() for it in items]
    negozi_piano = [
        {
            "store_id": s["store_id"], "store_name": s["store_name"],
            "chain_name": s["chain_name"], "chain_slug": s["chain_slug"],
            "is_online": s["is_online"], "distance_km": s["distance_km"],
            "solo_consegna": s["_solo_consegna"],
            "prezzi": s["_prezzi"],
        }
        for s in stores.values()
    ]
    piano_netto = {
        modalita: calcola_piano(
            negozi_piano, voci,
            modalita_online=modalita,
            # "Meno negozi" vuol dire un negozio solo, anche nel piano netto.
            max_negozi=1 if strategy == "fewest_stores" else body.max_negozi,
            soglia_eur=body.soglia_eur,
            soglia_pct=body.soglia_pct,
        )
        for modalita in MODALITA_ONLINE
    }
    _aggiungi_articoli(piano_netto, stores)

    # `_origini`, `_prezzi` e `_righe` sono campi di servizio (un set e due
    # dict con chiavi intere): si chiudono qui, prima della risposta JSON.
    for s in stores.values():
        s.pop("_prezzi")
        s.pop("_righe")
        s.pop("_solo_consegna")
        s["avviso"] = avviso_origini(list(s.pop("_origini")))

    n_items = len(items)
    n_findable = sum(1 for b in per_item_best if b is not None)

    # Ranking single-store: prima chi copre piu' voci, poi chi costa meno.
    ranking = sorted(stores.values(), key=lambda s: (-s["covered"], s["total"]))
    best_single = ranking[0] if ranking else None

    # Il confronto e' utile se mostra CATENE diverse: con catene molto capillari
    # (es. Famila, decine di negozi) i primi 5 erano tutti lo stesso marchio,
    # nascondendo le alternative reali. Teniamo il miglior negozio per catena.
    by_chain: dict[str, dict] = {}
    for s in ranking:
        by_chain.setdefault(s["chain_slug"] or s["store_id"], s)
    chain_ranking = list(by_chain.values())

    # Split multi-negozio (goloso, per voce piu' economica)
    multi_by_store: dict[str, dict] = {}
    multi_total = 0.0
    for b in per_item_best:
        if not b:
            continue
        sid = b["store_id"]
        ms = multi_by_store.setdefault(sid, {
            "store_id": sid, "store_name": b["store_name"],
            "chain_name": b["chain_name"], "chain_slug": b["chain_slug"],
            "shop_url": b["shop_url"], "has_delivery": b["has_delivery"],
            "has_click_collect": b["has_click_collect"],
            "subtotal": 0.0, "items": [],
        })
        ms["subtotal"] = round(ms["subtotal"] + b["subtotal"], 2)
        multi_total = round(multi_total + b["subtotal"], 2)
        ms["items"].append(b)

    for ms in multi_by_store.values():
        ms["avviso"] = avviso_origini([i["origine"] for i in ms["items"]])

    # Risparmio: confronto solo se il singolo migliore copre tutte le voci trovabili.
    savings = 0.0
    if best_single and best_single["covered"] == n_findable and n_findable > 0:
        savings = round(best_single["total"] - multi_total, 2)

    # Numero di voci "disponibili" (in stock) nel piano multi-negozio: informa
    # l'utente sull'esito reale della strategia "availability".
    in_stock_count = sum(
        1 for b in per_item_best if b and (b["in_stock"] is None or b["in_stock"])
    )

    # Piano consigliato in base alla strategia: "single" (meno negozi) o
    # "multi" (prezzo più basso / disponibilità, che sfruttano lo split).
    recommended = "single" if strategy == "fewest_stores" else "multi"

    # L'avviso top-level annota UN confronto preciso: best_single contro il
    # piano multi-negozio (e' da quei due totali che nasce savings_vs_single).
    # Prima era calcolato sulle origini di TUTTE le righe candidate di TUTTI i
    # negozi: un insieme che contiene sempre sia online sia negozio, quindi
    # l'avviso scattava anche quando i due totali confrontati erano entrambi
    # online e perfettamente confrontabili.
    origini_confronto: list[str] = []
    if best_single:
        origini_confronto += [i["origine"] for i in best_single["items"]]
    origini_confronto += [b["origine"] for b in per_item_best if b]

    hits = sum(1 for _rows, _match, dalla_cache in letture if dalla_cache)
    timing_ms = int(round((time.perf_counter() - inizio) * 1000))
    logger.debug(
        "optimize-quick: %d voci, %d da cache, %d dal database, %d ms",
        n_items, hits, n_items - hits, timing_ms,
    )

    return {
        "n_items": n_items,
        "n_findable": n_findable,
        "strategy": strategy,
        "recommended_plan": recommended,
        "in_stock_count": in_stock_count,
        # savings_vs_single e' una differenza fra due totali di natura diversa
        # presentata come risparmio: un totale e-commerce contro un totale
        # costruito con offerte volantino. Se le origini si mescolano va detto
        # qui, accanto al numero, non solo riga per riga.
        "avviso": avviso_origini(origini_confronto),
        "best_single": best_single,
        # Tutte le catene disponibili (sono una decina): il confronto completo e'
        # piu' utile, e soprattutto non taglia fuori catene che coprono poche
        # voci ma servono comunque all'utente (es. per l'auto-carrello).
        "single_ranking": chain_ranking[:12],
        "multi_store": {
            "total": multi_total,
            "stores": sorted(multi_by_store.values(), key=lambda s: -s["subtotal"]),
            "savings_vs_single": savings if savings > 0 else 0.0,
        },
        "not_found": not_found,
        # Confronto onesto: minimi d'ordine e costi di ritiro/consegna
        # inclusi, un negozio in piu' solo se il risparmio netto lo giustifica.
        # Chiavi: "ritiro" e "consegna" (modalita' dei negozi online). Ogni
        # negozio dei piani porta `articoli`: i prodotti da mettere nel carrello.
        "piano_netto": piano_netto,
        # Tempo del calcolo sul server e voci servite dalla memoria (hits)
        # o lette dal database (misses).
        "timing_ms": timing_ms,
        "cache": {"hits": hits, "misses": n_items - hits},
    }


async def _scalda(items: list[QuickItem], lat: float, lng: float, radius_m: float, prefer_stock: bool) -> None:
    """Porta in cache le voci. Non solleva mai: nessuno ne aspetta l'esito."""
    try:
        parametri, chiave_zona = _contesto_zona(lat, lng, radius_m, prefer_stock)
        usa_indice = _prepara_indice()
        esiti = await asyncio.gather(
            *(_leggi_voce(it, parametri, chiave_zona, _leggi_con_cache, usa_indice) for it in items),
            return_exceptions=True,
        )
        errori = [e for e in esiti if isinstance(e, BaseException)]
        if errori:
            logger.warning(
                "quick-warm: %d voci su %d non lette (%s)",
                len(errori), len(items), type(errori[0]).__name__,
            )
    except Exception as exc:
        logger.warning("quick-warm: scaldatura fallita (%s)", type(exc).__name__)


@router.post("/quick-warm", status_code=202)
async def quick_warm(body: QuickOptimizeRequest):
    """
    Scalda la cache di optimize-quick: stesso corpo, risposta immediata.

    L'app lo chiama a ogni modifica della lista, cosi' quando l'utente preme
    "Calcola" i prezzi delle voci sono gia' in memoria. Risponde subito
    202 {"accepted": <numero di voci>} e legge in background solo le voci che
    non sono gia' in cache o in lettura. Nessuna identita', nessun salvataggio,
    nessun effetto visibile: chiamarlo due volte e' come chiamarlo una.
    """
    items = _voci_valide(body)
    # Database gia' indietro: non si accoda altro. Per l'app non cambia nulla,
    # "Calcola" leggera' quello che manca.
    if not items or _quick_cache.in_volo >= _MAX_IN_VOLO_PER_SCALDARE:
        return {"accepted": 0}
    task = asyncio.create_task(_scalda(
        items, body.lat, body.lng, body.radius_km * 1000, _strategia(body) == "availability",
    ))
    _scaldature.add(task)
    task.add_done_callback(_scaldature.discard)
    return {"accepted": len(items)}


@router.post("/{list_id}/optimize", dependencies=[Depends(block_personal_features)])
async def optimize_list(list_id: str, body: OptimizeRequest, db: AsyncSession = Depends(get_db)):
    """
    Algoritmo di ottimizzazione:
    1. Recupera tutti gli item della lista con product_id
    2. Per ogni prodotto trova i prezzi nei negozi nel raggio
    3. Calcola la soluzione a singolo negozio (totale piÃƒÆ’Ã†â€™Ãƒâ€šÃ‚Â¹ basso)
    4. Calcola la soluzione multi-negozio (max_stores) se conviene
    5. Restituisce entrambe le opzioni con i totali

    Ogni voce porta `origine` e `origine_label` (core/price_origin) e ogni
    piano porta `avviso`, valorizzato solo quando i prezzi confrontati sono di
    natura diversa: i totali di questo endpoint vengono persistiti in
    shopping_lists.optimization_result e riletti dal digest settimanale, quindi
    un numero senza provenienza sopravvive alla richiesta che l'ha prodotto.
    """
    items_res = await db.execute(
        text("SELECT * FROM list_items WHERE list_id = :lid AND product_id IS NOT NULL"),
        {"lid": list_id},
    )
    items = items_res.mappings().all()

    if not items:
        raise HTTPException(status_code=400, detail="Nessun prodotto con ID nella lista")

    # Aggrega i duplicati per product_id (stessa voce ripetuta: le quantita'
    # si sommano); tutti i conteggi a valle usano i prodotti DISTINTI.
    quantities: dict[str, float] = {}
    for i in items:
        pid = str(i["product_id"])
        quantities[pid] = quantities.get(pid, 0.0) + float(i["quantity"])
    product_ids = list(quantities.keys())

    # Prezzi per ogni prodotto nei negozi vicini. Igiene dati: esclusi i
    # prezzi in quarantena e quelli stantii per la loro catena.
    opt_params: dict = {
        "pids": product_ids,
        "lat": body.lat,
        "lng": body.lng,
        "radius_m": body.radius_km * 1000,
        "min_valid_price": MIN_VALID_PRICE,
    }
    fresh_opt = fresh_price_sql(opt_params, price_alias="p", chain_alias="c")
    prices_res = await db.execute(
        text(f"""
            SELECT
                p.product_id::text, p.price, p.price_per_unit,
                -- Provenienza per RIGA, come in optimize-quick: senza questi
                -- campi single_store.total e savings_vs_single (che vengono
                -- anche PERSISTITI in shopping_lists.optimization_result)
                -- sommano prezzi di natura diversa senza dirlo.
                p.source, p.promo_expires, p.original_price,
                NULLIF(TRIM(p.promo_label), '') AS promo_label,
                s.id::text AS store_id, s.name AS store_name,
                c.name AS chain_name, c.slug AS chain_slug,
                c.shop_url, s.has_delivery, s.has_click_collect,
                ROUND(ST_Distance(
                    s.coordinates::geography,
                    ST_Point(:lng, :lat)::geography
                )::numeric / 1000, 2) AS distance_km
            FROM prices p
            JOIN stores s ON p.store_id = s.id
            JOIN chains c ON s.chain_id = c.id
            WHERE p.product_id = ANY(CAST(:pids AS uuid[]))
              AND p.is_current = TRUE
              AND NOT p.quarantined
              AND p.price >= :min_valid_price
              AND {fresh_opt}
              AND s.is_active  = TRUE
              -- Come in _QUICK_ITEM_SQL: una promo scaduta non puo' vincere
              -- il piano solo perche' e' il prezzo piu' basso rimasto in DB.
              AND (
                    p.promo_expires IS NULL
                    OR p.promo_expires >= (now() AT TIME ZONE 'Europe/Rome')::date
                  )
              AND ST_DWithin(
                    s.coordinates::geography,
                    ST_Point(:lng, :lat)::geography,
                    :radius_m
                  )
            ORDER BY p.price
        """),
        opt_params,
    )
    all_prices = prices_res.mappings().all()

    # Indicizza: product_id ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚Â ÃƒÂ¢Ã¢â€šÂ¬Ã¢â€žÂ¢ lista prezzi (giÃƒÆ’Ã†â€™Ãƒâ€šÃ‚Â  ordinata per prezzo asc)
    by_product: dict[str, list] = {}
    for row in all_prices:
        pid = row["product_id"]
        by_product.setdefault(pid, []).append(dict(row))

    # ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ Opzione 1: singolo negozio ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬
    # Per ogni negozio calcola il totale sommando il miglior prezzo disponibile
    store_totals: dict[str, dict] = {}
    for pid, price_rows in by_product.items():
        qty = quantities.get(pid, 1)
        for row in price_rows:
            sid = row["store_id"]
            store_totals.setdefault(sid, {
                "store_id": sid,
                "store_name": row["store_name"],
                "chain_name": row["chain_name"],
                "chain_slug": row["chain_slug"],
                "shop_url": row["shop_url"],
                "has_delivery": row["has_delivery"],
                "has_click_collect": row["has_click_collect"],
                "distance_km": row["distance_km"],
                "total": 0.0,
                "covered_products": 0,
                "items": [],
            })
            entry = store_totals[sid]
            # aggiunge solo se non ancora assegnato per questo prodotto
            already = next((x for x in entry["items"] if x["product_id"] == pid), None)
            if not already:
                orig, orig_label = _origine_riga(row)
                entry["total"] += float(row["price"]) * qty
                entry["covered_products"] += 1
                entry["items"].append({
                    "product_id": pid,
                    "price": float(row["price"]),
                    "price_per_unit": float(row["price_per_unit"]) if row["price_per_unit"] is not None else None,
                    "quantity": qty,
                    "subtotal": float(row["price"]) * qty,
                    "origine": orig,
                    "origine_label": orig_label,
                    # gli item di /optimize hanno sempre un product_id reale
                    "match_type": "exact",
                })

    n_products = len(product_ids)
    # solo negozi che coprono tutti i prodotti
    complete_stores = [
        s for s in store_totals.values() if s["covered_products"] == n_products
    ]
    best_single = min(complete_stores, key=lambda x: x["total"]) if complete_stores else None

    # ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ Opzione 2: multi-negozio greedy ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚ÂÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬
    # Assegna ogni prodotto al negozio piÃƒÆ’Ã†â€™Ãƒâ€šÃ‚Â¹ economico (indipendentemente)
    best_per_product = {}
    for pid, price_rows in by_product.items():
        if price_rows:
            best_per_product[pid] = price_rows[0]  # giÃƒÆ’Ã†â€™Ãƒâ€šÃ‚Â  sorted ASC

    multi_store_assignment: dict[str, dict] = {}
    multi_total = 0.0
    for pid, row in best_per_product.items():
        qty = quantities.get(pid, 1)
        sid = row["store_id"]
        multi_store_assignment.setdefault(sid, {
            "store_id": sid,
            "store_name": row["store_name"],
            "chain_name": row["chain_name"],
            "shop_url": row["shop_url"],
            "has_delivery": row["has_delivery"],
            "distance_km": row["distance_km"],
            "subtotal": 0.0,
            "items": [],
        })
        subtotal = float(row["price"]) * qty
        orig, orig_label = _origine_riga(row)
        multi_total += subtotal
        multi_store_assignment[sid]["subtotal"] += subtotal
        multi_store_assignment[sid]["items"].append({
            "product_id": pid,
            "price": float(row["price"]),
            "price_per_unit": float(row["price_per_unit"]) if row["price_per_unit"] is not None else None,
            "quantity": qty,
            "subtotal": subtotal,
            "origine": orig,
            "origine_label": orig_label,
            "match_type": "exact",
        })

    # L'avviso annota IL confronto che l'endpoint pubblica: single_store contro
    # il piano multi-negozio, perche' e' da quei due totali che nasce
    # savings_vs_single. Calcolato sulle sole righe di quei due piani, non su
    # tutte le righe candidate: un avviso attaccato a tutto non si legge piu'.
    origini_confronto: list[str] = []
    if best_single:
        origini_single = [
            i["origine"] for i in best_single["items"] if i.get("origine")
        ]
        best_single["avviso"] = avviso_origini(origini_single)
        origini_confronto += origini_single
    for ms in multi_store_assignment.values():
        ms["avviso"] = avviso_origini(
            [i["origine"] for i in ms["items"] if i.get("origine")]
        )
        origini_confronto += [
            i["origine"] for i in ms["items"] if i.get("origine")
        ]

    result = {
        "single_store": best_single,
        "multi_store": {
            "total": round(multi_total, 2),
            "stores": list(multi_store_assignment.values()),
            "savings_vs_single": round(
                (best_single["total"] - multi_total) if best_single else 0, 2
            ),
        },
        "avviso": avviso_origini(origini_confronto),
        "products_without_prices": [
            pid for pid in product_ids if pid not in by_product
        ],
    }

    # Salva risultato nella lista (colonna JSONB ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã‚Â ÃƒÂ¢Ã¢â€šÂ¬Ã¢â€žÂ¢ JSON valido, non str(dict))
    await db.execute(
        text("UPDATE shopping_lists SET optimization_result = CAST(:res AS jsonb) WHERE id = :lid"),
        {"res": json.dumps(result, default=str), "lid": list_id},
    )
    await db.commit()
    return result
