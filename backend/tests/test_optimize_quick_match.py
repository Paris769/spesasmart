"""optimize-quick: la voce deve trovare il prodotto che E' quello chiesto.

Qui si provano le parti in Python del match (parole, espressioni regolari,
classe del candidato, ordinamento): le stesse espressioni che la query passa a
Postgres, rilette con `re` (in Postgres il confine di parola e' \\y, in Python
\\b). I nomi dei prodotti sono quelli veri visti a Crema il 2026-12-05.
Nessun database (vedi conftest.py).
"""
import re

import pytest

from app.api.v1.endpoints import lists


# ── Le stesse regole della query, in Python ─────────────────────────────────

def _py(posix: str) -> str:
    """Da espressione regolare di Postgres a quella di Python."""
    return (
        posix.replace("[^[:alnum:]_]", r"[^\w]")
        .replace("[[:space:][:punct:]]", r"[\s\W_]")
        .replace("[[:alnum:]_]", r"\w")
        .replace(r"\y", r"\b")
    )


def _norm(testo: str) -> str:
    """Quello che fa _norm_sql: minuscolo, senza accenti, "extravergine" unito."""
    testo = testo.lower().translate(str.maketrans(lists._ACCENTATE, lists._SENZA_ACCENTO))
    return re.sub(r"extra[ -]vergine", "extravergine", testo)


def _trova(posix: str, testo: str) -> bool:
    return re.search(_py(posix), testo) is not None


def _candidato(voce: str, nome: str, marca: str = ""):
    """(classe, match_rank) come li calcola _quick_item_sql, oppure None se scartato."""
    p = lists._parametri_testo(voce.strip().lower())
    nome_n, marca_n = _norm(nome), _norm(marca)
    tutto = f"{nome_n} {marca_n}"
    parole = set(re.findall(r"[a-z0-9]+", tutto))
    accettato = (
        _trova(p["q_word_re"], nome_n) or _trova(p["q_word_re"], marca_n)
        or set(p["q_tsquery"].split()) <= parole
    )
    if not accettato:
        return None
    if p["has_irrelevant"] and _trova(p["irrelevant_re"], tutto):
        return None
    if p["has_required"] and not _trova(p["required_re"], tutto):
        return None
    prima = re.search(_py(p["head_prefix_re"]), nome_n) if p["has_head"] else None
    if prima and _trova(p["marker_re"], prima.group(1)):
        classe = 0
    elif p["has_variant"] and _trova(p["variant_re"], nome_n):
        classe = 1
    else:
        classe = 2
    if _trova(p["q_pure_re"], nome_n):
        rank = 10
    elif _trova(p["q_start_re"], nome_n):
        rank = 9
    elif _trova(p["q_word_re"], nome_n):
        rank = 8
    elif _trova(p["q_word_re"], marca_n):
        rank = 7
    else:
        rank = 6
    return classe, rank


def _scelto(voce: str, scaffale: list[tuple]) -> str | None:
    """Il prodotto che un negozio con questo scaffale darebbe per la voce.

    scaffale: (nome, marca, prezzo). Come la query: via i derivati se c'e'
    altro, poi classe, pertinenza e solo alla fine il prezzo.
    """
    candidati = []
    for nome, marca, prezzo in scaffale:
        esito = _candidato(voce, nome, marca)
        if esito:
            candidati.append((esito[0], esito[1], prezzo, nome))
    if any(c[0] > 0 for c in candidati):
        candidati = [c for c in candidati if c[0] > 0]
    if not candidati:
        return None
    return min(candidati, key=lambda c: (-c[0], -c[1], c[2], c[3]))[3]


# ── Parole della voce ───────────────────────────────────────────────────────

