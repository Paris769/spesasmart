"""Interprete del testo di uno scontrino italiano ("documento commerciale di
vendita o prestazione") letto dall'OCR del telefono.

Funzione pura: nessun database, nessuna rete, nessun modello linguistico. Riceve
le righe nell'ordine di lettura e restituisce quello che ha capito con regole
deterministiche. Quello che non si legge resta `None`: qui non si inventa
nulla, e nessun testo strano deve far partire un'eccezione verso il client.

Come lavora, in due passaggi:

1. ogni riga viene letta da sola (`_analizza_riga`): importo a fine riga, data,
   parole chiave (totale, pagamenti, sconti...), righe di quantita';
2. le righe vengono messe insieme (`_Assemblatore`): si individua la zona degli
   articoli (dopo "DOCUMENTO COMMERCIALE", prima del totale), si riuniscono le
   righe spezzate dall'OCR (nome su una riga, prezzo sulla successiva), si
   attaccano quantita' e sconti all'articolo giusto.

Convenzioni dell'uscita (vedi docs/APP_MOBILE_CONTRATTI.md, 5.3):
- `unit_price` e' il prezzo unitario STAMPATO (al pezzo, o al kg per i
  prodotti a peso), prima dello sconto di riga;
- `total_price` e' gia' al netto dello sconto: unit_price * quantity - discount
  (a meno dell'arrotondamento al centesimo dei prodotti a peso);
- gli importi interni sono in centesimi interi, cosi' le somme sono esatte.

Ogni articolo porta due campi in piu' rispetto al contratto, a uso di chi
chiama: `kind` ("product", "bag", "deposit", "generic") per non cercare nel
catalogo sacchetti, cauzioni e righe di reparto, e `barcode` quando sulla riga
c'e' un codice EAN.

Il parser e' tarato su scontrini sintetici: i formati veri delle catene vanno
verificati con foto reali (vedi i test, che documentano ogni regola).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Optional

PARSER_VERSION = "1"

# Limiti di sicurezza del parser (l'endpoint li fa rispettare con un 422; qui
# valgono comunque, perche' la funzione puo' essere chiamata anche da altrove).
MAX_RIGHE = 400
MAX_CARATTERI_RIGA = 200

# Somma degli articoli e totale possono differire di pochi centesimi
# (arrotondamento del contante, prodotti a peso).
TOLLERANZA_TOTALE_CENT = 5
# Una data piu' vecchia di cosi', o nel futuro, e' quasi certamente letta male.
ANNO_MINIMO = 2015

# ── Tipi di riga (primo passaggio) ──────────────────────────────────────────
_VUOTA = "vuota"
_MARCATORE = "marcatore"      # "DOCUMENTO COMMERCIALE", intestazione delle colonne
_DATA = "data"
_TOTALE = "totale"
_SUBTOTALE = "subtotale"
_IGNORA = "ignora"            # pagamenti, IVA, tessere, numero documento...
_CONTEGGIO = "conteggio"      # "N.PEZZI 2"
_QTA = "quantita"             # "2 x 1,29", "0,456 kg x 3,98 €/kg"
_IMPORTO = "importo"          # riga che finisce con un importo
_CODICE = "codice"            # riga con il solo codice a barre dell'articolo sopra
_TESTO = "testo"              # testo senza importo


# ═════════════════════════════════════════════════════════════════════════════
# Pulizia del testo
# ═════════════════════════════════════════════════════════════════════════════

# Caratteri di controllo, segni invisibili e surrogati isolati: questi ultimi
# non si possono nemmeno scrivere in JSON, quindi vanno tolti qui. Tutti scritti
# come sequenze di escape: nel sorgente non deve esserci nessun carattere invisibile.
_RE_CONTROLLO = re.compile("[\x00-\x08\x0e-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060\ufeff\ud800-\udfff]")
_RE_SPAZIO_STRANO = re.compile("[\t\x0b\x0c\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]")
_RE_ALFANUM = re.compile(r"[A-Z0-9]")

# Segni tipografici riportati al carattere semplice che l'OCR intendeva.
_SIMBOLI = {
    **dict.fromkeys("\u00d7\u2715\u2716\u2a2f", "X"),                      # per: segni di moltiplicazione
    **dict.fromkeys("\u2013\u2014\u2212\u2010\u2011\u2012\ufe63", "-"),    # trattini e segno meno
    **dict.fromkeys("\u2019\u2018`\u00b4\u2032", "'"),                    # apostrofi e accenti staccati
    **dict.fromkeys("\u201c\u201d\u201e", '"'),                              # virgolette
    "\u00b7": ".", "\u2219": ".", "\u2022": "*", "\u201a": ",",
}

# Lettere che l'OCR scambia con le cifre (testo gia' in maiuscolo).
_CONFONDIBILI = "OQIL|!SZB"
_DA_CONFONDIBILI = str.maketrans(_CONFONDIBILI, "001111528")
# Il contrario, per le parole chiave: "T0TALE" -> "TOTALE".
_DA_CIFRE = str.maketrans("0158", "OISB")


def _pulisci_riga(pezzo: str) -> str:
    pezzo = pezzo[: MAX_CARATTERI_RIGA * 4]
    pezzo = unicodedata.normalize("NFKC", pezzo)
    pezzo = _RE_SPAZIO_STRANO.sub(" ", pezzo)
    pezzo = _RE_CONTROLLO.sub("", pezzo)
    return pezzo.strip()[:MAX_CARATTERI_RIGA]


def _prepara(lines: Any) -> tuple[list[str], bool]:
    """Righe ripulite e limitate. Il secondo valore dice se il testo e' stato tagliato."""
    if lines is None:
        return [], False
    if isinstance(lines, str):
        lines = [lines]
    try:
        elementi = iter(lines)
    except TypeError:
        return [], False
    limite_testo = MAX_RIGHE * (MAX_CARATTERI_RIGA + 2) * 4
    righe: list[str] = []
    for elemento in elementi:
        if not isinstance(elemento, str):
            continue
        # Un elemento puo' contenere piu' righe (testo unico incollato).
        for pezzo in elemento[:limite_testo].splitlines() or [""]:
            if len(righe) >= MAX_RIGHE:
                return righe, True
            righe.append(_pulisci_riga(pezzo))
    return righe, False


# "T O T A L E   E U R O   2 3 , 4 0": i caratteri a doppia larghezza escono
# dall'OCR separati da spazi. Si ricompattano le sequenze di almeno quattro
# caratteri singoli.
_RE_SPAZIATO = re.compile(r"(?:(?<=\s)|^)(?:\S ){3,}\S(?=\s|$)")


def _ricompatta(testo: str) -> str:
    return _RE_SPAZIATO.sub(lambda m: m.group().replace(" ", ""), testo)


def _allinea(testo: str) -> str:
    """
    Maiuscole senza accenti, UN carattere per ogni carattere di `testo`: cosi'
    le posizioni trovate dalle espressioni regolari valgono anche sul testo
    originale, da cui si ritaglia il nome dell'articolo.
    """
    if testo.isascii():
        return testo.upper().replace("`", "'")
    out: list[str] = []
    for ch in testo:
        if ch in _SIMBOLI:
            out.append(_SIMBOLI[ch])
        elif ord(ch) < 128:
            out.append(ch.upper())
        else:
            base = "".join(
                c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.combining(c)
            )
            su = (base or ch).upper()
            out.append(su[0] if su else " ")
    return "".join(out)


_RE_PAROLA = re.compile(r"[A-Z0-9%€]+")


def _chiave(norm: str) -> str:
    """
    Forma per le parole chiave: solo lettere e cifre separate da uno spazio,
    con le cifre finite dentro una parola riportate a lettere ("C0NTANTE").
    """
    parole = _RE_PAROLA.findall(norm)
    for i, tok in enumerate(parole):
        if tok.isalpha() or tok.isdigit():
            continue
        lettere = sum(1 for c in tok if "A" <= c <= "Z")
        cifre = sum(1 for c in tok if "0" <= c <= "9")
        if cifre and lettere >= 2 and lettere > cifre:
            parole[i] = tok.translate(_DA_CIFRE)
    return " ".join(parole)


_RE_TOKEN_NUMERICO = re.compile(r"(?<!\S)[0-9OQIL|!SZB.,:/\-%€]+(?!\S)")
# Una lettera confondibile accanto a una cifra o a un separatore: senza, niente da riparare.
_RE_CONFONDIBILE_VICINO = re.compile(r"[0-9.,:/\-][OQIL|!SZB]|[OQIL|!SZB][0-9.,:/\-]")


def _ripara_cifre(norm: str) -> str:
    """
    Corregge O/0, I/l/1, S/5, Z/2, B/8 nei pezzi che sono chiaramente numeri
    ("O,456", "28-11-2O26"). La lunghezza non cambia. Si usa solo dove ci si
    aspetta un numero (quantita', date): mai sui nomi dei prodotti.
    """
    if not _RE_CONFONDIBILE_VICINO.search(norm):
        return norm

    def ripara(m: re.Match) -> str:
        tok = m.group()
        if not any(c in ".,:/-" for c in tok):
            return tok
        cifre = sum(1 for c in tok if "0" <= c <= "9")
        lettere = sum(1 for c in tok if c in _CONFONDIBILI)
        if not lettere or cifre < lettere:
            return tok
        return tok.translate(_DA_CONFONDIBILI)

    return _RE_TOKEN_NUMERICO.sub(ripara, norm)


def _euro(cent: int) -> float:
    return round(cent / 100, 2)


def _formato(cent: int) -> str:
    return f"{cent / 100:.2f}".replace(".", ",")


# ═════════════════════════════════════════════════════════════════════════════
# Importi
# ═════════════════════════════════════════════════════════════════════════════

_VALUTA = r"(?:€|EURO|EUR)"
# Prima dell'importo la parola deve essere staccata: "MONSIEUR 1,29" non e' "EUR".
_VALUTA_PRIMA = r"(?:€|(?<![A-Z])EURO|(?<![A-Z])EUR)"
_PERC_IVA = r"\d{1,2}(?:[.,]\d{1,2})?\s?%"
# Codici IVA dopo il prezzo: lettera di reparto oppure natura ("VI" = ventilazione).
_COD_IVA = r"(?:VI|EE|NS|NI|ES|RM|AL|N[1-7]|[A-F])"
_CODA = rf"(?:\s*[*#])?(?:\s*(?:IVA\s*)?{_PERC_IVA}|\s*\*?{_COD_IVA}\*?)?(?:\s*[*#])?"
_MENO_PRIMA = r"(?P<meno1>(?:(?<=\s)|^)-\s?)?"
_DOPO_IMPORTO = rf"(?P<val2>\s?{_VALUTA})?(?P<meno2>\s?-)?(?P<esse>\s?S)?(?P<coda>{_CODA})\s*$"

# "1,29"  "1.29"  "1 ,29"  "€ 1,29"  "1,29 A"  "-0,50"  "0,50-"  "0,50 S"
_RE_IMP = re.compile(
    rf"{_MENO_PRIMA}(?P<val1>{_VALUTA_PRIMA}\s?)?"
    rf"(?<![0-9.,])(?P<int>\d{{1,4}})\s?[.,]\s?(?P<dec>\d{{2}})(?![0-9])"
    rf"{_DOPO_IMPORTO}"
)
# Cifre lette come lettere: "O,99"  "l,29"  "1,2S"  "1O,5O"
_RE_IMP_CONF = re.compile(
    rf"(?:(?<=\s)|^)(?P<meno1>-\s?)?(?P<val1>{_VALUTA_PRIMA}\s?)?"
    rf"(?P<int>[0-9{_CONFONDIBILI}]{{1,3}})[.,](?P<dec>[0-9{_CONFONDIBILI}]{{2}})(?![0-9A-Z])"
    rf"(?P<val2>\s?{_VALUTA})?(?P<meno2>\s?-)?(?P<coda>{_CODA})\s*$"
)
# Separatore diventato uno spazio: "1 29"
_RE_IMP_SPAZIO = re.compile(
    rf"(?:(?<=\s)|^)(?P<meno1>-\s?)?(?P<val1>{_VALUTA_PRIMA}\s?)?"
    rf"(?P<int>\d{{1,3}}) (?P<dec>\d{{2}})(?![0-9])"
    rf"(?P<val2>\s?{_VALUTA})?(?P<meno2>\s?-)?(?P<coda>{_CODA})\s*$"
)
# Separatore sparito: "129 A". Accettato solo se qualcosa lo conferma.
_RE_IMP_CENT = re.compile(
    rf"(?:(?<=\s)|^)(?P<meno1>-\s?)?(?P<val1>{_VALUTA_PRIMA}\s?)?"
    rf"(?P<cent>\d{{3,6}})"
    rf"(?P<val2>\s?{_VALUTA})?(?P<meno2>\s?-)?(?P<coda>{_CODA})\s*$"
)
# In coda alla riga l'OCR lascia spesso un segno che non c'entra.
_SPORCO_IN_CODA = " .:;|_~`'\"=,"
# Davanti all'importo, attaccate, O/I/L sono quasi sempre 0 e 1 ("I2,99").
_PREFISSO_CIFRA = "OQIL|!"
_FINESTRA_IMPORTO = 56


@dataclass
class _Importo:
    cent: int
    inizio: int               # dove comincia l'importo dentro la riga
    negativo: bool = False
    esse: bool = False        # "0,50 S": segno di sconto dopo l'importo
    debole: bool = False      # separatore assente o diventato spazio
    incollato: bool = False   # attaccato al testo che lo precede ("6X1,50")


def _trova_importo(norm: str, permissivo: bool = False) -> Optional[_Importo]:
    """
    Importo a fine riga, con eventuale codice o aliquota IVA dopo. `permissivo`
    accetta anche "2340" per 23,40 (righe del totale, dove un importo c'e' di
    sicuro).
    """
    s = norm.rstrip(_SPORCO_IN_CODA)
    if not s:
        return None
    # Segno, valuta, importo e coda IVA stanno in una cinquantina di caratteri:
    # si cerca solo li' (le espressioni vedono comunque cosa c'e' prima).
    da = max(0, len(s) - _FINESTRA_IMPORTO)

    m = _RE_IMP.search(s, da)
    if m:
        intero, inizio = m.group("int"), m.start()
        if not m.group("meno1") and not m.group("val1"):
            j = inizio
            while j > 0 and inizio - j < 2 and s[j - 1] in _PREFISSO_CIFRA:
                j -= 1
            if j < inizio and (j == 0 or s[j - 1].isspace()) and len(intero) + inizio - j <= 4:
                intero = s[j:inizio].translate(_DA_CONFONDIBILI) + intero
                inizio = j
        return _Importo(
            cent=int(intero) * 100 + int(m.group("dec")),
            inizio=inizio,
            negativo=bool(m.group("meno1") or m.group("meno2")),
            esse=bool(m.group("esse")),
            incollato=inizio > 0 and not s[inizio - 1].isspace(),
        )

    m = _RE_IMP_CONF.search(s, da)
    if m:
        grezzo = m.group("int") + m.group("dec")
        if any(c.isdigit() for c in grezzo):
            numero = grezzo.translate(_DA_CONFONDIBILI)
            return _Importo(
                cent=int(numero[:-2]) * 100 + int(numero[-2:]),
                inizio=m.start(),
                negativo=bool(m.group("meno1") or m.group("meno2")),
            )

    m = _RE_IMP_SPAZIO.search(s, da)
    if m:
        return _Importo(
            cent=int(m.group("int")) * 100 + int(m.group("dec")),
            inizio=m.start(),
            negativo=bool(m.group("meno1") or m.group("meno2")),
            debole=True,
        )

    m = _RE_IMP_CENT.search(s, da)
    if m:
        confermato = (
            permissivo
            or bool(m.group("val1") or m.group("val2"))
            or bool(m.group("coda").strip(" *#"))
            or s[: m.start()].rstrip().endswith("%")
        )
        if confermato:
            return _Importo(
                cent=int(m.group("cent")),
                inizio=m.start(),
                negativo=bool(m.group("meno1") or m.group("meno2")),
                debole=True,
            )
    return None


# ── Colonna IVA rimasta in fondo al nome ────────────────────────────────────
_ALIQUOTE = {"4", "5", "10", "22"}
# Non preceduta da cifre: "SUCCO 100%" e "LATTE 1,5%" non sono aliquote.
_RE_IVA_PERC_FINE = re.compile(r"(?<![0-9.,])(?P<i>\d{1,2})(?P<d>[.,][0-9OQ]{1,2})?\s?%\*?\s*$")
# Con le cifre lette come lettere ("4,OO%", "IO%") solo se il numero e' staccato dal nome.
_RE_IVA_PERC_CONF = re.compile(r"(?:(?<=\s)|^)(?P<i>[0-9OQIL]{1,2})(?P<d>[.,][0-9OQ]{1,2})?\s?%\*?\s*$")
# Lettera di reparto o natura IVA ("VI" = ventilazione). Senza "N1".."N7":
# "SPAGHETTI N5" e' un formato di pasta, non una natura IVA.
_COD_COLONNA = r"(?:VI|EE|NS|NI|ES|RM|AL|[A-F])"
# Codice sicuro: staccato dal nome da una colonna vuota, o segnato con l'asterisco.
_RE_IVA_COD_FINE = re.compile(
    rf"\s{{2,}}\*?{_COD_COLONNA}\*?\s*$|\s\*{_COD_COLONNA}\s*$|\s{_COD_COLONNA}\*\s*$|^\s*\*?{_COD_COLONNA}\*?\s*$"
)
# Codice possibile: "TONNO AL" puo' essere un nome. Si toglie solo se la stessa
# colonna si ripete su quasi tutte le righe dello scontrino (vedi _colonna_iva).
_RE_COD_IN_CODA = re.compile(rf"\s(?:{_COD_COLONNA}|(?:4|5|10|22)\s?%)\s*$")
_RE_IVA_NATURA_PRIMA = re.compile(r"(?:^|\s)\*?(?:VI|EE|NS|NI|ES|RM)$")
_RE_IVA_NUM_FINE = re.compile(r"(?:^|\s)(?:4|5|10|22)[.,]00\s*$")
_RE_IVA_PAROLA_FINE = re.compile(r"(?:^|\s)IVA\s*$")


def _togli_iva(norm: str) -> int:
    """
    Fine del nome una volta tolta la colonna IVA che lo segue, quando e' sicuro
    che sia IVA: "4,00%" (con i decimali), "22%" o una lettera di reparto
    staccati da una colonna vuota, "*VI". "YOGURT 0%", "FONDENTE 70%" e
    "LATTE 4%" restano nomi (per quest'ultimo decide _colonna_iva).
    """
    fine = len(norm)
    for _ in range(4):
        s = norm[:fine].rstrip()
        fine = len(s)
        m = _RE_IVA_PERC_CONF.search(s) or _RE_IVA_PERC_FINE.search(s)
        if m:
            cifre = m.group("i").translate(_DA_CONFONDIBILI).lstrip("0") or "0"
            prima = s[: m.start()]
            # Sicura se staccata da una colonna vuota, oppure incollata a una
            # lettera ("CASERECCIO4%": colonne fuse, nessun nome si scrive cosi').
            staccata = (
                not prima.strip() or prima.endswith("  ") or prima.rstrip().endswith(("*", "IVA"))
                or prima[-1:].isalpha()
            )
            if cifre in _ALIQUOTE:
                # "VI 4%": natura e aliquota insieme sono di sicuro la colonna IVA.
                natura = _RE_IVA_NATURA_PRIMA.search(prima.rstrip())
                if natura:
                    fine = natura.start()
                    continue
            if cifre in _ALIQUOTE and (m.group("d") or staccata):
                fine = m.start()
                continue
            # "1L" + "4,00%" incollati: "14,00%". Il nome tiene la prima cifra.
            if m.group("d") and len(cifre) == 2 and cifre[1] in _ALIQUOTE:
                fine = m.start("i") + 1
            break
        for regola in (_RE_IVA_COD_FINE, _RE_IVA_NUM_FINE, _RE_IVA_PAROLA_FINE):
            m = regola.search(s)
            if m:
                fine = m.start()
                break
        else:
            break
    return len(norm[:fine].rstrip(" *"))


# ═════════════════════════════════════════════════════════════════════════════
# Quantita'
# ═════════════════════════════════════════════════════════════════════════════

_P = r"\d{1,4}\s?[.,]\s?\d{2}(?![0-9])"
_PER = r"\s*(?:[X*@]|\bPER\b)\s*"
_UNITA = r"(?:KG|GR|G|HG|LT|L)"
_PREF_QTA = (
    r"(?:(?:N\.?|NR\.?|NUM\.?)\s*)?"
    r"(?:(?:QUANTITA'?|QTA'?|Q\.?TA'?|QT\.?|PEZZI|PZ\.?)\s*[:.]?\s*)?"
)
_SUFF_PZ = r"(?:\s*(?:PZ\.?|PZI|PEZZI|PEZZO|CONF\.?|CF\.?))?"
_TOT_QTA = rf"(?:\s*=?\s*{_VALUTA}?\s*(?P<t>{_P})\s*{_VALUTA}?)?"

# "2 x 1,29"  "QTA 3 X 0,89"  "N.PEZZI 2 X 1,29"  "2 PZ x 1,29 = 2,58"
_RE_QTA_N = re.compile(
    rf"^{_PREF_QTA}(?P<n>\d{{1,3}}){_SUFF_PZ}{_PER}{_VALUTA}?\s*(?P<p>{_P})\s*{_VALUTA}?"
    rf"(?:\s*(?:CAD\.?|CADAUNO|/\s?PZ\.?|AL PZ\.?))?{_TOT_QTA}{_CODA}\s*$"
)
# "1,29 x 2"
_RE_QTA_PN = re.compile(
    rf"^{_VALUTA}?\s*(?P<p>{_P})\s*{_VALUTA}?{_PER}(?P<n>\d{{1,3}}){_SUFF_PZ}{_TOT_QTA}{_CODA}\s*$"
)
# "0,456 kg x 3,98 €/kg"  "KG 0,456 X 3,98"  "0,456 x 3,98"
_RE_QTA_PESO = re.compile(
    rf"^(?:PESO(?:\s+NETTO)?\s*[:.]?\s*)?(?:(?P<u1>{_UNITA})\.?\s*)?"
    rf"(?P<w>\d{{1,4}}(?:[.,]\d{{1,3}})?)\s*(?P<u2>{_UNITA})?\.?"
    rf"(?:{_PER}|\s+A\s+){_VALUTA}?(?:\s*/\s*{_UNITA}\.?)?\s*(?P<p>{_P})\s*{_VALUTA}?\s*(?:(?:/|AL)\s*{_UNITA})?\.?"
    rf"{_TOT_QTA}{_CODA}\s*$"
)
# "N.PEZZI 2"  "QTA 3"  "2 PZ"  e, in fondo allo scontrino, "ARTICOLI 12"
_RE_CONTEGGIO = re.compile(
    r"^(?P<tot>TOT(?:ALE)?\.?\s*|NUMERO\s*|NUM\.?\s*|NR?\.?\s*)?"
    r"(?P<parola>PEZZI|PZ\.?|ARTICOLI|ART\.?|COLLI|QUANTITA'?|QTA'?|Q\.?TA'?)"
    r"\s*(?P<agg>VENDUTI|ACQUISTATI|TOTALI)?\s*[:=.]?\s*(?P<n>\d{1,3})\s*$"
    r"|^(?P<n2>\d{1,3})\s*(?P<parola2>PEZZI|PZ\.?|ARTICOLI|COLLI)\s*$"
)