@pytest.mark.parametrize("voce,parole,chiave,testa", [
    ("uova", ["uova"], ["uova"], "uova"),
    ("Uova Le Naturelle", ["uova", "le", "naturelle"], ["uova", "naturelle"], "uova"),
    # L'apostrofo separa: "all" e' una parola vuota, "d" e' troppo corta.
    ("tonno all'olio d'oliva Rio Mare", ["tonno", "all", "olio", "oliva", "rio", "mare"],
     ["tonno", "olio", "oliva", "rio", "mare"], "tonno"),
    ("caffè lavazza", ["caffe", "lavazza"], ["caffe", "lavazza"], "caffe"),
    ("passata di pomodoro", ["passata", "di", "pomodoro"], ["passata", "pomodoro"], "passata"),
    ("olio extra vergine", ["olio", "extravergine"], ["olio", "extravergine"], "olio"),
    ("olio extra-vergine", ["olio", "extravergine"], ["olio", "extravergine"], "olio"),
    ("6 uova", ["uova"], ["uova"], "uova"),
    ("la molisana spaghetti", ["la", "molisana", "spaghetti"], ["molisana", "spaghetti"], "molisana"),
    # Voce che comincia da un marcatore: non si puo' dire quale sia il prodotto.
    ("senza glutine pasta", ["senza", "glutine", "pasta"], ["senza", "glutine", "pasta"], None),
    ("al naturale", ["al", "naturale"], ["naturale"], None),
    # Solo parole vuote: restano tutte, meglio rigidi che vuoti.
    ("di la", ["di", "la"], ["di", "la"], None),
])
def test_parole_chiave_e_testa(voce, parole, chiave, testa):
    assert lists._search_tokens(voce) == parole
    assert lists._parole_chiave(voce) == chiave
    assert lists._testa(voce) == testa
    assert lists._has_head(voce) is (testa is not None)


def test_il_full_text_chiede_solo_le_parole_chiave():
    p = lists._parametri_testo("tonno all'olio d'oliva rio mare")
    assert p["q_tsquery"] == "tonno olio oliva rio mare"
    # "Tonno IN olio DI oliva": senza "all" nel nome, e si trova lo stesso.
    assert _candidato("tonno all'olio d'oliva rio mare", "Rio Mare Tonno in Olio di Oliva 80 g") == (2, 6)
    assert lists._parametri_testo("di la")["q_tsquery"] == "di la"


def test_gli_accenti_si_tolgono_dopo_il_prefiltro_non_dentro():
    assert len(lists._ACCENTATE) == len(lists._SENZA_ACCENTO) == len(set(lists._ACCENTATE))
    assert lists._ACCENTATE == lists._ACCENTATE.lower() and lists._SENZA_ACCENTO.isascii()
    assert f"translate(lower(x), '{lists._ACCENTATE}', '{lists._SENZA_ACCENTO}')" in lists._norm_sql("x")
    assert _norm("CAFFÈ Qualità Rossa") == "caffe qualita rossa"
    assert _norm("Olio Extra Vergine / extra-vergine") == "olio extravergine / extravergine"
    # Il prefiltro gira su TUTTO il catalogo: la traduzione degli accenti li'
    # costa troppo (misurato: 8 volte tanto) e non ci deve finire.
    assert not set(lists._ACCENTATE) & set(lists._PREFILTER_SQL)
    # In tutta la query il testo confrontato e' quello ripulito.
    sql = lists._QUICK_ITEM_SQL.text
    assert "lower(p.name)" not in sql and "p.nome_n ~ :q_word_re" in sql
    assert "to_tsvector('simple', p.nome_n || ' ' || p.marca_n)" in sql