# Le stesse forme in coda a una riga articolo: "YOGURT 0,49 x 4   1,96 B".
_NOME_PRIMA = r"(?P<nome>.*?\S)\s+"
_RE_CODA_N = re.compile(
    rf"^{_NOME_PRIMA}{_PREF_QTA}(?P<n>\d{{1,3}}){_SUFF_PZ}\s*[X*@]\s*{_VALUTA_PRIMA}?\s*(?P<p>{_P})\s*{_VALUTA}?\s*$"
)
_RE_CODA_PN = re.compile(
    rf"^{_NOME_PRIMA}{_VALUTA_PRIMA}?\s*(?P<p>{_P})\s*{_VALUTA}?\s*[X*@]\s*(?P<n>\d{{1,3}}){_SUFF_PZ}\s*$"
)
_RE_CODA_PESO = re.compile(
    rf"^{_NOME_PRIMA}(?:(?P<u1>KG|GR|G)\.?\s*)?(?P<w>\d{{1,4}}(?:[.,]\d{{1,3}})?)\s*(?P<u2>KG|GR|G)?\.?"
    rf"\s*(?P<per>[X*@]|\bPER\b|\bA\b)?\s*{_VALUTA_PRIMA}?\s*(?P<p>{_P})\s*{_VALUTA}?\s*(?:(?:/|AL)\s*KG)?\.?\s*$"
)
_RE_CODA_PREZZO = re.compile(rf"^{_NOME_PRIMA}{_VALUTA_PRIMA}?\s*(?P<p>{_P})\s*{_VALUTA}?\s*$")
_RE_UN_PREZZO = re.compile(_P)
# "2 x LATTE PS 1L"
_RE_TESTA_N = re.compile(r"^\s*(?P<n>\d{1,2})\s*[X*]\s+(?=[A-Z]{2})")


@dataclass
class _Quantita:
    quantita: float               # pezzi, oppure chili per i prodotti a peso
    unitario: int                 # centesimi al pezzo o al chilo
    peso: bool = False
    totale: Optional[int] = None  # importo stampato sulla stessa riga, se c'e'

    @property
    def atteso(self) -> int:
        return int(self.quantita * self.unitario + 0.5)

    def torna_con(self, cent: int) -> bool:
        # I prodotti a peso arrotondano al centesimo: un centesimo di gioco.
        return abs(self.atteso - cent) <= (1 if self.peso else 0)


def _cent(testo: str) -> int:
    cifre = re.sub(r"[^0-9]", "", testo)
    return int(cifre[:-2] or "0") * 100 + int(cifre[-2:])


def _peso_in_chili(valore: str, unita: Optional[str]) -> Optional[float]:
    """Chili (o litri) da "0,456", "456 G", "KG 1,2". None se non e' un peso credibile."""
    decimali = len(valore.split(",")[1]) if "," in valore else 0
    if not unita and decimali != 3:
        return None
    try:
        numero = float(valore.replace(",", "."))
    except ValueError:
        return None
    if unita in ("G", "GR"):
        numero /= 1000
    elif unita == "HG":
        numero /= 10
    if not 0 < numero <= 500:
        return None
    return round(numero, 3)


def _quantita_di_riga(riparata: str) -> Optional[_Quantita]:
    """Riga fatta solo di una quantita' per un prezzo."""
    s = riparata.strip().rstrip(_SPORCO_IN_CODA)
    for regola in (_RE_QTA_N, _RE_QTA_PN):
        m = regola.match(s)
        if m:
            n = int(m.group("n"))
            if n < 1:
                return None
            return _Quantita(
                quantita=float(n),
                unitario=_cent(m.group("p")),
                totale=_cent(m.group("t")) if m.group("t") else None,
            )
    m = _RE_QTA_PESO.match(s)
    if m:
        chili = _peso_in_chili(m.group("w").replace(".", ","), m.group("u1") or m.group("u2"))
        if chili is not None:
            return _Quantita(
                quantita=chili,
                unitario=_cent(m.group("p")),
                peso=True,
                totale=_cent(m.group("t")) if m.group("t") else None,
            )
    return None


def _quantita_in_coda(norm: str, lordo: int) -> tuple[Optional[_Quantita], int]:
    """
    Quantita' scritta sulla stessa riga dell'articolo, prima del totale. Vale
    solo se i conti tornano con il totale di riga: "ACQUA 6X1,50  2,10" resta
    un nome, "YOGURT 0,49 x 4  1,96" diventa quattro pezzi.
    """
    if not _RE_UN_PREZZO.search(norm):
        return None, len(norm)
    for regola in (_RE_CODA_N, _RE_CODA_PN):
        m = regola.match(norm)
        if m:
            q = _Quantita(quantita=float(int(m.group("n"))), unitario=_cent(m.group("p")))
            if q.quantita >= 1 and q.torna_con(lordo):
                return q, m.end("nome")
    m = _RE_CODA_PESO.match(norm)
    if m:
        valore = m.group("w").replace(".", ",")
        unita = m.group("u1") or m.group("u2")
        tre_decimali = "," in valore and len(valore.split(",")[1]) == 3
        if m.group("per") or tre_decimali:
            chili = _peso_in_chili(valore, unita)
            if chili is not None:
                q = _Quantita(quantita=chili, unitario=_cent(m.group("p")), peso=True)
                if q.torna_con(lordo):
                    return q, m.end("nome")
    m = _RE_CODA_PREZZO.match(norm)
    if m:
        unitario = _cent(m.group("p"))
        if unitario == lordo:
            # prezzo ripetuto due volte: una sola unita'
            return _Quantita(quantita=1.0, unitario=unitario), m.end("nome")
        if unitario > 0 and lordo % unitario == 0 and 2 <= lordo // unitario <= 20:
            return _Quantita(quantita=float(lordo // unitario), unitario=unitario), m.end("nome")
    return None, len(norm)


# ═════════════════════════════════════════════════════════════════════════════
# Date
# ═════════════════════════════════════════════════════════════════════════════

_RE_DATA_AMG = re.compile(
    r"(?<![0-9])(?P<a>20\d{2})(?P<s>[-/.])(?P<m>[01]?\d)(?P=s)(?P<g>[0-3]?\d)(?![0-9])"
)
_RE_DATA_GMA = re.compile(
    r"(?<![0-9])(?P<g>[0-3]?\d)(?P<s>[-/.])(?P<m>[01]?\d)(?P=s)(?P<a>20\d{2}|\d{2})(?![0-9])"
)
_RE_ORA = re.compile(
    r"(?<![0-9:.,/\-])(?P<h>[01]?\d|2[0-3])(?P<s>[:.])(?P<mi>[0-5]\d)(?:(?P=s)[0-5]\d)?(?![0-9:,])"
)
# Date che non sono quella dell'acquisto: validita' di buoni, scadenze, consegne.
_RE_DATA_ALTRA = re.compile(
    r"\b(VALID[OAIE]?|VALIDITA|SCADENZA|SCAD|SCADE|FINO AL|ENTRO|DAL|PROSSIM[AO]|NASCITA|RITIRO|CONSEGNA)\b"
)
_RE_PAROLA_ORA = re.compile(r"\b(ORA|ORE|H)\s*[:.]?\s*$")


@dataclass
class _Data:
    giorno: date
    ora: Optional[str]
    altra: bool        # la riga parla di validita' o scadenze


def _trova_ora(riparata: str, da: int, a: int) -> Optional[str]:
    for m in _RE_ORA.finditer(riparata):
        if m.start() < a and m.end() > da:
            continue
        # Con il punto ("18.42") vale solo subito dopo la data o dopo "ORE".
        if m.group("s") == ".":
            vicina = 0 <= m.start() - a <= 12
            if not vicina and not _RE_PAROLA_ORA.search(riparata[: m.start()]):
                continue
        return f"{int(m.group('h')):02d}:{m.group('mi')}"
    return None


def _trova_data(riparata: str, chiave: str) -> tuple[Optional[_Data], bool]:
    """Data (e ora) di una riga. Il secondo valore segnala una data non valida."""
    scartata = False
    for regola in (_RE_DATA_AMG, _RE_DATA_GMA):
        for m in regola.finditer(riparata):
            anno = int(m.group("a"))
            if anno < 100:
                anno += 2000
            try:
                giorno = date(anno, int(m.group("m")), int(m.group("g")))
            except ValueError:
                scartata = True
                continue
            return _Data(
                giorno=giorno,
                ora=_trova_ora(riparata, m.start(), m.end()),
                altra=bool(_RE_DATA_ALTRA.search(chiave)),
            ), scartata
    return None, scartata


# ═════════════════════════════════════════════════════════════════════════════
# Parole chiave (si cercano sulla "chiave": maiuscole, solo lettere e cifre)
# ═════════════════════════════════════════════════════════════════════════════

_RE_MARCATORE = re.compile(
    r"^DOCUMENTO COMMERCIALE|^DOC COMMERCIALE|DI VENDITA O PRESTAZIONE"
    r"|^DESCRIZIONE\b|^DESCR\b|^(IVA|PREZZO|PREZZO €|PREZZO EURO|EURO|EUR|€|IMPORTO)$"
)
_RE_SUBTOTALE = re.compile(r"^(SUB ?TOTALE|SUB ?TOT|S TOTALE|TOTALE PARZIALE|PARZIALE|TOTALE MERCE|TOTALE LORDO)\b")
# Anche "TOTALEEURO": le scritte a doppia larghezza escono ricompattate.
_RE_TOTALE = re.compile(
    r"^(TOTALE|TOT|COMPLESSIVO)\b|^TOTALE(EURO|EUR|COMPLESSIVO)|^TOTAL( EURO| EUR| €)?( \d{1,4} \d{2})?$"
)
# "TOTALE qualcosa" che non e' il totale da pagare.
_RE_TOTALE_INFO = re.compile(
    r"^(TOTALE|TOT) (SCONT|RISPARMI|PUNTI|PEZZI|PZ|ARTICOLI|ART|COLLI|BOLLINI|REPARTO|VANTAGGI|OMAGGI|N |NR |NUM)"
    r"|^SCONTI TOTALI\b"
)
_RE_TOTALE_PAGAMENTO = re.compile(
    r"^(TOTALE|TOT) (IVA|IMPONIBILE|IMPOSTA|BUONI|RESO|RESI|NON RISC|CONTANT|CARTE?|ELETTRONIC|PAGAMENT|TICKET|BANCOMAT)"
)
_RE_IMPORTO_PAGATO = re.compile(r"^IMPORTO PAGATO\b|^(NETTO )?(DA|A) PAGARE\b")
# Righe da saltare che contengono parole da sconto ("SCONTO A PAGARE").
_RE_IGNORA_PRIMA = re.compile(r"^(SCONTO A PAGARE|ARROTONDAMENTO|ARROT|BUONI? PASTO|TICKET|DI CUI|DICUI)\b")
# Pagamenti e riepilogo IVA: dopo queste righe gli articoli sono finiti.
_RE_CHIUDE = re.compile(
    r"^(PAGAMENTO|PAGAM|PAGATO)\b|^PAG (ELETTR|CONTANT|BANCOMAT|CARTA|POS)"
    r"|^CONTANT[EI]\b|^(BANCOMAT|PAGOBANCOMAT|PAGO BANCOMAT)\b"
    r"|^CART[AE] (DI )?(CREDITO|DEBITO)\b|^ELETTRONICO\b|^NON RISC|^RESTO\b"
    r"|^(DI CUI|DICUI) ?IVA\b|^(IMPORTO|IMP) (PAGATO|EUR|EURO|€)|^(BUONI? PASTO|TICKET)\b"
    r"|^SCONTO A PAGARE\b|^(IMPONIBILE|IMPOSTA|ALIQUOTA)\b|^IVA( \d| INCL| ESENT| TOT|$)"
)
# Ogni parola e' legata a quello che di solito la segue ("SALDO PUNTI",
# "TESSERA N.", "RT 96SRT000123"): da sola potrebbe essere l'inizio di un nome.
_RE_IGNORA = re.compile(
    # documento, cassa, lotteria
    r"^(DOCUMENTO|DOC) (N|NR|NUM|NUMERO|GESTIONALE|FISCALE)\b|^DOCUMENTO\b|^(N |NR |NUMERO )?(SCONTRINO|TRANSAZIONE)\b"
    r"|^RT( N)? [A-Z0-9]*\d[A-Z0-9]*$|^(MATRICOLA|MATR)\b|^SERVER RT\b|\b(CODICE|COD) LOTTERIA\b|^LOTTERIA\b"
    # "CASSA 12 OPER 34" si', "CASSA 6 BIRRE" no. Niente sigle corte del POS
    # (PAN, AUT, AID): "PAN DI STELLE" e' un biscotto.
    r"|^(CASSA|OP|OPER)( N| NR| NUM)? \d+( (OP|OPER|OPERATORE|CASSIERE|CASSIERA|SCONTRINO|N|NR)\b.*| \d{1,4} \d{2})?$"
    r"|^(CASSIERE|CASSIERA|OPERATORE|OPERATRICE)\b"
    r"|^(TERMINALE|AUTORIZZAZIONE|ESERCENTE|ACQUIRER)\b"
    # punti e tessere fedelta'
    r"|^(SALDO |TOTALE |TOT |NUOVI )?PUNTI\b|\bSALDO PUNTI\b"
    r"|\bPUNTI (FRAGOLA|CUORE|CARTA|CARD|ACCUMULATI|SPESA|FEDELTA|PRECEDENTI|ATTUALI|TOTALI|MATURATI|GUADAGNATI|BONUS|JOLLY|EXTRA)\b"
    r"|^SALDO (CARTA|BOLLINI|PRECEDENTE|ATTUALE|FINALE|INIZIALE|NUOVO|\d)|^(BOLLINI|FIDELITY)\b"
    r"|^(TESSERA|CLIENTE|SOCIO)( N| NR| NUM| NUMERO| FEDELTA| SOCIO| CLUB| CLIENTE| COOP| \d|$)"
    r"|^(CARTA|CARD) (FEDELTA|FIDATY|INSIEME|SOCIO|SOCI|CLUB|PIU|VANTAGGI|N|NR|NUM|NUMERO|CLIENTE|PAYBACK|AMICA|SPESAMICA)\b"
    r"|^CODICE (CLIENTE|CARTA|SOCIO|FISCALE)\b"
    # intestazione
    r"|^(COD FISC|CODICE FISCALE)\b|\bP ?IVA\b|\bPARTITA IVA\b"
    r"|^(TEL|TELEFONO|FAX|CELL)\b|\b(WWW|HTTP|HTTPS)\b"
    r"|^(CAP SOC|CAPITALE SOCIALE|REG IMP|REGISTRO IMPRESE)\b|^SEDE (LEGALE|LEG|SOCIALE|AMM|OPERATIVA)\b"
    r"|^(ORARIO|ORARI|APERTO|APERTURA)\b"
    # cortesia e riepiloghi
    r"|\b(GRAZIE|ARRIVEDERCI)\b|^(HAI RISPARMIATO|RISPARMIO|RISPARMI|RISPARMIATO|CON LA TUA|CON LA CARTA)\b"
    r"|^IMPORTO( \d| EUR| EURO| €| TOTALE| NETTO| IVA|$)|^NETTO( \d| EUR| EURO| €|$)"
    # "PREZZO AL KG 3,98", "€/KG 3,98", "TARA 0,005": spiegano il peso, non sono
    # articoli. Solo a inizio riga: "MELE GOLDEN AL KG" e' un nome.
    r"|^(PREZZO|PR|EURO|EUR|€) ?(AL )?(KG|LT|L)\b|^(PESO|TARA)( NETTO| LORDO)?( KG| GR| G)? ?\d"
)
# Solo cifre: il codice a barre stampato sotto l'articolo.
_RE_SOLO_CODICE = re.compile(r"^\W*(\d{8}|\d{12,14})\W*$")
# "*** OFFERTA SOCI ***", "--- REPARTO FRESCHI ---": righe di contorno.
_RE_CONTORNO = re.compile(r"^\s*[*=#\-_~<>]{2,}")
_RE_EMAIL = re.compile(r"\S+@\S+\.\S+")

_RE_STORNO = re.compile(r"^(STORNO|ANNULLO|ANNULLAMENTO|ANNULLATO|CORREZIONE|RETTIFICA|ART ANNULLATO|RESO)\b")
_RE_SCONTO_FORTE = re.compile(
    r"\b(SCONTO|SCONTI|ABBUONO|COUPON)\b"
    r"|^SC (FIDATY|SOCI|SOCIO|CARTA|CARD|TESSERA|ART|ARTICOLO|REP|REPARTO|PROMO|CASSA|\d+ ?%)"
)
# Sconti che riguardano tutta la spesa e non l'articolo che li precede.
_RE_SCONTO_GLOBALE = re.compile(
    r"\b(SU TOTALE|SUL TOTALE|TOTALE|SUBTOTALE|TRANSAZIONE|SCONTRINO|SPESA|CASSA|DIPENDENT[EI]"
    r"|COUPON|BUONO|BUONI|VOUCHER|PUNTI|GIFT|BENVENUTO|COMPLEANNO)\b"
)
_RE_VUOTI = re.compile(r"\b(CAUZIONE|CAUZ|VUOTO|VUOTI|DEPOSITO)\b")
# Parole da promozione: fanno uno sconto solo se l'importo e' negativo oppure
# se sulla riga non c'e' altro ("PROMO", "OFFERTA 3X2").
_PAROLE_PROMO = {
    "PROMO", "PROMOZIONE", "PROMOZIONI", "OFFERTA", "OFFERTE", "FIDATY", "CARTA", "CARD",
    "TESSERA", "SOCI", "SOCIO", "FEDELTA", "CLUB", "PIU", "PLUS", "MENO", "EXTRA", "SPECIALE",
    "VOLANTINO", "MULTI", "MULTIBUY", "MIX", "CON", "LA", "TUA", "DI", "SU", "IL", "PER",
}
_PAROLE_PROMO_VERE = {"PROMO", "PROMOZIONE", "PROMOZIONI", "OFFERTA", "OFFERTE"}
_RE_TOKEN_NON_NOME = re.compile(r"^(\d+[%X]?\d*|\d*X\d+|%|€|[A-Z])$")

_RE_SACCHETTO = re.compile(
    r"\b(SHOPPER|SHOPPERS|BIOSHOPPER|SHOPPING BAG)\b"
    r"|^(SACCHETT[OI]|SACCH|BUSTA|BUSTE|BORSA|BORSE|SPORTA)"
    r"( (BIO\w*|COMPOST\w*|SPESA|RIUTILIZZ\w*|RIUT|CASSA|ORTOFRUTTA|MATER\w*|PLASTICA|CARTA|GRANDE"
    r"|PICCOL[OA]|MEDI[OA]|TNT|JUTA|TERMICA|FRIGO|\d+\w*))*$"
)
_RE_CAUZIONE = re.compile(r"\b(CAUZIONE|CAUZ|VUOTO A RENDERE|VUOTI A RENDERE)\b")
# Righe di reparto ("REPARTO 3", "REPARTO GASTRONOMIA"): acquisti veri, ma
# senza un prodotto da cercare nel catalogo.
_PAROLE_REPARTO = {
    "REPARTO", "REP", "VARIE", "VARI", "GENERICO", "ARTICOLO", "ART", "NON", "FOOD", "ORTOFRUTTA",
    "MACELLERIA", "GASTRONOMIA", "PANETTERIA", "PESCHERIA", "SALUMERIA", "FORNERIA", "BANCO",
    "DROGHERIA", "BAZAR", "EDICOLA", "ALIMENTARI", "FRESCHI", "SURGELATI", "LATTICINI",
}
# "KG 1,29" o "PZ 2,00": un'unita' di misura non e' un nome.
_NON_NOMI = {"KG", "GR", "G", "HG", "PZ", "PZI", "NR", "N", "X", "L", "LT", "CL", "ML", "EURO", "EUR", "CAD", "PREZZO", "IVA"}


def _etichetta_solo_promo(chiave: str) -> bool:
    parole = chiave.split()
    if not any(p in _PAROLE_PROMO_VERE for p in parole):
        return False
    return all(p in _PAROLE_PROMO or _RE_TOKEN_NON_NOME.match(p) for p in parole)


def _tipo_articolo(chiave: str) -> str:
    if _RE_CAUZIONE.search(chiave):
        return "deposit"
    if _RE_SACCHETTO.search(chiave):
        return "bag"
    if all(p in _PAROLE_REPARTO or p.isdigit() for p in chiave.split()):
        return "generic"
    return "product"


# ═════════════════════════════════════════════════════════════════════════════
# Primo passaggio: una riga alla volta
# ═════════════════════════════════════════════════════════════════════════════

@dataclass
class _Riga:
    idx: int
    raw: str                         # riga com'e' arrivata (ripulita)
    testo: str = ""                  # versione di lavoro
    norm: str = ""                   # maiuscole senza accenti, allineata a `testo`
    chiave: str = ""
    tipo: str = _TESTO
    importo: Optional[_Importo] = None
    fine_et: int = 0                 # fine dell'etichetta (nome) dentro `testo`
    et_chiave: str = ""
    ha_etichetta: bool = False
    data: Optional[_Data] = None
    data_scartata: bool = False
    qta: Optional[_Quantita] = None
    conteggio: int = 0
    conteggio_piede: bool = False
    rango: int = 0                   # 1 TOTALE COMPLESSIVO, 2 TOTALE, 3 IMPORTO PAGATO
    chiude: bool = False             # dopo questa riga gli articoli sono finiti
    storno: bool = False
    sconto_forte: bool = False
    codice: Optional[str] = None     # codice a barre, per le righe di solo codice
    contorno: bool = False           # riga decorativa: se resta sola non e' un errore


def _imposta_etichetta(riga: _Riga, fine: int) -> None:
    """L'etichetta e' la parte della riga che precede importo e colonna IVA."""
    riga.fine_et = len(riga.norm[:fine].rstrip(" *"))
    riga.et_chiave = _chiave(riga.norm[: riga.fine_et])
    riga.ha_etichetta = sum(1 for c in riga.norm[: riga.fine_et] if "A" <= c <= "Z") >= 2


def _analizza_riga(idx: int, raw: str) -> _Riga:
    testo = _ricompatta(raw)
    norm = _allinea(testo)
    riga = _Riga(idx=idx, raw=raw, testo=testo, norm=norm)
    if not _RE_ALFANUM.search(norm):
        riga.tipo = _VUOTA
        return riga
    chiave = riga.chiave = _chiave(norm)
    if not chiave:
        riga.tipo = _VUOTA
        return riga

    riparata = _ripara_cifre(norm)
    riga.data, riga.data_scartata = _trova_data(riparata, chiave)

    if _RE_MARCATORE.search(chiave):
        riga.tipo = _MARCATORE
        return riga

    imp = riga.importo = _trova_importo(norm)
    if imp is not None:
        fine = imp.inizio
        if imp.incollato and fine >= 2 and norm[fine - 1] in "EC£" and norm[fine - 2].isspace():
            fine -= 1                            # il simbolo dell'euro letto come lettera
        _imposta_etichetta(riga, _togli_iva(norm[:fine]))
    else:
        riga.fine_et = len(norm)
        riga.et_chiave = chiave

    if _RE_SUBTOTALE.search(chiave):
        riga.tipo = _SUBTOTALE
        return riga
    if _RE_TOTALE.search(chiave):
        if _RE_TOTALE_INFO.search(chiave):
            riga.tipo = _IGNORA
        elif _RE_TOTALE_PAGAMENTO.search(chiave):
            riga.tipo, riga.chiude = _IGNORA, True
        else:
            riga.tipo = _TOTALE
            riga.rango = 1 if "COMPLESSIVO" in chiave else 2
            if imp is None:
                riga.importo = _trova_importo(norm, permissivo=True)
        return riga
    if _RE_IMPORTO_PAGATO.search(chiave):
        riga.tipo, riga.rango, riga.chiude = _TOTALE, 3, True
        if imp is None:
            riga.importo = _trova_importo(norm, permissivo=True)
        return riga
    if _RE_IGNORA_PRIMA.search(chiave):
        riga.tipo, riga.chiude = _IGNORA, bool(_RE_CHIUDE.search(chiave))
        return riga

    riga.storno = bool(_RE_STORNO.search(riga.et_chiave))
    riga.sconto_forte = bool(_RE_SCONTO_FORTE.search(riga.et_chiave))
    if not riga.storno and not riga.sconto_forte:
        if _RE_CHIUDE.search(chiave):
            riga.tipo, riga.chiude = _IGNORA, True
            return riga
        # Le quantita' prima delle righe da ignorare: "PESO KG 0,456 x 3,98" e' una quantita'.
        riga.qta = _quantita_di_riga(riparata)
        if riga.qta is not None:
            riga.tipo = _QTA
            return riga
        # Un importo negativo e' uno sconto anche quando l'etichetta nomina la
        # tessera ("CARTA PIU' -0,50"): non va fra le righe da ignorare.
        negativo = imp is not None and imp.negativo
        if not negativo and (_RE_IGNORA.search(chiave) or _RE_EMAIL.search(norm)):
            riga.tipo = _IGNORA
            return riga
        if riga.data is not None:
            riga.tipo = _DATA
            return riga
        if imp is None and not any("A" <= c <= "Z" for c in norm):
            # solo cifre e segni: un codice a barre oppure rumore
            m = _RE_SOLO_CODICE.match(norm)
            if m:
                riga.tipo, riga.codice = _CODICE, m.group(1)
            else:
                riga.tipo = _VUOTA
            return riga

        m = _RE_CONTEGGIO.match(riparata.strip().rstrip(_SPORCO_IN_CODA))
        if m:
            riga.tipo = _CONTEGGIO
            riga.conteggio = int(m.group("n") or m.group("n2"))
            parola = m.group("parola") or m.group("parola2") or ""
            prefisso = (m.group("tot") or "").strip()
            riga.conteggio_piede = bool(
                parola.startswith(("ART", "COLLI")) or m.group("agg") or prefisso.startswith(("TOT", "NUM"))
            )
            return riga

    riga.tipo = _IMPORTO if imp is not None else _TESTO
    riga.contorno = imp is None and bool(_RE_CONTORNO.match(norm))
    return riga


# ═════════════════════════════════════════════════════════════════════════════
# Secondo passaggio: mettere insieme le righe
# ═════════════════════════════════════════════════════════════════════════════

@dataclass
class _Articolo:
    nome: str
    lordo: int                       # centesimi stampati sulla riga, prima degli sconti
    fonti: list["_Riga"]             # righe dello scontrino da cui nasce (per `raw`)
    indice: int
    chiave: str = ""
    quantita: float = 1.0
    unitario: Optional[int] = None   # centesimi al pezzo o al chilo
    sconto: int = 0
    qta_esplicita: bool = False
    tipo: str = "product"
    barcode: Optional[str] = None

    @property
    def netto(self) -> int:
        return self.lordo - self.sconto


@dataclass
class _Esito:
    articoli: list[_Articolo] = field(default_factory=list)
    sconti_totale: int = 0           # sconti e rettifiche non attribuibili a un articolo
    orfane: int = 0                  # righe nella zona articoli rimaste senza senso
    incerto: bool = False            # nomi e prezzi abbinati senza certezza
    storni_non_abbinati: int = 0
    primo_indice: Optional[int] = None


_RE_CODICE_INIZIALE = re.compile(r"^[\s*#>\-.]*(?P<codice>\d{5,14})\s+(?=\S)")
_BORDI_NOME = " *#>-_=:;,|~'\"/\\"


def _pulisci_nome(testo: str, norm: str) -> tuple[str, Optional[str]]:
    """Nome dell'articolo cosi' com'e' stampato, senza codici e segni di contorno."""
    inizio, barcode = 0, None
    m = _RE_CODICE_INIZIALE.match(norm)
    if m:
        inizio = m.end()
        if len(m.group("codice")) in (8, 12, 13, 14):
            barcode = m.group("codice")
    fine = len(norm)
    m = re.search(rf"\s*{_VALUTA_PRIMA}\s*$", norm[inizio:])
    if m:
        fine = inizio + m.start()
    # In coda restano il punto delle abbreviazioni ("screm.") e l'apostrofo che
    # fa da accento ("CAFFE'"): fanno parte del nome.
    nome = re.sub(r"\s+", " ", testo[inizio:fine]).lstrip(_BORDI_NOME + ".").rstrip(_BORDI_NOME.replace("'", ""))
    nome = re.sub(r"\s+[.']+$", "", nome)
    return nome, barcode


def _natura(chiave: str, imp: _Importo) -> str:
    """Che cos'e' una riga con etichetta e importo."""
    if _RE_VUOTI.search(chiave) and (imp.negativo or _RE_STORNO.search(chiave)):
        return "rettifica"                     # reso di una cauzione
    if _RE_STORNO.search(chiave):
        return "storno"
    globale = bool(_RE_SCONTO_GLOBALE.search(chiave))
    if _RE_SCONTO_FORTE.search(chiave) or imp.negativo:
        return "sconto_totale" if globale else "sconto"
    if _etichetta_solo_promo(chiave):
        return "sconto"
    return "articolo"


class _Assemblatore:
    def __init__(self, righe: list[_Riga], inizio: int, fine: int):
        self.righe, self.inizio, self.fine = righe, inizio, fine
        self.esito = _Esito()
        self.attesa: list[_Riga] = []                    # testo che aspetta il suo prezzo
        self.qta_attesa: Optional[_Riga] = None          # "2 x 1,29" prima dell'articolo
        self.pezzi_attesa: Optional[_Riga] = None        # "N.PEZZI 2" prima dell'articolo
        self.ultimo: Optional[_Articolo] = None
        self.adiacente = False                           # l'ultimo articolo e' la riga appena sopra
        self.dopo_subtotale = False
        self.convenzione = self._abitudine()             # quantita' "prima" o "dopo" l'articolo

    def _abitudine(self) -> Optional[str]:
        """
        Alcune casse stampano "2 x 1,29" sopra l'articolo, altre sotto. Si
        contano le righe di quantita' i cui conti tornano con un solo vicino:
        decidono loro per i casi in cui tornerebbero con tutti e due.
        """
        prima = dopo = 0
        for i in range(self.inizio, self.fine):
            riga = self.righe[i]
            if riga.tipo != _QTA:
                continue
            sopra, sotto = self._importo_precedente(i), self._importo_successivo(i)
            sopra_ok = sopra is not None and riga.qta.torna_con(sopra)
            sotto_ok = sotto is not None and riga.qta.torna_con(sotto)
            if sopra_ok and not sotto_ok:
                dopo += 1
            elif sotto_ok and not sopra_ok:
                prima += 1
        if prima == dopo:
            return None
        return "prima" if prima > dopo else "dopo"

    # ── ciclo ───────────────────────────────────────────────────────────────
    def esegui(self) -> _Esito:
        i = self.inizio
        while i < self.fine:
            i = self._passo(i, self.righe[i])
        self._scarta_attesa()
        self._scarta_quantita()
        return self.esito

    def _passo(self, i: int, riga: _Riga) -> int:
        tipo = riga.tipo
        if tipo in (_VUOTA, _MARCATORE, _DATA):
            return i + 1
        if tipo in (_SUBTOTALE, _IGNORA, _TOTALE):
            self._scarta_attesa()
            self._scarta_quantita()
            self.adiacente = False
            if tipo == _SUBTOTALE:
                self.dopo_subtotale = True
            return i + 1
        if tipo == _CONTEGGIO:
            self._conteggio(i, riga)
            return i + 1
        if tipo == _QTA:
            self._quantita(i, riga)
            return i + 1
        if tipo == _CODICE:
            u = self.ultimo
            if u is not None and self.adiacente and u.barcode is None and not self.attesa:
                u.barcode = riga.codice
                u.fonti.append(riga)
            return i + 1
        if tipo == _TESTO:
            self.attesa.append(riga)
            return i + 1
        if not riga.ha_etichetta:
            return self._solo_prezzo(i, riga)
        self._scarta_attesa()
        self._registra(
            riga.testo[: riga.fine_et], riga.norm[: riga.fine_et], riga.et_chiave, riga.importo, [riga],
        )
        return i + 1

    # ── righe senza senso ───────────────────────────────────────────────────
    def _orfana(self, quante: int = 1) -> None:
        # Prima del primo articolo e' ancora intestazione: non si conta.
        if self.esito.articoli:
            self.esito.orfane += quante

    def _scarta_attesa(self) -> None:
        if self.attesa:
            self._orfana(sum(1 for r in self.attesa if not r.contorno))
            self.attesa = []

    def _scarta_quantita(self) -> None:
        """Una quantita' rimasta senza il suo articolo."""
        if self.qta_attesa is not None:
            self.qta_attesa = None
            self._orfana()
        self.pezzi_attesa = None

    # ── prezzo senza nome: riga spezzata dall'OCR ───────────────────────────
    def _solo_prezzo(self, i: int, riga: _Riga) -> int:
        imp = riga.importo
        if imp.negativo or imp.esse:
            # "-0,50" da solo: sconto. Il testo appena sopra, se c'e', lo descrive.
            negativo = _Importo(cent=imp.cent, inizio=0, negativo=True)
            if self.attesa:
                et = self.attesa.pop()
                self._scarta_attesa()
                self._registra(et.testo, et.norm, et.chiave, negativo, [et, riga])
            else:
                self._sconto(imp.cent, [riga], globale=False)
            return i + 1
        if not self.attesa:
            self._orfana()
            return i + 1

        prezzi: list[_Riga] = []
        j = i
        while j < self.fine:
            r = self.righe[j]
            if r.tipo == _VUOTA:
                j += 1
                continue
            if _solo_prezzo_positivo(r):
                prezzi.append(r)
                j += 1
                continue
            break

        attesa, self.attesa = self.attesa, []
        if len(prezzi) == 1:
            # caso normale: l'ultimo testo e' il nome, il resto non c'entra
            self._orfana(len(attesa) - 1)
            coppie = [(attesa[-1], prezzi[0])]
        else:
            # blocco di nomi seguito da un blocco di prezzi
            self.esito.incerto = True
            if len(attesa) >= len(prezzi):
                self._orfana(len(attesa) - len(prezzi))
                coppie = list(zip(attesa[-len(prezzi):], prezzi))
            else:
                coppie = list(zip(attesa, prezzi))
        for et, prezzo in coppie:
            self._registra(et.testo, et.norm, et.chiave, prezzo.importo, [et, prezzo])
        if len(prezzi) > len(coppie):
            self._orfana(len(prezzi) - len(coppie))
        return j

    # ── etichetta + importo ─────────────────────────────────────────────────
    def _registra(self, testo: str, norm: str, chiave: str, imp: _Importo, fonti: list[_Riga]) -> None:
        natura = _natura(chiave, imp)
        if natura == "articolo":
            self._articolo(testo, norm, imp, fonti)
        elif natura == "storno":
            self._storno(chiave, imp.cent)
        elif natura == "rettifica":
            self._sconto(imp.cent, fonti, globale=True)
        elif imp.negativo and any(a.chiave == chiave and a.netto == imp.cent for a in self.esito.articoli):
            # Un importo negativo con il nome di un articolo gia' battuto e' il suo storno.
            self._storno(chiave, imp.cent)
        else:
            self._sconto(imp.cent, fonti, globale=(natura == "sconto_totale"))

    def _articolo(self, testo: str, norm: str, imp: _Importo, fonti: list[_Riga]) -> None:
        if imp.cent <= 0:
            return                               # "OMAGGIO 0,00": niente da confrontare
        fine = _togli_iva(norm)
        q, taglio = _quantita_in_coda(norm[:fine], imp.cent)
        if q is not None:
            fine = taglio
        testa = 0
        if q is None:
            m = _RE_TESTA_N.match(norm[:fine])
            if m and int(m.group("n")) >= 2 and imp.cent % int(m.group("n")) == 0:
                q = _Quantita(quantita=float(int(m.group("n"))), unitario=imp.cent // int(m.group("n")))
                testa = m.end()
        nome, barcode = _pulisci_nome(testo[testa:fine], norm[testa:fine])
        chiave = _chiave(_allinea(nome))
        parole = chiave.split()
        if sum(1 for c in chiave if "A" <= c <= "Z") < 2 or all(p in _NON_NOMI or p.isdigit() for p in parole):
            self._orfana()
            return

        art = _Articolo(
            nome=nome, lordo=imp.cent, fonti=list(fonti), indice=fonti[0].idx, chiave=chiave, barcode=barcode,
        )
        art.tipo = _tipo_articolo(chiave)
        if q is not None and q.quantita != 1:
            self._applica(q, art)

        # quantita' stampata sulla riga PRIMA dell'articolo
        if self.qta_attesa is not None:
            riga_q, self.qta_attesa = self.qta_attesa, None
            if not art.qta_esplicita and riga_q.qta.torna_con(art.lordo):
                self._applica(riga_q.qta, art)
                art.fonti.append(riga_q)
            else:
                self._orfana()
        if self.pezzi_attesa is not None:
            riga_n, self.pezzi_attesa = self.pezzi_attesa, None
            if not art.qta_esplicita and art.lordo % riga_n.conteggio == 0:
                self._applica(_Quantita(float(riga_n.conteggio), art.lordo // riga_n.conteggio), art)
                art.fonti.append(riga_n)

        self.esito.articoli.append(art)
        if self.esito.primo_indice is None:
            self.esito.primo_indice = art.indice
        self.ultimo, self.adiacente, self.dopo_subtotale = art, True, False

    @staticmethod
    def _applica(q: _Quantita, art: _Articolo) -> None:
        art.quantita, art.unitario, art.qta_esplicita = q.quantita, q.unitario, True

    # ── quantita' su riga separata ──────────────────────────────────────────
    def _riga_dopo(self, i: int) -> Optional[_Riga]:
        j = i + 1
        while j < self.fine and self.righe[j].tipo == _VUOTA:
            j += 1
        return self.righe[j] if j < self.fine else None

    def _importo_precedente(self, i: int) -> Optional[int]:
        """Importo dell'articolo stampato subito sopra la riga `i`."""
        j = i - 1
        while j >= self.inizio and self.righe[j].tipo == _VUOTA:
            j -= 1
        if j < self.inizio:
            return None
        r = self.righe[j]
        if r.tipo != _IMPORTO or r.importo.negativo or r.sconto_forte or r.storno:
            return None
        if r.ha_etichetta or (j > self.inizio and self.righe[j - 1].tipo == _TESTO):
            return r.importo.cent
        return None

    def _importo_successivo(self, i: int) -> Optional[int]:
        """Importo dell'articolo che segue la riga `i`, se la riga dopo e' un articolo."""
        r = self._riga_dopo(i)
        if r is None:
            return None
        if r.tipo == _IMPORTO and r.ha_etichetta:
            sconto = r.importo.negativo or r.sconto_forte or r.storno
            return None if sconto else r.importo.cent
        if r.tipo == _TESTO:
            dopo = self._riga_dopo(r.idx)
            if dopo is not None and _solo_prezzo_positivo(dopo):
                return dopo.importo.cent
        return None

    def _quantita(self, i: int, riga: _Riga) -> None:
        q = riga.qta
        u = self.ultimo
        libero = u is not None and self.adiacente and not u.qta_esplicita
        sopra_ok = libero and q.torna_con(u.lordo)
        successivo = self._importo_successivo(i)
        sotto_ok = successivo is not None and q.torna_con(successivo)

        # due righe di quantita' di fila senza articolo in mezzo: la prima e' persa
        self._scarta_quantita()

        if self.attesa:
            if q.totale is not None and q.torna_con(q.totale):
                # "BANANE" e sotto "0,916 kg x 1,49 €/kg   1,37": il totale e' qui
                et = self.attesa.pop()
                self._scarta_attesa()
                self.qta_attesa = riga
                self._registra(et.testo, et.norm, et.chiave, _Importo(cent=q.totale, inizio=0), [et])
                return
            # nome / quantita' / prezzo su tre righe: si decide quando arriva il prezzo
            self.qta_attesa = riga
            return
        # I conti dicono a quale articolo appartiene. Se tornano con tutti e due
        # (stesso importo sopra e sotto) vale l'abitudine vista nel resto dello
        # scontrino; senza indizi, l'articolo sopra.
        if sopra_ok and not (sotto_ok and self.convenzione == "prima"):
            self._applica(q, u)
            u.fonti.append(riga)
            return
        if sotto_ok:
            self.qta_attesa = riga
            return
        # "LATTE 1,29" seguito da "2 x 1,29   2,58": il totale vero sta qui.
        if libero and q.totale is not None and q.torna_con(q.totale) and u.lordo == q.unitario and not u.sconto:
            u.lordo = q.totale
            self._applica(q, u)
            u.fonti.append(riga)
            return
        self._orfana()

    def _conteggio(self, i: int, riga: _Riga) -> None:
        n = riga.conteggio
        self.pezzi_attesa = None
        if n < 2 or riga.conteggio_piede:
            return
        # In fondo allo scontrino "N.PEZZI 12" e' il conto di tutti gli articoli.
        dopo = self._riga_dopo(i)
        if dopo is None or dopo.tipo in (_SUBTOTALE, _TOTALE, _IGNORA):
            return
        successivo = self._importo_successivo(i)
        # Se sotto non c'e' un altro articolo, "N.PEZZI 12" pari al numero degli
        # articoli battuti e' il conto finale, non una quantita'.
        if successivo is None and not self.attesa and len(self.esito.articoli) >= 3                 and n == len(self.esito.articoli):
            return
        # C'e' solo il numero dei pezzi: decide la divisibilita' dell'importo.
        # Se torna con un solo vicino e' suo; se torna con tutti e due vale
        # l'abitudine vista nel resto dello scontrino, e senza abitudine non si
        # tira a indovinare (il totale di riga resta giusto comunque).
        u = self.ultimo
        sopra_ok = u is not None and self.adiacente and not u.qta_esplicita and not self.attesa and u.lordo % n == 0
        sotto_ok = successivo is not None and successivo % n == 0
        if self.attesa and not sopra_ok:
            # nome / pezzi / prezzo su tre righe: si decide quando arriva il prezzo
            self.pezzi_attesa = riga
            return
        if sopra_ok and (not sotto_ok or self.convenzione == "dopo"):
            self._applica(_Quantita(float(n), u.lordo // n), u)
            u.fonti.append(riga)
            return
        if sotto_ok and (not sopra_ok or self.convenzione == "prima"):
            self.pezzi_attesa = riga

    # ── sconti e storni ─────────────────────────────────────────────────────
    def _sconto(self, cent: int, fonti: list[_Riga], globale: bool) -> None:
        if cent <= 0 or not self.esito.articoli:
            return                               # prima degli articoli e' rumore dell'intestazione
        u = self.ultimo
        if globale or self.dopo_subtotale or u is None or cent > u.netto:
            self.esito.sconti_totale += cent
            return
        u.sconto += cent
        u.fonti.extend(fonti)

    def _storno(self, chiave: str, cent: int) -> None:
        articoli = self.esito.articoli
        if cent <= 0 or not articoli:
            return
        candidati = [a for a in reversed(articoli) if a.netto == cent]
        scelto = next((a for a in candidati if a.chiave and a.chiave in chiave), None) or (
            candidati[0] if candidati else None
        )
        if scelto is not None:
            articoli.remove(scelto)
            if self.ultimo is scelto:
                self.ultimo, self.adiacente = (articoli[-1] if articoli else None), False
            return
        # storno di un solo pezzo di una riga con piu' pezzi
        parziale = next(
            (a for a in reversed(articoli)
             if a.quantita >= 2 and a.quantita == int(a.quantita) and a.unitario == cent and not a.sconto),
            None,
        )
        if parziale is not None:
            parziale.quantita -= 1
            parziale.lordo -= cent
            return
        self.esito.sconti_totale += cent
        self.esito.storni_non_abbinati += 1


# ═════════════════════════════════════════════════════════════════════════════
# Zona degli articoli, totale, data
# ═════════════════════════════════════════════════════════════════════════════

_INDIRIZZO = (
    r"VIA|VIALE|V\.?LE|PIAZZA|P\.?ZZA|P\.?ZA|PIAZZALE|P\.?LE|CORSO|C\.?SO|LARGO|STRADA|LOCALITA'?|LOC\."
    r"|VICOLO|CONTRADA|C\.?DA|LUNGOMARE|BORGO|GALLERIA|CIRCONVALLAZIONE|TRAVERSA|FRAZIONE|FRAZ\."
    r"|PIAZZETTA|SALITA|S\.?S\.?(?=\s*\d)"
)
_RE_INDIRIZZO = re.compile(rf"(?<![A-Z])(?:{_INDIRIZZO})(?![A-Z])\s*\S")
_RE_INDIRIZZO_INIZIO = re.compile(rf"^\W*(?:{_INDIRIZZO})(?![A-Z])\s*\S")
_RE_CAP_CITTA = re.compile(r"^\W*\d{5}\s+[A-Z]")
_RE_CAP = re.compile(r"(?<![0-9])\d{5}(?![0-9])")
_RE_SEDE_LEGALE = re.compile(r"\bSEDE (LEGALE|LEG|SOCIALE|AMM)")


def _colonna_iva(zona: list[_Riga]) -> None:
    """
    "LATTE PS 1L B 1,29": con gli spazi schiacciati dall'OCR la lettera IVA
    resta attaccata al nome. Se quasi tutte le righe articolo finiscono con un
    codice IVA, quella e' una colonna e si toglie; se capita su una riga sola
    ("VITAMINA C") e' parte del nome e resta.
    """
    articoli = [
        r for r in zona
        if r.tipo == _IMPORTO and r.ha_etichetta and not r.importo.negativo
        and not r.sconto_forte and not r.storno
    ]
    con_codice = []
    for r in articoli:
        m = _RE_COD_IN_CODA.search(r.norm[: r.fine_et])
        if m:
            con_codice.append((r, m.start()))
    if len(con_codice) >= 2 and len(con_codice) * 10 >= len(articoli) * 6:
        for r, taglio in con_codice:
            _imposta_etichetta(r, taglio)


def _zona(righe: list[_Riga]) -> tuple[int, int, int]:
    """(inizio articoli, fine articoli, fine intestazione)."""
    n = len(righe)
    inizio = 0
    fine_intestazione: Optional[int] = None

    primo_totale = next((i for i, r in enumerate(righe) if r.tipo == _TOTALE), n)
    primo_marcatore = next(
        (i for i, r in enumerate(righe[: min(primo_totale, 40)]) if r.tipo == _MARCATORE), None
    )
    if primo_marcatore is not None:
        ultimo = primo_marcatore
        j = primo_marcatore + 1
        while j < n and j - ultimo <= 3:
            if righe[j].tipo == _MARCATORE:
                ultimo = j
            j += 1
        inizio = ultimo + 1
        fine_intestazione = primo_marcatore
    else:
        # Senza "DOCUMENTO COMMERCIALE" l'intestazione finisce al primo articolo:
        # indirizzi e CAP delle prime righe non sono mai articoli.
        for r in righe[:12]:
            if r.tipo not in (_IMPORTO, _TESTO):
                continue
            if _RE_INDIRIZZO_INIZIO.match(r.norm) or _RE_CAP_CITTA.match(r.norm):
                r.tipo = _IGNORA
            elif r.tipo == _IMPORTO and r.ha_etichetta:
                break

    fine = n
    visto = False
    for i in range(inizio, n):
        r = righe[i]
        if r.tipo in (_IMPORTO, _QTA):
            visto = True
        elif visto and (r.tipo == _TOTALE or (r.tipo == _IGNORA and r.chiude)):
            fine = i
            break

    _colonna_iva(righe[inizio:fine])

    # "6X1,50" in fondo a un nome, con il prezzo vero sulla riga dopo: e' testo.
    for i in range(inizio, fine - 1):
        r = righe[i]
        if r.tipo != _IMPORTO or not r.ha_etichetta or not (r.importo.debole or r.importo.incollato):
            continue
        dopo = righe[i + 1]
        if dopo.tipo == _IMPORTO and not dopo.ha_etichetta and not dopo.importo.negativo and not dopo.importo.esse:
            r.tipo, r.importo = _TESTO, None

    return inizio, fine, (fine_intestazione if fine_intestazione is not None else -1)


def _solo_prezzo_positivo(r: _Riga) -> bool:
    return (
        r.tipo == _IMPORTO and not r.ha_etichetta and r.importo is not None
        and not r.importo.negativo and r.importo.cent > 0
    )


def _totale(righe: list[_Riga]) -> Optional[int]:
    """Totale da pagare: vince "TOTALE COMPLESSIVO", poi "TOTALE", poi "IMPORTO PAGATO"."""
    migliore: Optional[tuple[int, int, int]] = None
    n = len(righe)
    for i, r in enumerate(righe):
        if r.tipo != _TOTALE:
            continue
        cent = r.importo.cent if r.importo is not None and not r.importo.negativo else None
        if cent is None:
            cent = _totale_su_altra_riga(righe, i, n)
        if not cent:
            continue
        candidato = (r.rango, i, cent)
        if migliore is None or candidato < migliore:
            migliore = candidato
    return migliore[2] if migliore else None


def _totale_su_altra_riga(righe: list[_Riga], i: int, n: int) -> Optional[int]:
    """
    Il totale stampato senza importo sulla sua riga: o l'importo e' sulla riga
    dopo, oppure l'OCR ha letto prima la colonna delle etichette (SUBTOTALE,
    TOTALE, di cui IVA) e poi quella degli importi, nello stesso ordine.
    """
    senza = lambda r: r.tipo in (_TOTALE, _SUBTOTALE, _IGNORA) and r.importo is None  # noqa: E731
    da = i
    while da > 0 and senza(righe[da - 1]):
        da -= 1
    a = i + 1
    while a < n and senza(righe[a]):
        a += 1
    importi: list[int] = []
    j = a
    while j < n and (righe[j].tipo == _VUOTA or _solo_prezzo_positivo(righe[j])):
        if righe[j].tipo != _VUOTA:
            importi.append(righe[j].importo.cent)
        j += 1
    if len(importi) == a - da:
        return importi[i - da]
    if a == i + 1 and importi:
        return importi[0]
    return None


def _data_scontrino(righe: list[_Riga], oggi: date) -> tuple[Optional[str], Optional[str], bool]:
    """(data ISO, ora HH:MM, c'era una data non credibile)."""
    migliore: Optional[tuple[int, int, _Riga]] = None
    scartata = False
    for r in righe:
        scartata = scartata or r.data_scartata
        d = r.data
        if d is None:
            continue
        if d.giorno.year < ANNO_MINIMO or d.giorno > oggi + timedelta(days=1):
            scartata = True
            continue
        punteggio = (2 if d.ora else 0) - (10 if d.altra else 0)
        candidato = (-punteggio, r.idx, r)
        if migliore is None or candidato[:2] < migliore[:2]:
            migliore = candidato
    if migliore is None:
        return None, None, scartata
    riga = migliore[2]
    ora = riga.data.ora
    if ora is None:
        # l'ora puo' stare sulla riga accanto ("ORA 18:42")
        for vicina in righe[max(0, riga.idx - 1): riga.idx + 2]:
            if vicina is riga or vicina.data is not None:
                continue
            m = re.search(r"(?<![0-9:.,])([01]?\d|2[0-3]):([0-5]\d)(?![0-9])", vicina.norm)
            if m and (len(vicina.chiave) <= 14 or re.search(r"\b(ORA|ORE)\b", vicina.chiave)):
                ora = f"{int(m.group(1)):02d}:{m.group(2)}"
                break
    return riga.data.giorno.isoformat(), ora, scartata


# ═════════════════════════════════════════════════════════════════════════════
# Intestazione: insegna, catena, indirizzo
# ═════════════════════════════════════════════════════════════════════════════

# Slug REALI della tabella `chains` (letti il 2026-11-28). Una catena
# riconosciuta ma assente da qui esce con `chain_slug` nullo.
SLUG_CATALOGO = frozenset({
    "aldi", "carrefour", "conad", "coop", "esselunga", "eurospin", "famila",
    "ilgigante", "iper", "italmark", "lidl", "md", "pam", "penny",
})

# (espressione sulla chiave, insegna, catena, slug, solo in intestazione).
# L'ordine conta: prima le forme piu' specifiche ("IPERCOOP" non e' Iper,
# "EUROSPAR" non e' Eurospin). Le voci "solo in intestazione" sono parole troppo
# corte o comuni per fidarsi quando compaiono in fondo allo scontrino.
_CATENE: list[tuple[re.Pattern, str, str, Optional[str], bool]] = [
    (re.compile(p), insegna, catena, slug, solo_testa)
    for p, insegna, catena, slug, solo_testa in [
        (r"\bIPER ?COOP\b", "Ipercoop", "Coop", "coop", False),
        (r"\b(UNICOOP|NOVACOOP|NOVA COOP|EXTRACOOP|INCOOP|EASYCOOP|EASY COOP)\b", "Coop", "Coop", "coop", False),
        (r"\bCOOP (ALLEANZA|LOMBARDIA|LIGURIA|CENTRO ITALIA|ITALIA|RENO|ADRIATICA|ESTENSE|NORDEST|CONSUMATORI)\b",
         "Coop", "Coop", "coop", False),
        (r"^COOP\b(?! (AGRICOLA|AGR|SOCIALE|SOC|PRODUTTORI|LAVORATORI|PESCATORI|SERVIZI|EDILE|ARL|A R L)\b)",
         "Coop", "Coop", "coop", True),
        (r"\bESSE ?LUNGA\b", "Esselunga", "Esselunga", "esselunga", False),
        (r"\bCONAD CITY\b", "Conad City", "Conad", "conad", False),
        (r"\bCONAD SUPERSTORE\b", "Conad Superstore", "Conad", "conad", False),
        (r"\bSPAZIO CONAD\b", "Spazio Conad", "Conad", "conad", False),
        (r"\bCONAD\b", "Conad", "Conad", "conad", False),
        (r"\bCARREFOUR EXPRESS\b", "Carrefour Express", "Carrefour", "carrefour", False),
        (r"\bCARREFOUR MARKET\b", "Carrefour Market", "Carrefour", "carrefour", False),
        (r"\bCARREFOUR\b", "Carrefour", "Carrefour", "carrefour", False),
        (r"^GS S ?P ?A\b", "Carrefour", "Carrefour", "carrefour", True),
        (r"\bLIDL\b", "Lidl", "Lidl", "lidl", False),
        (r"\bEUROSPAR\b", "Eurospar", "Despar", None, False),
        (r"\bINTERSPAR\b", "Interspar", "Despar", None, False),
        (r"\bDESPAR\b", "Despar", "Despar", None, False),
        (r"\bASPIAG\b", "Despar", "Despar", None, False),
        (r"\bEURO ?SPIN\b", "Eurospin", "Eurospin", "eurospin", False),
        (r"\bSPESA INTELLIGENTE\b", "Eurospin", "Eurospin", "eurospin", False),
        (r"^MD( S ?P ?A\b| DISCOUNT\b| MARKET\b|$)", "MD", "MD", "md", True),
        (r"\bALDI\b", "Aldi", "Aldi", "aldi", False),
        (r"\bPENNY\b", "Penny", "Penny", "penny", False),
        (r"\bPAM PANORAMA\b", "Pam Panorama", "Pam", "pam", False),
        (r"^PANORAMA\b", "Panorama", "Pam", "pam", True),
        (r"\bPAM\b", "Pam", "Pam", "pam", True),
        (r"\bFAMILA\b", "Famila", "Famila", "famila", False),
        (r"\bIPERAL\b", "Iperal", "Iperal", None, False),
        (r"\bIPER LA GRANDE I\b|\bLA GRANDE I\b|\bIPER MONTEBELLO\b|\bFINIPER\b", "Iper", "Iper", "iper", False),
        (r"^IPER$", "Iper", "Iper", "iper", True),
        (r"\bBENNET\b", "Bennet", "Bennet", None, False),
        (r"\bTIGROS\b", "Tigros", "Tigros", None, False),
        (r"\bIL ?GIGANTE\b", "Il Gigante", "Il Gigante", "ilgigante", False),
        (r"\bU2 SUPERMERCATO\b|^U2\b", "U2 Supermercato", "Unes", None, True),
        (r"\bUNES\b", "Unes", "Unes", None, False),
        (r"\bITALMARK\b", "Italmark", "Italmark", "italmark", False),
        (r"\bIN ?S MERCATO\b", "In's Mercato", "In's", None, False),
        (r"\bTODIS\b", "Todis", "Todis", None, False),
        (r"\bCRAI\b", "Crai", "Crai", None, False),
        (r"\bSIGMA\b", "Sigma", "Sigma", None, True),
        (r"\bSELEX\b", "Selex", "Selex", None, False),
        (r"\bALIPER\b|^ALI( SUPERMERCATI| S ?P ?A)\b", "Alì", "Alì", None, True),
        (r"\bTOSANO\b", "Tosano", "Tosano", None, True),
        (r"\bROSSETTO\b", "Rossetto", "Rossetto", None, True),
        (r"\bMIGROSS\b", "Migross", "Migross", None, False),
        (r"\bMERCATO (EXTRA|BIG|LOCAL)\b", "Mercatò", "Mercatò", None, True),
        (r"\bEMISFERO\b", "Emisfero", "Emisfero", None, True),
        (r"\bDECO\b", "Decò", "Decò", None, True),
        (r"\bSISA\b", "Sisa", "Sisa", None, True),
        (r"\bBASKO\b", "Basko", "Basko", None, False),
        (r"\bPRIX\b", "Prix", "Prix", None, True),
        (r"\bNATURASI\b|\bNATURA SI\b", "NaturaSì", "NaturaSì", None, False),
    ]
]


def _catena_di(chiave: str, in_testa: bool) -> Optional[tuple[str, str, Optional[str]]]:
    for regola, insegna, catena, slug, solo_testa in _CATENE:
        if solo_testa and not in_testa:
            continue
        if regola.search(chiave):
            return insegna, catena, (slug if slug in SLUG_CATALOGO else None)
    return None


def _indirizzo(testa: list[_Riga]) -> Optional[str]:
    """
    Indirizzo del punto vendita. Se ce ne sono due, il primo e' di solito la
    sede legale e il secondo il negozio: si scartano quelli dichiarati "sede
    legale" e si tiene l'ultimo.
    """
    trovato: Optional[str] = None
    for pos, r in enumerate(testa):
        if r.tipo in (_VUOTA, _MARCATORE) or _RE_SEDE_LEGALE.search(r.chiave):
            continue
        m = _RE_INDIRIZZO.search(r.norm)
        if not m:
            continue
        indirizzo = re.sub(r"\s+", " ", r.testo[m.start():]).strip(_BORDI_NOME)
        if not _RE_CAP.search(indirizzo) and pos + 1 < len(testa):
            dopo = testa[pos + 1]
            if _RE_CAP_CITTA.match(dopo.norm) and len(dopo.testo) <= 60:
                indirizzo += ", " + re.sub(r"\s+", " ", dopo.testo).strip(_BORDI_NOME)
        if len(indirizzo) >= 6:
            trovato = indirizzo[:160]
    return trovato


def _intestazione(righe: list[_Riga], fine: int, indici_articoli: set[int]) -> dict:
    testa = righe[:fine]
    catena = None
    for r in testa:
        if r.tipo == _VUOTA:
            continue
        catena = _catena_di(r.chiave, in_testa=True)
        if catena:
            break
    if catena is None:
        # In fondo allo scontrino il nome torna spesso (sito, saluto, tessera).
        for r in righe[fine:]:
            if r.tipo == _VUOTA or r.idx in indici_articoli:
                continue
            catena = _catena_di(r.chiave, in_testa=False)
            if catena:
                break

    nome_negozio: Optional[str] = catena[0] if catena else None
    if nome_negozio is None:
        for r in testa[:8]:
            if r.tipo not in (_TESTO, _IMPORTO) or r.data is not None:
                continue
            if _RE_INDIRIZZO_INIZIO.match(r.norm) or _RE_CAP_CITTA.match(r.norm):
                continue
            pulito = re.sub(r"\s+", " ", r.testo).strip(_BORDI_NOME)
            if sum(1 for c in r.norm if "A" <= c <= "Z") >= 3:
                nome_negozio = pulito[:80]
                break

    return {
        "store_name": nome_negozio,
        "store_address": _indirizzo(testa),
        "store_chain": catena[1] if catena else None,
        "chain_slug": catena[2] if catena else None,
    }


# ═════════════════════════════════════════════════════════════════════════════
# Funzione pubblica
# ═════════════════════════════════════════════════════════════════════════════

def _vuoto(avvisi: list[str]) -> dict:
    return {
        "store_name": None, "store_address": None, "store_chain": None, "chain_slug": None,
        "purchase_date": None, "purchase_time": None, "total_amount": None,
        "items": [], "items_count": 0, "sum_items": 0.0,
        "total_check": "unknown", "warnings": avvisi, "parser_version": PARSER_VERSION,
    }


def _articolo_in_uscita(a: _Articolo) -> dict:
    quantita: Any = a.quantita
    if quantita == int(quantita):
        quantita = int(quantita)
    unitario = a.unitario if a.unitario is not None else a.lordo
    return {
        "name": a.nome,
        "quantity": quantita,
        "unit_price": _euro(unitario),
        "total_price": _euro(a.netto),
        "discount": _euro(a.sconto),
        "raw": "\n".join(r.raw for r in sorted(a.fonti, key=lambda r: r.idx)),
        "kind": a.tipo,
        "barcode": a.barcode,
    }


def _interpreta(lines: Any, oggi: Optional[date]) -> dict:
    testi, tagliato = _prepara(lines)
    righe = [_analizza_riga(i, t) for i, t in enumerate(testi)]
    if not any(r.tipo != _VUOTA for r in righe):
        return _vuoto(["Non ho trovato testo leggibile: rifai la foto con piu' luce e lo scontrino ben disteso."])

    inizio, fine, fine_testa = _zona(righe)
    esito = _Assemblatore(righe, inizio, fine).esegui()
    articoli = esito.articoli

    if fine_testa < 0:
        fine_testa = esito.primo_indice if esito.primo_indice is not None else min(len(righe), 12)
    intestazione = _intestazione(righe, fine_testa, {a.indice for a in articoli})

    totale = _totale(righe)
    data_iso, ora, data_dubbia = _data_scontrino(righe, oggi or date.today())

    somma = sum(a.netto for a in articoli)
    atteso = somma - esito.sconti_totale
    if totale is None or not articoli:
        controllo = "unknown"
    elif abs(atteso - totale) <= TOLLERANZA_TOTALE_CENT:
        controllo = "ok"
    else:
        controllo = "mismatch"

    avvisi: list[str] = []
    if tagliato:
        avvisi.append(f"Testo troppo lungo: ho letto solo le prime {MAX_RIGHE} righe.")
    if not articoli:
        avvisi.append("Non ho riconosciuto nessun articolo: rifai la foto piu' da vicino e con piu' luce.")
    elif esito.orfane >= max(2, -(-len(articoli) // 3)):
        avvisi.append(
            f"Poche righe leggibili: {esito.orfane} righe non sono chiare, controlla che non manchi nessun articolo."
        )
    if esito.incerto:
        avvisi.append("Nomi e prezzi erano su righe separate: controlla che ogni prezzo sia accanto al suo articolo.")
    if totale is None:
        avvisi.append("Non ho trovato il totale dello scontrino.")
    elif controllo == "mismatch":
        cosa = "La somma degli articoli, tolti gli sconti sul totale," if esito.sconti_totale else "La somma degli articoli"
        avvisi.append(
            f"{cosa} ({_formato(atteso)} EUR) e' diversa dal totale dello scontrino "
            f"({_formato(totale)} EUR): controlla le righe."
        )
    if esito.sconti_totale:
        avvisi.append(
            f"Ci sono sconti sul totale ({_formato(esito.sconti_totale)} EUR) che non appartengono a un singolo articolo."
        )
    if esito.storni_non_abbinati:
        avvisi.append("C'e' una riga di storno che non sono riuscito ad abbinare a un articolo.")
    if data_iso is None:
        avvisi.append(
            "La data letta non e' credibile: inseriscila a mano." if data_dubbia
            else "Non ho trovato la data dello scontrino."
        )
    if intestazione["store_chain"] is None:
        avvisi.append("Non ho riconosciuto il supermercato.")

    return {
        **intestazione,
        "purchase_date": data_iso,
        "purchase_time": ora if data_iso else None,
        "total_amount": _euro(totale) if totale is not None else None,
        "items": [_articolo_in_uscita(a) for a in articoli],
        "items_count": len(articoli),
        "sum_items": _euro(somma),
        "total_check": controllo,
        "warnings": avvisi,
        "parser_version": PARSER_VERSION,
    }


def parse_receipt_text(lines: Any, oggi: Optional[date] = None) -> dict:
    """
    Interpreta le righe di uno scontrino (lista di stringhe in ordine di
    lettura, oppure un testo unico separato da a-capo).

    Restituisce il dizionario del contratto 5.3 senza la parte di catalogo
    (`matched_product`, `match_confidence`), che aggiunge l'endpoint. Non
    solleva eccezioni: nel caso peggiore restituisce uno scontrino vuoto con
    un avviso.

    `oggi` serve solo a scartare le date nel futuro (nei test si passa fissa).
    """
    try:
        return _interpreta(lines, oggi)
    except Exception:  # noqa: BLE001 - mai un errore verso il client per un testo strano
        return _vuoto(["Non sono riuscito a leggere questo scontrino."])