@pytest.mark.parametrize("voce,nome", [
    ("lavazza qualita rossa", "Lavazza Qualità Rossa Caffè Macinato 250 g"),
    ("qualita rossa", "LAVAZZA QUALITÀ ROSSA"),
    ("caffe", "Caffè Macinato"), ("caffe", "Caffe' Macinato"), ("ragu", "Ragù alla bolognese"),
    ("te", "Tè verde in filtri"), ("pure", "Purè di patate"), ("yogurt muller", "Müller Yogurt Bianco"),
    ("muller", "Müller Yogurt Bianco"), ("olio extravergine", "Olio Extra Vergine di Oliva"),
])
def test_il_prefiltro_trova_anche_i_nomi_con_l_accento(voce, nome):
    # Il prefiltro vede il nome CON gli accenti, abbassato solo nelle lettere A-Z.
    testo = "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in nome)
    assert lists._prefilter_like(voce).strip("%") in testo
    assert _candidato(voce, nome) is not None


# ── Accenti: "caffe lavazza" non era trovata ────────────────────────────────

@pytest.mark.parametrize("voce", ["caffe lavazza", "caffè lavazza", "Caffe' Lavazza", "lavazza qualita rossa", "lavazza qualità rossa"])
def test_gli_accenti_non_contano(voce):
    assert _candidato(voce, "Lavazza Qualità Rossa Caffè Macinato 250 g", "Lavazza") is not None


def test_caffe_macinato_e_non_capsule_o_compatibili():
    scaffale = [
        ("Sperlari Lavazza Caramelle Dure Con Ripieno Al Caffè 150 g", "Sperlari", 1.85),
        ("Caffè Vergnano 1882 Napoli Capsule Compatibili Lavazza a Modo Mio* 16 x 7,5 g", "Caffè Vergnano 1882", 4.91),
        ("Lavazza Qualità Rossa Capsule Caffè Compatibili Nespresso* Original 10 Caps 57g", "Lavazza", 4.19),
        ("Lavazza Decaf Intenso Caffè Macinato 250 g", "Lavazza", 4.92),
        ("Lavazza Qualità Rossa Caffè Macinato 250 g", "Lavazza", 6.90),
        ("Lavazza Qualità Oro Caffè Macinato 250 g", "Lavazza", 9.45),
    ]
    assert _scelto("caffe lavazza", scaffale) == "Lavazza Qualità Rossa Caffè Macinato 250 g"
    assert _scelto("lavazza qualita rossa", scaffale) == "Lavazza Qualità Rossa Caffè Macinato 250 g"
    # Chi vuole le capsule o il decaffeinato lo scrive, e li trova.
    assert _scelto("capsule lavazza qualita rossa", scaffale).startswith("Lavazza Qualità Rossa Capsule")
    assert _scelto("caffe lavazza decaf", scaffale) == "Lavazza Decaf Intenso Caffè Macinato 250 g"


# ── Derivati: la testa della voce dopo un marcatore ─────────────────────────

@pytest.mark.parametrize("voce,nome,classe", [
    ("olio extravergine", "Mulino Bianco Tigelle Con Olio Extravergine Di Oliva 210g", 0),
    ("olio extravergine", "Olio Extra Vergine Di Oliva Biologico 750ml", 2),
    ("olio extra vergine", "OLIO EXTRAVERGINE DI OLIVA ITALIANO BIO RANIERI CL.75", 2),
    ("olio di oliva", "Rio Mare Tonno All'Olio Di Oliva 3 x 80 g", 0),
    ("latte", "Biscotti al latte", 0),
    ("latte", "Latte Milano Latte Fresco Parzialmente Scremato 500 Ml", 2),
    # Vale la prima volta che la testa compare.
    ("latte", "Latte con cacao e latte", 1),
    ("zucchero", "Pepsi Zero Zucchero 330 Ml", 0),
    ("parmigiano reggiano", "Parmareggio L'ABC Della Merenda Con Parmigiano Reggiano", 0),
    ("parmigiano reggiano", "Parmigiano Reggiano DOP 12 mesi", 2),
    ("uova", "Mulino Bianco Tarallucci Biscotti Con Uova Fresche 100% Italiane 350g", None),  # esclusione "biscott*"
    ("uova", "Campiello è Il Novellino Light Senza Latte e Uova 350 g", 0),
    ("uova", "Le Chat Excellence Adult Salmone Con Riso, Uova, Mela 1,5 Kg", None),
    # Voce non prima di un elenco: dopo "e" o dopo una virgola.
    ("prosciutto cotto", "Esselunga 4 Crêpes mozzarella e prosciutto cotto surgelate 250 g", 0),
    ("prosciutto cotto", "Gardani Prosciutto Cotto Praga 100g", 2),
    ("mela", "Special Dog Pollo, Mela 400 g", 0),
    # La struttura con il marcatore l'ha scritta l'utente: non e' un derivato.
    ("tonno all'olio d'oliva rio mare", "Rio Mare Tonno All'Olio Di Oliva 3 x 80 g", 2),
    ("biscotti al latte", "Biscotti al latte", 2),
    # La testa sta solo nella marca: non si puo' dire derivato.
    ("barilla fusilli", "Fusilli N.98 500g", 2),
    ("pasta barilla fusilli", "Barilla Pasta Fusilli N.98 500g", 2),
])
def test_classe_derivato(voce, nome, classe):
    marca = "Barilla" if "barilla" in voce else ""
    esito = _candidato(voce, nome, marca)
    assert (esito[0] if esito else None) == classe


def test_senza_testa_nessun_derivato():
    p = lists._parametri_testo("senza glutine pasta")
    assert p["has_head"] is False and p["head_prefix_re"] == r"$^"
    assert _candidato("senza glutine pasta", "Pasta Senza Glutine Fusilli 400 g")[0] == 2


# ── Varianti non chieste ────────────────────────────────────────────────────

@pytest.mark.parametrize("voce,nome,classe", [
    ("coca cola", "Coca Cola Zero Caffeina Zero Zuccheri PET 1,5 L", 1),
    ("coca cola", "Coca-Cola Original PET 45 Cl", 2),
    ("coca cola zero", "Coca Cola Zero Caffeina Zero Zuccheri PET 1,5 L", 2),
    ("mozzarella santa lucia", "Galbani Santa Lucia Mozzarella Senza Lattosio 100 g", 1),
    # "senza" prima della testa: per chi non l'ha chiesto e' un derivato...
    ("mozzarella santa lucia", "Galbani Santa Lucia La Senza Lattosio Mozzarella 100 g", 0),
    # ...per chi l'ha scritto e' il prodotto.
    ("mozzarella senza lattosio", "Galbani Santa Lucia La Senza Lattosio Mozzarella 100 g", 2),
    ("tonno rio mare", "Rio Mare Trancetti Di Tonno Sottovuoto Con Un Filo Di Olio Di Oliva 70 G", 1),
    ("tonno rio mare", "Rio Mare Tonno Al Naturale 2 x 80 g", 2),
    ("caffe lavazza", "Lavazza Decaf Classico Caffè Macinato 250 g", 1),
    ("caffe decaffeinato lavazza", "Lavazza Decaffeinato Caffè Macinato 250 g", 2),
    ("pasta", "Barilla Pasta Integrale Penne 500 g", 1),
    ("pasta integrale", "Barilla Pasta Integrale Penne 500 g", 2),
    ("biscotti mulino bianco", "Mulino Bianco Baiocchi Biscotti Snack Farciti Con Crema Alla Nocciola e Cacao 168g", 1),
    # "per" che lega due parole chieste non aggiunge una variante.
    ("detersivo piatti", "Svelto Detersivo per Piatti Limone 1 l", 2),
    ("detersivo piatti", "Detersivo Piatti con Aceto 1 l", 1),
])
def test_classe_variante(voce, nome, classe):
    assert _candidato(voce, nome)[0] == classe


def test_variante_scritta_dall_utente_esce_dalla_regola():
    def parole(voce):   # le parole intere e gli inizi di parola che contano come variante
        regex = lists._variant_regex(voce)
        return regex.split(r")\y(?!")[0], regex.rsplit("|(", 1)[1]

    assert "zero" not in parole("coca cola zero")[0] and "zero" in parole("coca cola")[0]
    assert "integral" not in parole("pasta integrale")[1] and "integral" in parole("pasta")[1]
    assert "decaf" not in parole("caffe decaffeinato")[1]
    assert "decaf" not in parole("lavazza decaf")[1]
    assert "senza" in lists._variant_regex("pasta") and lists._has_variant("pasta")


# ── Il nome e' solo la voce: "Nutella 750 g" ────────────────────────────────

@pytest.mark.parametrize("voce,nome,rank", [
    ("nutella", "Nutella 750 g", 10),
    ("nutella", "Nutella 220 g", 10),
    ("banane", "Banane", 10),
    ("burro", "Burro 250 g", 10),
    ("coca cola", "Coca-Cola 1,5 L", 10),
    ("nutella", "Nutella Food Service 3 Kg", 9),
    ("burro", "Burro Valsesia 125g", 9),
    ("latte milano", "Centrale del Latte Milano Latte UHT Intero 500 ml", 8),
    ("uova", "Selex 6 Uova Fresche Medie da Allevamento a Terra Categoria A", 8),
    ("tonno rio mare", "Rio Mare Tonno Al Naturale 2 x 80 g", 6),
])
def test_match_rank(voce, nome, rank):
    assert _candidato(voce, nome)[1] == rank


def test_marca_nel_nome_o_nella_colonna_marca():
    # La marca puo' stare solo nella sua colonna: le parole ci sono lo stesso.
    assert _candidato("fusilli barilla", "Fusilli N.98 500g", "Barilla") == (2, 6)
    assert _candidato("fusilli barilla", "Fusilli N.98 500g", "De Cecco") is None
    assert _candidato("mulino bianco", "Macine 350 g", "Mulino Bianco") == (2, 7)


# ── I casi segnalati dal titolare: lo scaffale vero, il prodotto giusto ─────

UOVA = [
    ("Le Naturelle 2 Uova Sode Sgusciate 80 g", "Le Naturelle", 0.99),
    ("Esselunga Maionese senza uova con proteine vegetali 100% vegetale 143 g", "Esselunga", 1.29),
    ("Selex 6 Uova Fresche Medie da Allevamento a Terra Categoria A", "Selex", 1.39),
    ("Le Naturelle 4 Uova Fresche Da Allevamento a Terra 220 g", "Le Naturelle", 1.72),
    ("Selex Tramezzini Farciti Uova Sode, Maionese e Tonno 2x75 g", "Selex", 1.99),
    ("Mulino Bianco Tarallucci Biscotti Con Uova Fresche 100% Italiane 350g", "Mulino Bianco", 2.05),
    ("Kinder Joy One Piece 2 Uova Con Sorpresa 40 g", "Kinder Joy", 3.59),
    ("Luciana Mosconi Fettuccine Specialità Di Farro Integrale e Uova Fresche 250 g", "Luciana Mosconi", 3.77),
    ("Norita Uova di Lompo Nere 80 g", "Norita", 4.49),
    ("Le Chat Excellence Adult Pollo con riso, uova, mela 1,5 kg", "Le Chat Excellence", 11.44),
]
NUTELLA = [
    ("Nutella Biscuits 3 Pezzi 41,4 g", "Nutella", 1.09),
    ("Nutella B-ready 2 x 22 g", "Nutella", 1.35),
    ("Nutella 6 x 15 g", "Nutella", 1.69),
    ("Nutella & Go! 48 g", "Nutella", 2.01),
    ("Nutella 220 g", "Nutella", 3.19),
    ("Nutella Cookies 7 Pezzi 196 g", "Nutella", 3.79),
    ("Nutella Crêpe 6 x 40 g", "Nutella", 4.99),
    ("Nutella Gelato 230 g", "Nutella", 4.99),
    ("Nutella 750 g", "Nutella", 6.49),
]
TONNO = [
    ("Rio Mare Paté Tonno 100 g", "Rio Mare", 1.99),
    ("Rio Mare Trancetti Di Tonno Sottovuoto Con Un Filo Di Olio Di Oliva 70 G", "Rio Mare", 2.79),
    ("Rio Mare Tonno Per Pasta Alla Puttanesca 160 g", "Rio Mare", 3.45),
    ("Rio Mare Insalatissime Mais e Tonno 160 g", "Rio Mare", 2.49),
    ("Rio Mare Tonno Al Naturale 2 x 80 g + 1 Gratis", "Rio Mare", 3.98),
    ("Rio Mare Tonno All'Olio Extra Vergine Di Oliva 3 x 65 g", "Rio Mare", 4.92),
]
PIATTI = [
    ("Fairy Pastiglie Lavastoviglie Platinum Plus All In One, Detersivo Piatti Limone, 19 Capsule 295 g", "Fairy", 7.79),
    ("Svelto Detersivo Piatti Limone 930 ml", "Svelto", 1.29),
]


@pytest.mark.parametrize("voce,scaffale,atteso", [
    ("uova", UOVA, "Selex 6 Uova Fresche Medie da Allevamento a Terra Categoria A"),
    ("uova le naturelle", UOVA, "Le Naturelle 4 Uova Fresche Da Allevamento a Terra 220 g"),
    ("nutella", NUTELLA, "Nutella 220 g"),
    ("tonno Rio Mare", TONNO, "Rio Mare Tonno Al Naturale 2 x 80 g + 1 Gratis"),
    ("tonno all'olio d'oliva Rio Mare", TONNO, "Rio Mare Tonno All'Olio Extra Vergine Di Oliva 3 x 65 g"),
    ("detersivo piatti", PIATTI, "Svelto Detersivo Piatti Limone 930 ml"),
    ("olio extravergine", [
        ("Mulino Bianco Tigelle Con Olio Extravergine Di Oliva 210g", "Mulino Bianco", 2.19),
        ("Olio extra vergine d'oliva Sabina DOP Colle dei Frati 0,75 L", "", 12.99),
    ], "Olio extra vergine d'oliva Sabina DOP Colle dei Frati 0,75 L"),
    ("zucchero", [("Pepsi Zero Zucchero 330 Ml", "Pepsi", 0.59), ("Eridania Zucchero Classico 1 kg", "Eridania", 1.39)],
     "Eridania Zucchero Classico 1 kg"),
    ("banane", [("Banane a Fette Essiccate e Zuccherate 150g", "", 1.99), ("Banane Vassoio 700g = 4 pz ca.", "", 2.28)],
     "Banane Vassoio 700g = 4 pz ca."),
])
def test_il_prodotto_giusto_non_il_piu_economico(voce, scaffale, atteso):
    assert _scelto(voce, scaffale) == atteso


def test_un_termine_scritto_dall_utente_non_viene_mai_escluso():
    assert _scelto("uova sode", UOVA) == "Le Naturelle 2 Uova Sode Sgusciate 80 g"
    assert _scelto("nutella biscuits", NUTELLA) == "Nutella Biscuits 3 Pezzi 41,4 g"
    assert _scelto("nutella b-ready", NUTELLA) == "Nutella B-ready 2 x 22 g"
    assert _scelto("pastiglie lavastoviglie detersivo piatti", PIATTI).startswith("Fairy Pastiglie")
    assert _scelto("tonno per pasta rio mare", TONNO) == "Rio Mare Tonno Per Pasta Alla Puttanesca 160 g"
    assert _scelto("tonno rio mare pate", TONNO) == "Rio Mare Paté Tonno 100 g"


def test_il_derivato_resta_se_in_zona_non_c_e_altro():
    # Tra i candidati ci sono solo derivati: meglio quelli di niente.
    solo_derivati = [("Biscotti al pistacchio 200 g", "", 2.50), ("Crema al pistacchio 180 g", "", 3.90)]
    assert _scelto("pistacchio", solo_derivati) == "Biscotti al pistacchio 200 g"
    assert _scelto("pistacchio", solo_derivati + [("Pistacchio Sgusciato 100 g", "", 4.50)]) == "Pistacchio Sgusciato 100 g"


def test_le_voci_che_gia_andavano_bene_non_cambiano():
    assert _scelto("latte", [
        ("Latte Milano Latte Fresco Parzialmente Scremato 500 Ml", "Latte Milano", 0.97),
        ("Latte Detergente Corpo 200 ml", "", 0.90),
        ("Mulino Bianco Biscotti al latte 350 g", "Mulino Bianco", 0.80),
    ]) == "Latte Milano Latte Fresco Parzialmente Scremato 500 Ml"
    assert _scelto("pasta Barilla fusilli", [
        ("Barilla Pasta Fusilli N.98 500g", "Barilla", 1.05),
        ("Barilla Sugo per Pasta Fusilli e Penne 400 g", "Barilla", 0.95),
    ]) == "Barilla Pasta Fusilli N.98 500g"
    assert _scelto("kefir yomo", [("Yomo Kefir Bianco Naturale 480 g", "Yomo", 1.49)]) is not None
    assert _scelto("passata mutti", [("Mutti Passata Mutti Di Pomodoro 560 g", "Mutti", 1.89)]) is not None
    assert _scelto("acqua san benedetto", [("San Benedetto Acqua Naturale Benedicta Ecogreen Easy 1L", "San Benedetto", 0.38)]) is not None
    assert _scelto("pane", [("Pane Baguette 290 g", "", 0.55)]) == "Pane Baguette 290 g"


# ── La query: classe prima del prezzo, derivati solo in mancanza d'altro ────

@pytest.mark.parametrize("query", ["_QUICK_ITEM_SQL", "_QUICK_ITEM_IDS_SQL", "_QUICK_ITEM_ZONA_SQL", "_QUICK_ITEM_IDS_ZONA_SQL"])
def test_la_query_ordina_per_classe_e_pertinenza_prima_del_prezzo(query):
    sql = " ".join(getattr(lists, query).text.split())
    # Tra i candidati (prima del taglio) e nella scelta per negozio.
    assert "ORDER BY classe DESC, match_rank DESC, similarity(p.name, :q) DESC" in sql
    assert "ORDER BY s.id, p.classe DESC, p.match_rank DESC," in sql
    assert sql.rindex("p.match_rank DESC,") < sql.rindex("pr.price ASC")
    assert "AND (p.classe > 0 OR NOT EXISTS (SELECT 1 FROM candidates altri WHERE altri.classe > 0))" in sql
    assert "WHEN :has_head AND substring(p.nome_n from :head_prefix_re) ~ :marker_re THEN 0" in sql
    assert "WHEN :has_variant AND p.nome_n ~ :variant_re THEN 1" in sql


def test_i_parametri_dipendono_solo_dalla_voce_ripulita():
    # La chiave di cache e' la voce ripulita e in minuscolo: da quella deve
    # derivare tutto quello che il match usa.
    a, b = lists._parametri_testo("uova le naturelle"), lists._parametri_testo("uova le naturelle")
    assert a == b and a["marker_re"] == lists._marker_regex("uova le naturelle")
    assert set(a) == set(lists._QUICK_ITEM_SQL.compile().params) - set(lists._contesto_zona(45.0, 9.0, 5000.0, False)[0])
    # Le espressioni sono scritte per Postgres e si leggono anche in Python.
    for chiave, valore in lists._parametri_testo("tonno all'olio d'oliva rio mare").items():
        if chiave.endswith("_re"):
            re.compile(_py(valore))
