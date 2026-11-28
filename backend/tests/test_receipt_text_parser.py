"""Parser del testo degli scontrini: scontrini interi, una regola alla volta, robustezza.

Gli scontrini sono SINTETICI: riprendono la forma del "documento commerciale"
italiano e le abitudini delle casse (IVA in colonna o in lettera, quantita'
sopra o sotto l'articolo, sconti con il segno davanti o dietro), ma non sono
copiati da scontrini veri. Servono a fissare le regole; la taratura sui
formati reali va fatta con foto vere.
"""
import json
import random
from datetime import date

import pytest

from app.services import receipt_text_parser as parser
from app.services.receipt_text_parser import parse_receipt_text

OGGI = date(2026, 11, 28)

CHIAVI_SCONTRINO = {
    "store_name", "store_address", "store_chain", "chain_slug", "purchase_date", "purchase_time",
    "total_amount", "items", "items_count", "sum_items", "total_check", "warnings", "parser_version",
}
# I campi del contratto 5.3 per un articolo (senza la parte di catalogo, che
# aggiunge l'endpoint) piu' i due di servizio: `kind` e `barcode`.
CHIAVI_ARTICOLO = {"name", "quantity", "unit_price", "total_price", "discount", "raw", "kind", "barcode"}


def leggi(testo: str) -> dict:
    return parse_receipt_text(testo.strip("\n").split("\n"), oggi=OGGI)


def corpo(*righe: str) -> dict:
    """Uno scontrino minimo attorno alle righe da provare."""
    return parse_receipt_text(["DOCUMENTO COMMERCIALE", *righe], oggi=OGGI)


def voci(out: dict) -> list[tuple]:
    return [(a["name"], a["quantity"], a["unit_price"], a["total_price"], a["discount"]) for a in out["items"]]


def nomi(out: dict) -> list[str]:
    return [a["name"] for a in out["items"]]


# ═════════════════════════════════════════════════════════════════════════════
# Scontrini interi, una catena per volta
# ═════════════════════════════════════════════════════════════════════════════

ESSELUNGA = """
        ESSELUNGA S.P.A.
 VIA GIAMBOLOGNA 1 - LIMITO DI PIOLTELLO (MI)
        P.IVA 04916380159
   ESSELUNGA DI VIALE PAPINIANO
   VIALE PAPINIANO 27 - 20123 MILANO
        TEL. 02 4801234

      DOCUMENTO COMMERCIALE
     di vendita o prestazione

DESCRIZIONE              IVA    Prezzo(€)
LATTE PS ESSELUNGA 1L   4,00%       1,09
BANANE CHIQUITA         4,00%       1,65
0,916 kg x 1,80 €/kg
2 x 0,89
YOGURT BIANCO MULLER   10,00%       1,78
BISCOTTI GOCCIOLE 500G 10,00%       2,49
SCONTO FIDATY                      -0,50
PETTO DI POLLO         10,00%       5,43
ACQUA NATURALE 6X1,5L  22,00%       1,98
SHOPPER BIODEGRADABILE 22,00%       0,10

SUBTOTALE                          14,02
TOTALE COMPLESSIVO                 14,02
di cui IVA                          1,03
Pagamento contante                  0,00
Pagamento elettronico              14,02
Non riscosso                        0,00
Resto                               0,00
Importo pagato                     14,02

      28-11-2026 18:42
   DOCUMENTO N. 0456-0123
      RT 96SRT000123
   Cassa 12  Operatore 345
PUNTI FRAGOLA: 14
CARTA FIDATY ************1234
"""


def test_esselunga_iva_in_colonna_quantita_sopra_e_sotto():
    out = leggi(ESSELUNGA)
    assert out["store_name"] == "Esselunga"
    assert out["store_chain"] == "Esselunga" and out["chain_slug"] == "esselunga"
    # due indirizzi in testa: il primo e' la sede legale, vale quello del negozio
    assert out["store_address"] == "VIALE PAPINIANO 27 - 20123 MILANO"
    assert (out["purchase_date"], out["purchase_time"]) == ("2026-11-28", "18:42")
    assert out["total_amount"] == 14.02 and out["sum_items"] == 14.02
    assert out["total_check"] == "ok" and out["warnings"] == []
    assert voci(out) == [
        ("LATTE PS ESSELUNGA 1L", 1, 1.09, 1.09, 0.0),
        ("BANANE CHIQUITA", 0.916, 1.80, 1.65, 0.0),        # peso sulla riga sotto
        ("YOGURT BIANCO MULLER", 2, 0.89, 1.78, 0.0),        # pezzi sulla riga sopra
        ("BISCOTTI GOCCIOLE 500G", 1, 2.49, 1.99, 0.50),     # sconto tolto dal totale di riga
        ("PETTO DI POLLO", 1, 5.43, 5.43, 0.0),
        ("ACQUA NATURALE 6X1,5L", 1, 1.98, 1.98, 0.0),
        ("SHOPPER BIODEGRADABILE", 1, 0.10, 0.10, 0.0),
    ]
    assert out["items_count"] == 7
    assert [a["kind"] for a in out["items"]][-1] == "bag"
    # `raw` porta tutte le righe da cui nasce l'articolo, nell'ordine dello scontrino
    assert out["items"][0]["raw"] == "LATTE PS ESSELUNGA 1L   4,00%       1,09"
    assert out["items"][2]["raw"] == "2 x 0,89\nYOGURT BIANCO MULLER   10,00%       1,78"
    assert out["items"][3]["raw"].endswith("SCONTO FIDATY                      -0,50")


LIDL = """
LIDL ITALIA S.R.L. A SOCIO UNICO
Via Augusto Ruffo 36
37040 Arcole (VR)
P.IVA 02275030233
DOCUMENTO COMMERCIALE
di vendita o prestazione
                              EUR
Latte UHT parz. screm.       0,89 B
Banane sfuse                 1,37 A
  0,920 kg x 1,49 EUR/kg
Yogurt greco     0,49 x 4    1,96 B
Passata di pomodoro          1,58 A
  2 x 0,79
Sconto Lidl Plus            -0,20
Pane di segale               1,29 A
Busta riutilizzabile         0,15 C
------------------------------------
TOTALE COMPLESSIVO           7,04
di cui IVA                   0,52
Pagamento elettronico        7,04
Importo pagato               7,04
A  4,00%   4,04   0,16
B 10,00%   2,85   0,26
C 22,00%   0,15   0,03
28/11/26 09:15
DOCUMENTO N. 0012-0345
www.lidl.it
"""


def test_lidl_lettera_iva_dopo_il_prezzo_e_quantita_sulla_stessa_riga():
    out = leggi(LIDL)
    assert (out["store_name"], out["store_chain"], out["chain_slug"]) == ("Lidl", "Lidl", "lidl")
    assert out["store_address"] == "Via Augusto Ruffo 36, 37040 Arcole (VR)"
    assert (out["purchase_date"], out["purchase_time"]) == ("2026-11-28", "09:15")
    assert out["total_amount"] == 7.04 and out["total_check"] == "ok" and out["warnings"] == []
    assert voci(out) == [
        ("Latte UHT parz. screm.", 1, 0.89, 0.89, 0.0),
        ("Banane sfuse", 0.92, 1.49, 1.37, 0.0),
        ("Yogurt greco", 4, 0.49, 1.96, 0.0),               # "0,49 x 4" sulla riga dell'articolo
        ("Passata di pomodoro", 2, 0.79, 1.38, 0.20),
        ("Pane di segale", 1, 1.29, 1.29, 0.0),
        ("Busta riutilizzabile", 1, 0.15, 0.15, 0.0),
    ]
    # il riepilogo IVA in fondo ("A 4,00% 4,04 0,16") non diventa un articolo
    assert out["items_count"] == 6


EUROSPIN = """
EUROSPIN LAZIO S.P.A.
VIA TIBURTINA 1234
00131 ROMA
PARTITA IVA 01234567890
DOCUMENTO COMMERCIALE
di vendita o prestazione
DESCRIZIONE            IVA   Prezzo(€)
LATTE UHT P.S. LT1      VI       0,75
   3 X 0,59
PASSATA POMODORO 700G   VI       1,77
MOZZARELLA 3X100G       VI       1,79
KG 0,565 X 7,99
PETTO POLLO A FETTE     VI       4,51
SCONTO                          -0,45
N.PEZZI 2
UOVA FRESCHE X6         VI       3,98
SACCHETTO BIO           VI       0,10
SUBTOTALE                       12,45
TOTALE COMPLESSIVO              12,45
di cui IVA                       0,91
Pagamento contante              15,00
Resto                            2,55
Importo pagato                  12,45
03-09-2026 12:05
DOCUMENTO N. 0033-0102
RT 72MU1012345
"""


def test_eurospin_ventilazione_iva_e_quantita_sopra():
    out = leggi(EUROSPIN)
    assert (out["store_name"], out["chain_slug"]) == ("Eurospin", "eurospin")
    assert out["store_address"] == "VIA TIBURTINA 1234, 00131 ROMA"
    assert (out["purchase_date"], out["purchase_time"]) == ("2026-09-03", "12:05")
    assert out["total_amount"] == 12.45 and out["total_check"] == "ok" and out["warnings"] == []
    assert voci(out) == [
        ("LATTE UHT P.S. LT1", 1, 0.75, 0.75, 0.0),         # "VI" e' la colonna IVA, non il nome
        ("PASSATA POMODORO 700G", 3, 0.59, 1.77, 0.0),
        ("MOZZARELLA 3X100G", 1, 1.79, 1.79, 0.0),          # "3X100G" resta nel nome
        ("PETTO POLLO A FETTE", 0.565, 7.99, 4.06, 0.45),
        ("UOVA FRESCHE X6", 2, 1.99, 3.98, 0.0),            # "N.PEZZI 2" sulla riga sopra
        ("SACCHETTO BIO", 1, 0.10, 0.10, 0.0),
    ]


COOP = """
IPERCOOP
COOP ALLEANZA 3.0 SOC. COOP.
SEDE LEGALE: VIA VILLANOVA 29/7 - 40055 CASTENASO (BO)
C.F. e P.IVA 03503411203
PUNTO VENDITA: VIA LARGA 10 - 40138 BOLOGNA
DOCUMENTO COMMERCIALE
di vendita o prestazione
DESCRIZIONE          IVA    Prezzo(€)
PASTA PENNE COOP 500G  4%      0,69
POMODORI PELATI COOP   4%      0,85
   2 PZ x 0,85                 1,70
PROSCIUTTO COTTO HG   10%      2,35
   0,118 kg x 19,90 EUR/kg
SCONTO SOCI                    0,35-
CAFFE' LAVAZZA 250G   22%      3,49*
DETERSIVO PIATTI 1L   22%      1,29
BUONO SCONTO                   2,00-
SUBTOTALE                      7,17
TOTALE COMPLESSIVO             7,17
di cui IVA                     1,02
Pagamento elettronico          7,17
Importo pagato                 7,17
SALDO PUNTI 1.234
28/11/2026  17:03
DOC. N. 0102-0034
"""


def test_coop_segno_meno_dopo_l_importo_e_buono_sul_totale():
    out = leggi(COOP)
    assert (out["store_name"], out["store_chain"], out["chain_slug"]) == ("Ipercoop", "Coop", "coop")
    assert out["store_address"] == "VIA LARGA 10 - 40138 BOLOGNA"      # non la sede legale
    assert (out["purchase_date"], out["purchase_time"]) == ("2026-11-28", "17:03")
    assert voci(out) == [
        ("PASTA PENNE COOP 500G", 1, 0.69, 0.69, 0.0),
        ("POMODORI PELATI COOP", 2, 0.85, 1.70, 0.0),       # la riga mostra l'unitario, il totale e' sotto
        ("PROSCIUTTO COTTO HG", 0.118, 19.90, 2.00, 0.35),
        ("CAFFE' LAVAZZA 250G", 1, 3.49, 3.49, 0.0),
        ("DETERSIVO PIATTI 1L", 1, 1.29, 1.29, 0.0),
    ]
    # Il buono vale per tutta la spesa: non finisce sull'ultimo articolo, ma il conto torna.
    assert out["sum_items"] == 9.17 and out["total_amount"] == 7.17
    assert out["total_check"] == "ok"
    assert out["warnings"] == [
        "Ci sono sconti sul totale (2,00 EUR) che non appartengono a un singolo articolo."
    ]


CONAD = """
CONAD CITY
SUPERMERCATI ROSSI S.R.L.
VIA GARIBALDI 15
47121 FORLI' (FC)
P.I. 01234560405
DOCUMENTO COMMERCIALE
di vendita o prestazione
DESCRIZIONE                 IVA   Prezzo(€)
QTA 3 X 0,89
ACQUA NATURALE 1,5L CONAD   22,00%     2,67
MELE GOLDEN                  4,00%     1,87
0,752 KG X 2,49
PANE COMUNE                  4,00%     1,20
STORNO PANE COMUNE                    -1,20
FORMAGGIO GRANA PADANO       4,00%     6,45
PROMO                                  1,00 S
CAUZIONE VUOTO               22,00%    0,20
BUSTA BIO                    22,00%    0,10
TOTALE EURO                           10,29
PAGAMENTO BANCOMAT                    10,29
DATA 28/11/2026 ORA 12.30
SCONTRINO N. 45
ARRIVEDERCI E GRAZIE
"""


def test_conad_storno_promo_e_cauzione():
    out = leggi(CONAD)
    assert (out["store_name"], out["store_chain"], out["chain_slug"]) == ("Conad City", "Conad", "conad")
    assert out["store_address"] == "VIA GARIBALDI 15, 47121 FORLI' (FC)"
    assert (out["purchase_date"], out["purchase_time"]) == ("2026-11-28", "12:30")
    assert out["total_amount"] == 10.29 and out["total_check"] == "ok" and out["warnings"] == []
    assert voci(out) == [
        ("ACQUA NATURALE 1,5L CONAD", 3, 0.89, 2.67, 0.0),
        ("MELE GOLDEN", 0.752, 2.49, 1.87, 0.0),
        # PANE COMUNE e' stato stornato: non c'e' piu'
        ("FORMAGGIO GRANA PADANO", 1, 6.45, 5.45, 1.00),    # "PROMO 1,00 S"
        ("CAUZIONE VUOTO", 1, 0.20, 0.20, 0.0),
        ("BUSTA BIO", 1, 0.10, 0.10, 0.0),
    ]
    assert [a["kind"] for a in out["items"]] == ["product", "product", "product", "deposit", "bag"]


CARREFOUR = """
CARREFOUR MARKET
GS S.P.A.
Via Caldera 21 - 20153 Milano
P.IVA 12683790153
Negozio: Via Soderini 48 Milano

DOCUMENTO COMMERCIALE
di vendita o prestazione

DESCRIZIONE                     IVA   Prezzo(€)
8001120891234 BARILLA SPAGHETTI N5   0,99 B
COCA COLA PET 1,5L                    1,89 C
SCONTO CARTA PAYBACK                 -0,40
2 x 1,25
TONNO RIO MARE 80G                    2,50 B
FRAGOLE VASCHETTA                     2,99 A
REPARTO GASTRONOMIA                   4,30 B
SHOPPER                               0,10 C
TOTALE COMPLESSIVO                   12,37
di cui IVA                            1,31
Pagamento contante                   20,00
Resto                                 7,63
28-11-2026 20:01
DOCUMENTO N. 0921-0077
Codice lotteria: ABCD1234
"""


def test_carrefour_codice_a_barre_e_riga_di_reparto():
    out = leggi(CARREFOUR)
    assert (out["store_name"], out["store_chain"], out["chain_slug"]) == ("Carrefour Market", "Carrefour", "carrefour")
    assert out["store_address"] == "Via Soderini 48 Milano"
    assert out["total_amount"] == 12.37 and out["total_check"] == "ok" and out["warnings"] == []
    assert voci(out) == [
        ("BARILLA SPAGHETTI N5", 1, 0.99, 0.99, 0.0),       # "N5" e' il formato, non un codice IVA
        ("COCA COLA PET 1,5L", 1, 1.89, 1.49, 0.40),
        ("TONNO RIO MARE 80G", 2, 1.25, 2.50, 0.0),
        ("FRAGOLE VASCHETTA", 1, 2.99, 2.99, 0.0),
        ("REPARTO GASTRONOMIA", 1, 4.30, 4.30, 0.0),
        ("SHOPPER", 1, 0.10, 0.10, 0.0),
    ]
    assert out["items"][0]["barcode"] == "8001120891234"      # tolto dal nome, tenuto per il catalogo
    assert [a["kind"] for a in out["items"]] == ["product", "product", "product", "product", "generic", "bag"]


MD = """
MD S.P.A.
VIA TORINO 12 - 81030 GRICIGNANO DI AVERSA (CE)
P.IVA 03185210618
DOCUMENTO COMMERCIALE
di vendita o prestazione
DESCRIZIONE IVA Prezzo(€)
LATTE P.SCREM 1L 4% 0,79
BISCOTTI FROLLINI 700G 10% 1,39
BIRRA 66CL 22% 2,85
N.PEZZI 3
YOGURT FRUTTA 125GX8 10% 1,99
PASSATA 700G 4% 0,65
SCONTO 30% -0,20
SACCHETTI GELO 22% 1,15
TOTALE COMPLESSIVO 8,62
di cui IVA 0,81
Pagamento contante 8,62
28-11-2026 10:10
"""


def test_md_spazi_schiacciati_dall_ocr():
    out = leggi(MD)
    assert (out["store_name"], out["chain_slug"]) == ("MD", "md")
    assert out["total_amount"] == 8.62 and out["total_check"] == "ok" and out["warnings"] == []
    assert voci(out) == [
        ("LATTE P.SCREM 1L", 1, 0.79, 0.79, 0.0),           # "4%" e' la colonna IVA: sta su ogni riga
        ("BISCOTTI FROLLINI 700G", 1, 1.39, 1.39, 0.0),
        ("BIRRA 66CL", 3, 0.95, 2.85, 0.0),                 # "N.PEZZI 3" sulla riga sotto
        ("YOGURT FRUTTA 125GX8", 1, 1.99, 1.99, 0.0),
        ("PASSATA 700G", 1, 0.65, 0.45, 0.20),
        ("SACCHETTI GELO", 1, 1.15, 1.15, 0.0),
    ]
    # i sacchetti gelo si comprano: non sono la busta della spesa
    assert out["items"][-1]["kind"] == "product"


PENNY_RIGHE_SPEZZATE = """
PENNY MARKET S.R.L.
DOCUMENTO COMMERCIALE
di vendita o prestazione
LATTE INTERO 1L
0,95 B
MOZZARELLA 125G
0,79 B
POMODORI CILIEGINO
0,654 kg x 2,99 EUR/kg
1,96 A
SCONTO PENNY CARD
-0,30
ACQUA FRIZZANTE 6X1,50
1,74 C
TOTALE COMPLESSIVO
5,14
di cui IVA
0,40
28/11/2026 08:30
"""


def test_penny_nome_e_prezzo_su_righe_diverse():
    out = leggi(PENNY_RIGHE_SPEZZATE)
    assert (out["store_name"], out["chain_slug"]) == ("Penny", "penny")
    assert out["total_amount"] == 5.14 and out["total_check"] == "ok" and out["warnings"] == []
    assert voci(out) == [
        ("LATTE INTERO 1L", 1, 0.95, 0.95, 0.0),
        ("MOZZARELLA 125G", 1, 0.79, 0.79, 0.0),
        ("POMODORI CILIEGINO", 0.654, 2.99, 1.66, 0.30),
        ("ACQUA FRIZZANTE 6X1,50", 1, 1.74, 1.74, 0.0),     # "1,50" e' il formato, il prezzo e' sotto
    ]
    assert out["items"][0]["raw"] == "LATTE INTERO 1L\n0,95 B"
    assert out["items"][2]["raw"] == (
        "POMODORI CILIEGINO\n0,654 kg x 2,99 EUR/kg\n1,96 A\nSCONTO PENNY CARD\n-0,30"
    )


ALDI_COLONNE_SEPARATE = """
ALDI S.R.L.
DOCUMENTO COMMERCIALE
di vendita o prestazione
LATTE FRESCO 1L
BURRO 250G
UOVA BIO X6
1,19 A
2,29 A
2,49 A
SUBTOTALE
TOTALE COMPLESSIVO
di cui IVA
5,97
5,97
0,23
28.11.2026 19:00
"""


def test_aldi_prima_tutti_i_nomi_poi_tutti_i_prezzi():
    out = leggi(ALDI_COLONNE_SEPARATE)
    assert (out["store_name"], out["chain_slug"]) == ("Aldi", "aldi")
    assert voci(out) == [
        ("LATTE FRESCO 1L", 1, 1.19, 1.19, 0.0),
        ("BURRO 250G", 1, 2.29, 2.29, 0.0),
        ("UOVA BIO X6", 1, 2.49, 2.49, 0.0),
    ]
    # anche le etichette dei totali e i loro importi sono in due blocchi
    assert out["total_amount"] == 5.97 and out["total_check"] == "ok"
    assert (out["purchase_date"], out["purchase_time"]) == ("2026-11-28", "19:00")
    # l'abbinamento e' una ricostruzione: va detto
    assert out["warnings"] == [
        "Nomi e prezzi erano su righe separate: controlla che ogni prezzo sia accanto al suo articolo."
    ]


PAM_COLONNE_FUSE = """
PAM PANORAMA S.P.A.
DOCUMENTO COMMERCIALE
LATTE PS 1L4,00%1,29
PANE CASERECCIO4%0,99
VINO ROSSO 75CL22,00%3,49A
TOTALE COMPLESSIVO5,77
28-11-2026
"""


def test_pam_colonne_incollate():
    out = leggi(PAM_COLONNE_FUSE)
    assert (out["store_name"], out["store_chain"], out["chain_slug"]) == ("Pam Panorama", "Pam", "pam")
    assert voci(out) == [
        ("LATTE PS 1L", 1, 1.29, 1.29, 0.0),
        ("PANE CASERECCIO", 1, 0.99, 0.99, 0.0),
        ("VINO ROSSO 75CL", 1, 3.49, 3.49, 0.0),
    ]
    assert out["total_amount"] == 5.77 and out["total_check"] == "ok"
    assert (out["purchase_date"], out["purchase_time"]) == ("2026-11-28", None)


BENNET_DOPPIA_LARGHEZZA = """
B E N N E T  S . P . A .
DOCUMENTO COMMERCIALE
LATTE 1,00 A
PANE 2,00 A
T O T A L E   E U R O     3 , 0 0
CONTANTE 5,00
RESTO 2,00
28/11/26 10:00
"""


def test_bennet_catena_riconosciuta_ma_fuori_catalogo():
    out = leggi(BENNET_DOPPIA_LARGHEZZA)
    # Bennet non e' fra le catene del catalogo: il nome c'e', lo slug no.
    assert (out["store_name"], out["store_chain"], out["chain_slug"]) == ("Bennet", "Bennet", None)
    assert voci(out) == [("LATTE", 1, 1.0, 1.0, 0.0), ("PANE", 2 // 2, 2.0, 2.0, 0.0)]
    assert out["total_amount"] == 3.0 and out["total_check"] == "ok"   # totale a caratteri spaziati
    assert out["warnings"] == []


TIGROS_SENZA_INTESTAZIONE_FISCALE = """
TIGROS S.P.A.
VIA DEL LAVORO 45
21048 SOLBIATE ARNO (VA)
TEL 0331 123456
LATTE 1,00
PANE 2,00
TOTALE 3,00
"""


def test_senza_documento_commerciale_l_intestazione_finisce_al_primo_articolo():
    out = leggi(TIGROS_SENZA_INTESTAZIONE_FISCALE)
    assert (out["store_name"], out["chain_slug"]) == ("Tigros", None)
    assert out["store_address"] == "VIA DEL LAVORO 45, 21048 SOLBIATE ARNO (VA)"
    assert nomi(out) == ["LATTE", "PANE"]                     # indirizzo e telefono non sono articoli
    assert out["total_amount"] == 3.0 and out["total_check"] == "ok"
    assert out["warnings"] == ["Non ho trovato la data dello scontrino."]


OCR_SPORCO = """
ESSELUNGA S.P.A
P.IVA O4916380159
D0CUMENT0 C0MMERCIALE
di vendita o prestazione
DESCRIZI0NE IVA Prezzo(€)
LATTE PS 1L 4,OO% l,29
PANE BAULETTO 4,00% 1 49
YOGURT BIANC0 10,00% O,99
BISCOTTI 10,00% 2,4S
PASTA BARILLA 4,00% 129 B
MELE GOLDEN 4,00% I2,99
OLIO EVO 1L 4,00% 7.99
5CONTO FIDATY -1,OO
T0TALE C0MPLESSIVO 27,49
di cui IVA 1,O5
Pagament0 elettronic0 27,49
2B-11-2O26 18:42
"""


def test_scontrino_con_tutti_gli_errori_tipici_dell_ocr():
    out = leggi(OCR_SPORCO)
    assert out["chain_slug"] == "esselunga"
    assert voci(out) == [
        ("LATTE PS 1L", 1, 1.29, 1.29, 0.0),                # "l,29" e "4,OO%"
        ("PANE BAULETTO", 1, 1.49, 1.49, 0.0),              # "1 49"
        ("YOGURT BIANC0", 1, 0.99, 0.99, 0.0),              # "O,99"; il nome resta com'e' stampato
        ("BISCOTTI", 1, 2.45, 2.45, 0.0),                   # "2,4S"
        ("PASTA BARILLA", 1, 1.29, 1.29, 0.0),              # "129 B": separatore sparito
        ("MELE GOLDEN", 1, 12.99, 12.99, 0.0),              # "I2,99"
        ("OLIO EVO 1L", 1, 7.99, 6.99, 1.0),                # "7.99" e sotto "5CONTO ... -1,OO"
    ]
    assert out["total_amount"] == 27.49 and out["total_check"] == "ok"   # "T0TALE C0MPLESSIVO"
    assert (out["purchase_date"], out["purchase_time"]) == ("2026-11-28", "18:42")   # "2B-11-2O26"
    assert out["warnings"] == []


def test_forma_dell_uscita():
    out = leggi(ESSELUNGA)
    assert set(out) == CHIAVI_SCONTRINO
    assert all(set(a) == CHIAVI_ARTICOLO for a in out["items"])
    assert out["parser_version"] == parser.PARSER_VERSION == "1"
    assert out["items_count"] == len(out["items"])
    json.dumps(out)                                           # tutto serializzabile cosi' com'e'
    # total_price = unit_price * quantity - discount (a meno del centesimo sui prodotti a peso)
    for a in out["items"]:
        assert abs(a["unit_price"] * a["quantity"] - a["discount"] - a["total_price"]) < 0.011, a


# ═════════════════════════════════════════════════════════════════════════════
# Righe articolo: prezzo a fine riga, codice o aliquota IVA
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("riga,nome,prezzo", [
    ("LATTE PS 1L        1,29 A", "LATTE PS 1L", 1.29),          # lettera di reparto dopo il prezzo
    ("LATTE PS 1L 2,49 B", "LATTE PS 1L", 2.49),
    ("LATTE PS 1L 1,29A", "LATTE PS 1L", 1.29),
    ("LATTE PS 1L 1,29 *", "LATTE PS 1L", 1.29),
    ("LATTE PS 1L 1,29 4%", "LATTE PS 1L", 1.29),                 # aliquota dopo il prezzo
    ("LATTE PS 1L 1,29 10,00%", "LATTE PS 1L", 1.29),
    ("LATTE PS 1L   10,00%   1,29", "LATTE PS 1L", 1.29),         # aliquota in colonna, prima del prezzo
    ("LATTE PS 1L 22,00 % 1,29", "LATTE PS 1L", 1.29),
    ("LATTE PS 1L   4%   1,29", "LATTE PS 1L", 1.29),
    ("LATTE PS 1L VI 4% 1,29", "LATTE PS 1L", 1.29),              # natura + aliquota
    ("LATTE PS 1L   VI   1,29", "LATTE PS 1L", 1.29),
    ("LATTE PS 1L *VI 1,29", "LATTE PS 1L", 1.29),
    ("LATTE PS 1L   B   1,29", "LATTE PS 1L", 1.29),              # lettera in colonna
    ("LATTE PS 1L 1.29", "LATTE PS 1L", 1.29),                    # punto al posto della virgola
    ("LATTE PS 1L 1 ,29", "LATTE PS 1L", 1.29),
    ("LATTE PS 1L 1 29", "LATTE PS 1L", 1.29),                    # separatore diventato spazio
    ("LATTE PS 1L 129 A", "LATTE PS 1L", 1.29),                   # separatore sparito, confermato dall'IVA
    ("LATTE PS 1L 4,00% 129", "LATTE PS 1L", 1.29),
    ("LATTE PS 1L € 1,29", "LATTE PS 1L", 1.29),                  # euro prima
    ("LATTE PS 1L €1,29", "LATTE PS 1L", 1.29),
    ("LATTE PS 1L 1,29 €", "LATTE PS 1L", 1.29),                  # euro dopo
    ("LATTE PS 1L 1,29€", "LATTE PS 1L", 1.29),
    ("LATTE PS 1L EUR 1,29", "LATTE PS 1L", 1.29),
    ("LATTE PS 1L 1,29 EURO", "LATTE PS 1L", 1.29),
    ("LATTE PS 1L E1,29", "LATTE PS 1L", 1.29),                   # "€" letto come lettera
    ("latte ps 1l 1,29", "latte ps 1l", 1.29),                    # minuscole
    ("CAFFE' MACINATO 250G 3,49", "CAFFE' MACINATO 250G", 3.49),  # apostrofo al posto dell'accento
    ("CAFFÈ MACINATO 250G 3,49", "CAFFÈ MACINATO 250G", 3.49),
    ("*LATTE PS 1L 1,29", "LATTE PS 1L", 1.29),
    ("000123 MELE GOLDEN 1,99", "MELE GOLDEN", 1.99),             # codice interno davanti
    ("LATTE PS 1L 1,29.", "LATTE PS 1L", 1.29),                   # segno rimasto in coda
    ("PARMIGIANO REGGIANO 30 MESI 112,50", "PARMIGIANO REGGIANO 30 MESI", 112.50),
])
def test_riga_articolo(riga, nome, prezzo):
    out = corpo(riga, "TOTALE 99,99")
    assert voci(out) == [(nome, 1, prezzo, prezzo, 0.0)]
    assert out["items"][0]["raw"] == riga


@pytest.mark.parametrize("riga,nome", [
    ("YOGURT GRECO 0% 1,29", "YOGURT GRECO 0%"),              # una percentuale nel nome non e' l'IVA
    ("CIOCCOLATO FONDENTE 70% 1,29", "CIOCCOLATO FONDENTE 70%"),
    ("SUCCO ARANCIA 100% 1,29", "SUCCO ARANCIA 100%"),
    ("LATTE PS 1,5% 1,29", "LATTE PS 1,5%"),
    ("LATTE INTERO 4% 1,29", "LATTE INTERO 4%"),              # da sola, anche un'aliquota resta nel nome
    ("VITAMINA C 1,29", "VITAMINA C"),                        # come una lettera
    ("TONNO AL 1,29", "TONNO AL"),
    ("BARILLA SPAGHETTI N5 1,29", "BARILLA SPAGHETTI N5"),
    ("ACQUA NATURALE 6X1,5 1,29", "ACQUA NATURALE 6X1,5"),    # "1,5" ha un decimale: non e' un prezzo
    ("COCA COLA 1,50L 1,29", "COCA COLA 1,50L"),
    ("ACQUA 6X1,50 1,29", "ACQUA 6X1,50"),                    # 6 x 1,50 non fa 1,29: e' il formato
    ("4 SALTI IN PADELLA 1,29", "4 SALTI IN PADELLA"),        # la cifra davanti non e' una quantita'
    ("3 X 2 PANNOLINI 1,29", "3 X 2 PANNOLINI"),
    ("MONSIEUR CUISINE 1,29", "MONSIEUR CUISINE"),            # "EUR" dentro una parola non e' la valuta
])
def test_cose_che_restano_nel_nome(riga, nome):
    assert voci(corpo(riga, "TOTALE 1,29")) == [(nome, 1, 1.29, 1.29, 0.0)]


def test_codice_iva_in_colonna_con_gli_spazi_schiacciati():
    # La stessa lettera in fondo a quasi tutte le righe e' una colonna, e si toglie...
    out = corpo("LATTE PS 1L B 1,29", "PANE COMUNE A 1,00", "VITAMINA C C 3,99", "VINO ROSSO C 4,50", "TOTALE 10,78")
    assert nomi(out) == ["LATTE PS 1L", "PANE COMUNE", "VITAMINA C", "VINO ROSSO"]
    # ...su una riga sola e' parte del nome.
    out = corpo("LATTE PS 1L 1,29", "PANE COMUNE 1,00", "VITAMINA C 3,99", "TOTALE 6,28")
    assert nomi(out) == ["LATTE PS 1L", "PANE COMUNE", "VITAMINA C"]


def test_articolo_gratis_e_righe_senza_nome_non_sono_articoli():
    out = corpo("OMAGGIO CLIENTE 0,00", "LATTE 1,29", "12345 9,99", "KG 3,00", "TOTALE 1,29")
    assert voci(out) == [("LATTE", 1, 1.29, 1.29, 0.0)]


def test_codice_a_barre_sulla_riga_o_sotto():
    out = corpo("8001120891234 SPAGHETTI N5 0,99", "LATTE PS 1L 1,29", "8002670500147", "PANE 1,00", "0123", "TOTALE 3,28")
    assert [(a["name"], a["barcode"]) for a in out["items"]] == [
        ("SPAGHETTI N5", "8001120891234"), ("LATTE PS 1L", "8002670500147"), ("PANE", None),
    ]
    assert out["warnings"] == [w for w in out["warnings"] if "righe non sono chiare" not in w]


# ═════════════════════════════════════════════════════════════════════════════
# Quantita', peso, pezzi multipli
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("riga_quantita,quantita,unitario", [
    ("2 x 1,29", 2, 1.29),
    ("2 X 1,29", 2, 1.29),
    ("2x1,29", 2, 1.29),
    ("2 * 1,29", 2, 1.29),
    ("QTA 2 X 1,29", 2, 1.29),
    ("Q.TA' 2 x 1,29", 2, 1.29),
    ("N. 2 x 1,29", 2, 1.29),
    ("PZ 2 x 1,29", 2, 1.29),
    ("2 PZ x 1,29", 2, 1.29),
    ("2 pz. x € 1,29", 2, 1.29),
    ("1,29 x 2", 2, 1.29),
    ("2 x 1,29 2,58", 2, 1.29),
    ("2 x 1,29 = 2,58", 2, 1.29),
    ("N.PEZZI 2", 2, 1.29),
    ("QTA 2", 2, 1.29),
    ("2 PZ", 2, 1.29),
])
@pytest.mark.parametrize("sopra", [True, False])
def test_pezzi_su_riga_separata_sopra_o_sotto(riga_quantita, quantita, unitario, sopra):
    articolo = "LATTE PS 1L 2,58"
    righe = [riga_quantita, articolo] if sopra else [articolo, riga_quantita]
    # I vicini hanno importi dispari: con il solo numero dei pezzi ("N.PEZZI 2")
    # la divisibilita' indica un solo articolo possibile.
    out = corpo("PANE 1,05", *righe, "BURRO 3,05", "TOTALE 6,68")
    assert voci(out) == [
        ("PANE", 1, 1.05, 1.05, 0.0),
        ("LATTE PS 1L", quantita, unitario, 2.58, 0.0),
        ("BURRO", 1, 3.05, 3.05, 0.0),
    ]
    assert out["total_check"] == "ok"


@pytest.mark.parametrize("riga_pezzi", ["N.PEZZI 2", "QTA 2", "2 PZ"])
def test_pezzi_senza_prezzo_ambigui_non_si_assegnano(riga_pezzi):
    # I conti tornano sia con l'articolo sopra sia con quello sotto e nulla dice
    # dove la cassa stampa le quantita': non si tira a indovinare.
    out = corpo("PANE 1,00", riga_pezzi, "LATTE PS 1L 2,58", "TOTALE 3,58")
    assert voci(out) == [("PANE", 1, 1.0, 1.0, 0.0), ("LATTE PS 1L", 1, 2.58, 2.58, 0.0)]
    assert out["total_check"] == "ok"


def test_pezzi_senza_prezzo_ambigui_seguono_l_abitudine_dello_scontrino():
    # "3 x 0,33" torna solo con l'articolo sotto: questa cassa stampa le
    # quantita' sopra, e allora anche "N.PEZZI 2" va all'articolo sotto.
    righe = ["PANE 1,05", "3 x 0,33", "ACQUA 0,99", "BURRO 2,00", "N.PEZZI 2", "LATTE PS 1L 2,58", "TOTALE 6,62"]
    assert voci(corpo(*righe)) == [
        ("PANE", 1, 1.05, 1.05, 0.0), ("ACQUA", 3, 0.33, 0.99, 0.0),
        ("BURRO", 1, 2.0, 2.0, 0.0), ("LATTE PS 1L", 2, 1.29, 2.58, 0.0),
    ]
    # Al contrario, se "3 x 0,33" torna solo con l'articolo sopra, i pezzi vanno a BURRO.
    righe = ["PANE 1,05", "ACQUA 0,99", "3 x 0,33", "BURRO 2,00", "N.PEZZI 2", "LATTE PS 1L 2,58", "TOTALE 6,62"]
    assert voci(corpo(*righe)) == [
        ("PANE", 1, 1.05, 1.05, 0.0), ("ACQUA", 3, 0.33, 0.99, 0.0),
        ("BURRO", 2, 1.0, 2.0, 0.0), ("LATTE PS 1L", 1, 2.58, 2.58, 0.0),
    ]


@pytest.mark.parametrize("riga_peso", [
    "0,456 kg x 3,98 €/kg",
    "0,456 kg x 3,98 EUR/kg",
    "0,456kg x 3,98",
    "KG 0,456 X 3,98",
    "kg 0,456 x 3,98 €/kg",
    "0,456 x 3,98",
    "0.456 kg x 3.98",
    "0,456 kg a 3,98 €/kg",
    "456 g x 3,98 €/kg",
    "Kg. 0,456 x €/Kg 3,98",
    "PESO KG 0,456 x 3,98",
    "0,456 kg x 3,98 €/kg 1,81",
])
@pytest.mark.parametrize("sopra", [True, False])
def test_prodotti_a_peso(riga_peso, sopra):
    articolo = "MELE GOLDEN 1,81"
    righe = [riga_peso, articolo] if sopra else [articolo, riga_peso]
    out = corpo("PANE 1,00", *righe, "BURRO 3,00", "TOTALE 5,81")
    # quantita' in chili, prezzo unitario al chilo
    assert voci(out)[1] == ("MELE GOLDEN", 0.456, 3.98, 1.81, 0.0)
    assert nomi(out) == ["PANE", "MELE GOLDEN", "BURRO"]


@pytest.mark.parametrize("riga,atteso", [
    ("YOGURT GRECO 0,49 x 4 1,96 B", ("YOGURT GRECO", 4, 0.49, 1.96, 0.0)),
    ("YOGURT GRECO 4 x 0,49 1,96", ("YOGURT GRECO", 4, 0.49, 1.96, 0.0)),
    ("YOGURT GRECO 4 PZ x 0,49 1,96", ("YOGURT GRECO", 4, 0.49, 1.96, 0.0)),
    ("4 x YOGURT GRECO 1,96", ("YOGURT GRECO", 4, 0.49, 1.96, 0.0)),
    ("KIWI 0,456 KG X 3,98 1,81", ("KIWI", 0.456, 3.98, 1.81, 0.0)),
    ("ZUCCHINE KG 0,456 3,98 1,81", ("ZUCCHINE", 0.456, 3.98, 1.81, 0.0)),
    ("PROSCIUTTO 0,150 24,90 3,74", ("PROSCIUTTO", 0.15, 24.90, 3.74, 0.0)),
    ("LATTE PS 1L 1,29 2,58", ("LATTE PS 1L", 2, 1.29, 2.58, 0.0)),        # unitario e totale
    ("LATTE PS 1L 1,29 1,29", ("LATTE PS 1L", 1, 1.29, 1.29, 0.0)),        # prezzo ripetuto
])
def test_quantita_sulla_riga_dell_articolo(riga, atteso):
    assert voci(corpo(riga, "TOTALE 9,99")) == [atteso]


def test_nome_sopra_e_quantita_con_totale_sotto():
    out = corpo("BANANE", "0,920 kg x 1,49 EUR/kg 1,37", "LATTE PS 1L", "2 x 1,29 2,58", "PANE 1,00", "TOTALE 4,95")
    assert voci(out) == [
        ("BANANE", 0.92, 1.49, 1.37, 0.0),
        ("LATTE PS 1L", 2, 1.29, 2.58, 0.0),
        ("PANE", 1, 1.0, 1.0, 0.0),
    ]
    assert out["total_check"] == "ok"


def test_riga_con_l_unitario_e_totale_sulla_riga_della_quantita():
    out = corpo("LATTE PS 1L 1,29", "2 x 1,29 2,58", "PANE 1,00", "TOTALE 3,58")
    assert voci(out) == [("LATTE PS 1L", 2, 1.29, 2.58, 0.0), ("PANE", 1, 1.0, 1.0, 0.0)]
    assert out["total_check"] == "ok"


def test_quantita_ambigua_decide_l_abitudine_dello_scontrino():
    # "2 x 1,29" torna sia con LATTE (sopra) sia con PANE (sotto).
    ambiguo = ["LATTE 2,58", "2 x 1,29", "PANE 2,58"]
    # senza altri indizi: l'articolo sopra
    assert voci(corpo(*ambiguo, "TOTALE 5,16"))[:2] == [("LATTE", 2, 1.29, 2.58, 0.0), ("PANE", 1, 2.58, 2.58, 0.0)]
    # un'altra riga dello stesso scontrino mostra che la quantita' sta SOPRA l'articolo
    out = corpo(*ambiguo, "3 x 1,00", "ACQUA 3,00", "TOTALE 8,16")
    assert voci(out) == [("LATTE", 1, 2.58, 2.58, 0.0), ("PANE", 2, 1.29, 2.58, 0.0), ("ACQUA", 3, 1.0, 3.0, 0.0)]
    # ...oppure SOTTO
    out = corpo(*ambiguo, "ACQUA 3,00", "3 x 1,00", "TOTALE 8,16")
    assert voci(out) == [("LATTE", 2, 1.29, 2.58, 0.0), ("PANE", 1, 2.58, 2.58, 0.0), ("ACQUA", 3, 1.0, 3.0, 0.0)]


def test_quantita_che_non_torna_con_nessun_articolo_viene_ignorata():
    out = corpo("LATTE 2,58", "3 x 1,29", "PANE 1,00", "TOTALE 3,58")
    assert voci(out) == [("LATTE", 1, 2.58, 2.58, 0.0), ("PANE", 1, 1.0, 1.0, 0.0)]
    assert out["total_check"] == "ok"


@pytest.mark.parametrize("riga_conteggio", [
    "N.PEZZI 12", "N. PEZZI: 3", "ARTICOLI 3", "NUMERO ARTICOLI 3", "TOTALE PEZZI 3", "NR. ARTICOLI 3", "3 ARTICOLI",
])
def test_il_conto_dei_pezzi_in_fondo_non_e_la_quantita_dell_ultimo_articolo(riga_conteggio):
    out = corpo("LATTE 1,20", "PANE 1,20", "BURRO 3,60", riga_conteggio, "TOTALE COMPLESSIVO 6,00")
    assert voci(out)[-1] == ("BURRO", 1, 3.60, 3.60, 0.0)
    assert out["total_check"] == "ok"


# ═════════════════════════════════════════════════════════════════════════════
# Sconti, storni, cauzioni
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("riga_sconto", [
    "SCONTO -0,50",
    "SCONTO 0,50",                      # la parola basta, anche senza segno
    "SCONTO FIDATY -0,50",
    "SCONTO FIDATY 0,50-",              # segno dopo l'importo
    "SCONTO 20% -0,50",
    "SCONTO SOCI - 0,50",
    "SC. FIDATY 0,50-",
    "PROMO -0,50",
    "PROMO 0,50",
    "PROMO 0,50 S",                     # "S" dopo l'importo
    "PROMO 3X2 -0,50",
    "OFFERTA SPECIALE 0,50",
    "-0,50",
    "0,50-",
    "0,50 S",
    "- 0,50",
    "–0,50".replace("–", chr(0x2212)),  # segno meno tipografico
    "CARTA PIU' -0,50",
    "MENO 20% -0,50",
])
def test_sconto_di_riga_va_sull_articolo_precedente(riga_sconto):
    out = corpo("LATTE PS 1L 2,49", riga_sconto, "PANE 1,00", "TOTALE 2,99")
    assert voci(out) == [("LATTE PS 1L", 1, 2.49, 1.99, 0.50), ("PANE", 1, 1.0, 1.0, 0.0)]
    assert out["sum_items"] == 2.99 and out["total_check"] == "ok" and out["items_count"] == 2
    assert out["items"][0]["raw"] == "LATTE PS 1L 2,49\n" + riga_sconto


def test_sconto_su_due_righe_e_piu_sconti_sullo_stesso_articolo():
    out = corpo("LATTE PS 1L 2,49", "SCONTO FIDATY", "-0,30", "PROMO 3X2", "0,20-", "PANE 1,00", "TOTALE 2,99")
    assert voci(out) == [("LATTE PS 1L", 1, 2.49, 1.99, 0.50), ("PANE", 1, 1.0, 1.0, 0.0)]


@pytest.mark.parametrize("righe,sconto", [
    (["SUBTOTALE 3,49", "SCONTO 10% -0,35"], 0.35),             # dopo il subtotale: su tutta la spesa
    (["BUONO SCONTO -0,35"], 0.35),
    (["COUPON 0,35"], 0.35),
    (["SCONTO DIPENDENTI -0,35"], 0.35),
    (["SCONTO SU TOTALE 0,35"], 0.35),
    (["SCONTO -1,50"], 1.50),                                   # piu' grande dell'articolo sopra (1,00)
])
def test_sconto_sul_totale_non_tocca_gli_articoli(righe, sconto):
    totale = round(3.49 - sconto, 2)
    out = corpo("LATTE PS 1L 2,49", "PANE 1,00", *righe, f"TOTALE COMPLESSIVO {totale:.2f}".replace(".", ","))
    assert voci(out) == [("LATTE PS 1L", 1, 2.49, 2.49, 0.0), ("PANE", 1, 1.0, 1.0, 0.0)]
    assert out["sum_items"] == 3.49 and out["total_amount"] == totale
    assert out["total_check"] == "ok"                           # il controllo ne tiene conto
    assert any("sconti sul totale" in w for w in out["warnings"])


def test_promo_e_offerta_nel_nome_di_un_articolo_non_sono_sconti():
    out = corpo("OFFERTA PASTA BARILLA 0,79", "PROMO BISCOTTI MULINO 1,99", "BUONO REGALO 25,00", "TOTALE 27,78")
    assert nomi(out) == ["OFFERTA PASTA BARILLA", "PROMO BISCOTTI MULINO", "BUONO REGALO"]
    assert out["total_check"] == "ok"


@pytest.mark.parametrize("riga_storno", [
    "STORNO PANE COMUNE -1,20",
    "STORNO PANE COMUNE 1,20",
    "STORNO -1,20",
    "ANNULLO ARTICOLO 1,20-",
    "CORREZIONE -1,20",
    "PANE COMUNE -1,20",                # senza parola: stesso nome, importo negativo
])
def test_storno_toglie_l_articolo(riga_storno):
    out = corpo("LATTE 1,29", "PANE COMUNE 1,20", riga_storno, "BURRO 2,00", "TOTALE 3,29")
    assert nomi(out) == ["LATTE", "BURRO"]
    assert out["total_check"] == "ok" and out["warnings"] == [w for w in out["warnings"] if "storno" not in w]


def test_storno_di_un_solo_pezzo_e_storno_senza_articolo():
    out = corpo("2 x 0,80", "BURRO 1,60", "STORNO BURRO -0,80", "TOTALE 0,80")
    assert voci(out) == [("BURRO", 1, 0.80, 0.80, 0.0)]
    out = corpo("LATTE 2,00", "STORNO VARIE -0,70", "TOTALE 1,30")
    assert voci(out) == [("LATTE", 1, 2.0, 2.0, 0.0)] and out["total_check"] == "ok"
    assert "C'e' una riga di storno che non sono riuscito ad abbinare a un articolo." in out["warnings"]


def test_sacchetti_e_cauzioni_sono_articoli_veri_ma_riconoscibili():
    out = corpo(
        "SHOPPER BIO 0,10", "SACCHETTO ORTOFRUTTA 0,02", "BUSTA SPESA RIUTILIZZABILE 0,15", "BORSA TNT 0,99",
        "CAUZIONE VETRO 0,10", "VUOTO A RENDERE 0,20",
        "SACCHETTI GELO 1,15", "BUSTE FREEZER 30PZ 1,49", "SACCHI SPAZZATURA 2,00", "BORSA ACQUA CALDA 6,99",
        "REPARTO 3 2,50", "ORTOFRUTTA 1,00", "RESO VUOTI -0,30",
        "TOTALE 16,39",
    )
    assert [a["kind"] for a in out["items"]] == [
        "bag", "bag", "bag", "bag", "deposit", "deposit",
        "product", "product", "product", "product", "generic", "generic",
    ]
    # il reso della cauzione non e' uno sconto sull'articolo sopra: e' una rettifica del totale
    assert out["items"][-1]["discount"] == 0.0
    # somma degli articoli 16,69; tolto il reso dei vuoti fa 16,39
    assert out["sum_items"] == 16.69 and out["total_check"] == "ok"


# ═════════════════════════════════════════════════════════════════════════════
# Righe da ignorare
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("riga", [
    "SUBTOTALE 2,29", "SUB-TOTALE 2,29", "SUB TOTALE EURO 2,29", "TOTALE PARZIALE 2,29",
    "TOTALE SCONTI 0,50", "TOTALE PUNTI 120", "HAI RISPARMIATO 0,50", "RISPARMIO 0,50",
    "PUNTI FRAGOLA 12", "SALDO PUNTI 1.234,00", "PUNTI 23,00", "BOLLINI 3,00",
    "TESSERA N. 123456 12,00", "CARTA FIDATY ****1234 10,00", "CARTA SOCIO 1234 5,00", "SOCIO N. 12 3,00",
    "DOCUMENTO N. 0456-0123 12,34", "DOC. N. 12 34", "SCONTRINO N. 12 34", "RT 96SRT000123",
    "CODICE LOTTERIA ABCD1234 12,00", "CASSA 12 OPER. 345", "CASSA 3 12,50", "OPERATORE 12 10,00", "CASSIERE MARIO 1,00",
    "P.IVA 04916380159 12,00", "TEL 02 480 12 34", "www.esempio.it 12,00", "info@esempio.it 1,00",
    "ARROTONDAMENTO -0,01", "ARROTONDAMENTO 0,01", "di cui sconto soci 0,20",
    "PREZZO AL KG 3,98", "€/KG 3,98", "TARA 0,005", "PESO NETTO KG 0,45",
    "*** OFFERTA DELLA SETTIMANA ***", "--------------------", "ARRIVEDERCI E GRAZIE 1,00",
    "ORARIO 8.30-20.00", "N. PEZZI 2",
])
def test_riga_di_servizio_in_mezzo_agli_articoli(riga):
    out = corpo("LATTE 1,29", "BURRO 2,00", riga, "PANE 1,00", "TOTALE COMPLESSIVO 4,29")
    assert voci(out) == [("LATTE", 1, 1.29, 1.29, 0.0), ("BURRO", 1, 2.0, 2.0, 0.0), ("PANE", 1, 1.0, 1.0, 0.0)]
    assert out["total_amount"] == 4.29 and out["total_check"] == "ok"
    assert not any("non sono chiare" in w for w in out["warnings"])


@pytest.mark.parametrize("riga", [
    "di cui IVA 0,20", "IVA 4% 0,09", "IVA 10,00% 0,30", "IMPONIBILE 2,09",
    "Pagamento contante 5,00", "PAGAMENTO ELETTRONICO 2,29", "PAG. ELETTRONICO 2,29", "CONTANTE 5,00", "CONTANTI 5,00",
    "BANCOMAT 2,29", "CARTA DI CREDITO 2,29", "CARTA DI DEBITO 2,29", "Non riscosso 0,00", "RESTO 2,71",
    "Importo pagato 2,29", "BUONI PASTO 8,00", "TICKET RESTAURANT 8,00", "Sconto a pagare 0,01",
    "TOTALE CONTANTI 5,00", "TOTALE IVA 0,20",
])
def test_dopo_pagamenti_e_iva_non_ci_sono_piu_articoli(riga):
    # Anche se il totale non si legge, la riga di pagamento chiude la zona degli
    # articoli: quello che segue (buoni per la prossima spesa, ricevuta del POS) non lo e'.
    out = corpo("LATTE 1,29", "PANE 1,00", riga, "BUONO PROSSIMA SPESA 5,00", "IMPORTO EUR 2,29", "A.I.D. 12 34")
    assert nomi(out) == ["LATTE", "PANE"]


def test_ricevuta_del_pos_e_buoni_in_fondo():
    out = corpo(
        "LATTE 1,00", "PANE 2,50",
        "TOTALE COMPLESSIVO 3,50", "di cui IVA 0,20", "Pagamento elettronico 3,50",
        "ACQUISTO", "CARTA DI DEBITO", "IMPORTO EUR 3,50", "A.I.D. A0000000043060", "TML 12345678 STAN 000123",
        "DATA 28/11/26 ORA 10:20", "TRANSAZIONE ESEGUITA",
        "BUONO SCONTO 5,00 EURO SULLA PROSSIMA SPESA", "VALIDO FINO AL 31/12/2026",
    )
    assert nomi(out) == ["LATTE", "PANE"] and out["total_amount"] == 3.50 and out["total_check"] == "ok"
    assert (out["purchase_date"], out["purchase_time"]) == ("2026-11-28", "10:20")


NOMI_CHE_SEMBRANO_RIGHE_DI_SERVIZIO = [
    "PAN DI STELLE 350G", "PAN BAULETTO BIANCO", "CARTA IGIENICA 10 ROTOLI", "CARTA FORNO 8MT", "CARTA CUCINA REGINA",
    "YOGURT FAGE TOTAL 0%", "TOTAL 0% FAGE 500G", "CASSA ACQUA 6X1,5", "CASSA 6 BIRRE MORETTI", "CONTORNO GRIGLIATO",
    "PUNTE ASPARAGI SURG.", "BUSTE FREEZER 30PZ", "SACCHETTI GELO MEDI", "PEC.ROMANO GRATTUG.", "IMP.PIZZA 400G",
    "PROSECCO DOC 75CL", "DOC NERO D'AVOLA", "PESCE SPADA TRANCI", "TARALLI PUGLIESI", "PREZZEMOLO FRESCO",
    "PR.COTTO ALTA QUAL.", "ARROSTO TACCHINO", "ARROTOLATO DI VITELLO", "MELE GOLDEN AL KG", "PETTO POLLO AL KG",
    "PEZZI POLLO PANATI", "7UP LATTINA 33CL", "1664 BIRRA BLANC", "12 UOVA FRESCHE", "100% ARABICA LAVAZZA",
    "BARILLA PENNE RIGATE N73", "TONNO RIO MARE 3X80G", "TONNO AL NATURALE", "OMEGA 3 CAPSULE", "SALAME NS PRODUZIONE",
    "UOVA BIO X6 M", "SPAZZOLINO ELETTRICO ORAL B", "RESTA CON ME PROFUMO", "SALDO PARMIGIANO 24M", "SOCIO BISCOTTI",
    "TESSERA GIOCO", "NETTO DETERGENTE", "IMPORTO GIN", "RT LIGHT TONICA", "PESO FORMA BARRETTA", "TARA CAFFE'",
    "IVA ZANICCHI CD", "MD LATTE UHT", "GRAZIELLA BISCOTTI", "PAGNOTTA INTEGRALE", "ELETTRONICA CAVO USB",
    "BANCO GASTRONOMIA PIZZA", "DATA TERRA PASSATA", "ORA SAIWA CRACKER", "FARINA 00 1KG", "KINDER BUENO X3",
    "MOZZARELLA S.LUCIA 3X125", "PROSC.CRUDO S.DANIELE", "DASH PODS 30 LAV.", "SCOTTEX CASA 2 ROTOLI",
]


@pytest.mark.parametrize("nome", NOMI_CHE_SEMBRANO_RIGHE_DI_SERVIZIO)
def test_nessuna_parola_chiave_si_mangia_un_prodotto(nome):
    for riga in (f"{nome}   1,29", f"{nome} 1,29 B"):
        out = corpo(riga, "ALTRO PRODOTTO 2,00 A", "TOTALE COMPLESSIVO 3,29")
        assert nomi(out) == [nome, "ALTRO PRODOTTO"], riga
        assert out["total_check"] == "ok"


# ═════════════════════════════════════════════════════════════════════════════
# Intestazione: insegna e catena
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("riga,insegna,catena,slug", [
    ("ESSELUNGA S.P.A.", "Esselunga", "Esselunga", "esselunga"),
    ("COOP", "Coop", "Coop", "coop"),
    ("IPERCOOP", "Ipercoop", "Coop", "coop"),
    ("COOP LOMBARDIA SOC. COOP.", "Coop", "Coop", "coop"),
    ("UNICOOP FIRENZE SC", "Coop", "Coop", "coop"),
    ("CONAD NORD OVEST SOC. COOP.", "Conad", "Conad", "conad"),       # "SOC. COOP." non fa una Coop
    ("CONAD SUPERSTORE", "Conad Superstore", "Conad", "conad"),
    ("CARREFOUR EXPRESS", "Carrefour Express", "Carrefour", "carrefour"),
    ("GS S.P.A.", "Carrefour", "Carrefour", "carrefour"),
    ("LIDL ITALIA S.R.L.", "Lidl", "Lidl", "lidl"),
    ("EUROSPIN ITALIA", "Eurospin", "Eurospin", "eurospin"),
    ("SPESA INTELLIGENTE S.P.A.", "Eurospin", "Eurospin", "eurospin"),
    ("MD S.P.A.", "MD", "MD", "md"),
    ("MD", "MD", "MD", "md"),
    ("ALDI SRL", "Aldi", "Aldi", "aldi"),
    ("PENNY.", "Penny", "Penny", "penny"),
    ("PENNY MARKET", "Penny", "Penny", "penny"),
    ("PAM LOCAL", "Pam", "Pam", "pam"),
    ("PANORAMA", "Panorama", "Pam", "pam"),
    ("FAMILA SUPERSTORE", "Famila", "Famila", "famila"),
    ("IPER LA GRANDE I", "Iper", "Iper", "iper"),
    ("IPER", "Iper", "Iper", "iper"),
    ("IL GIGANTE", "Il Gigante", "Il Gigante", "ilgigante"),
    ("ITALMARK", "Italmark", "Italmark", "italmark"),
    # riconosciute, ma senza prezzi nel catalogo: slug nullo
    ("BENNET S.P.A.", "Bennet", "Bennet", None),
    ("TIGROS", "Tigros", "Tigros", None),
    ("U2 SUPERMERCATO", "U2 Supermercato", "Unes", None),
    ("UNES", "Unes", "Unes", None),
    ("IN'S MERCATO S.P.A.", "In's Mercato", "In's", None),
    ("TODIS", "Todis", "Todis", None),
    ("DESPAR", "Despar", "Despar", None),
    ("EUROSPAR", "Eurospar", "Despar", None),                         # non Eurospin
    ("INTERSPAR", "Interspar", "Despar", None),
    ("CRAI", "Crai", "Crai", None),
    ("SIGMA", "Sigma", "Sigma", None),
    ("SELEX", "Selex", "Selex", None),
    ("IPERAL", "Iperal", "Iperal", None),                             # non Iper
    # errori dell'OCR nel nome
    ("CARREF0UR MARKET", "Carrefour Market", "Carrefour", "carrefour"),
    ("L1DL ITALIA", "Lidl", "Lidl", "lidl"),
    ("E S S E L U N G A", "Esselunga", "Esselunga", "esselunga"),
])
def test_catena_dall_intestazione(riga, insegna, catena, slug):
    out = parse_receipt_text([riga, "DOCUMENTO COMMERCIALE", "PANE 1,00", "TOTALE 1,00"], oggi=OGGI)
    assert (out["store_name"], out["store_chain"], out["chain_slug"]) == (insegna, catena, slug)
    assert "Non ho riconosciuto il supermercato." not in out["warnings"]


@pytest.mark.parametrize("riga", [
    "ALIMENTARI DA MARIO SNC", "LATTERIA SOC. COOP. AGRICOLA", "BAR PANORAMA", "RINALDI ALDO", "MACELLERIA ROSSI",
])
def test_negozio_non_riconosciuto_resta_il_nome_stampato(riga):
    out = parse_receipt_text([riga, "DOCUMENTO COMMERCIALE", "PANE 1,00", "TOTALE 1,00"], oggi=OGGI)
    assert (out["store_name"], out["store_chain"], out["chain_slug"]) == (riga, None, None)
    assert "Non ho riconosciuto il supermercato." in out["warnings"]


def test_lo_slug_esce_solo_se_la_catena_e_nel_catalogo():
    # Gli slug veri della tabella `chains`: il parser non ne inventa altri.
    assert parser.SLUG_CATALOGO == {
        "aldi", "carrefour", "conad", "coop", "esselunga", "eurospin", "famila",
        "ilgigante", "iper", "italmark", "lidl", "md", "pam", "penny",
    }
    for _, _, _, slug, _ in parser._CATENE:
        assert slug is None or slug in parser.SLUG_CATALOGO


def test_catena_dal_fondo_dello_scontrino_quando_in_testa_non_c_e():
    out = parse_receipt_text(
        ["SUPERMERCATI ROSSI SRL", "DOCUMENTO COMMERCIALE", "LATTE 1,00", "TOTALE 1,00", "www.esselunga.it"], oggi=OGGI,
    )
    assert (out["store_name"], out["chain_slug"]) == ("Esselunga", "esselunga")
    # ...ma non dal nome di un prodotto
    out = parse_receipt_text(
        ["SUPERMERCATI ROSSI SRL", "DOCUMENTO COMMERCIALE", "LATTE CONAD 1,00", "TOTALE 1,00"], oggi=OGGI,
    )
    assert (out["store_name"], out["store_chain"]) == ("SUPERMERCATI ROSSI SRL", None)


# ═════════════════════════════════════════════════════════════════════════════
# Data e ora
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("riga,data,ora", [
    ("28-11-2026 18:42", "2026-11-28", "18:42"),
    ("28/11/26 18:42", "2026-11-28", "18:42"),
    ("2026-11-28", "2026-11-28", None),
    ("28.11.2026 18.42", "2026-11-28", "18:42"),
    ("28/11/2026 18:42:10", "2026-11-28", "18:42"),
    ("DATA 28/11/2026 ORA 9:05", "2026-11-28", "09:05"),
    ("03-09-2026", "2026-09-03", None),
    ("3/9/26 7:30", "2026-09-03", "07:30"),
    ("DOCUMENTO N. 0123-0045 28-11-2026 18:42", "2026-11-28", "18:42"),
    ("2B-11-2O26 l8:42", "2026-11-28", "18:42"),              # errori dell'OCR
])
def test_data_e_ora(riga, data, ora):
    out = corpo("LATTE 1,00", "TOTALE 1,00", riga)
    assert (out["purchase_date"], out["purchase_time"]) == (data, ora)
    assert not any("data" in w for w in out["warnings"])
    assert out["items_count"] == 1                             # "18.42" non e' un prezzo


def test_ora_sulla_riga_accanto_alla_data():
    out = corpo("LATTE 1,00", "TOTALE 1,00", "DATA 28/11/2026", "ORA 18:42")
    assert (out["purchase_date"], out["purchase_time"]) == ("2026-11-28", "18:42")


def test_la_data_di_validita_di_un_buono_non_e_la_data_dell_acquisto():
    out = corpo("LATTE 1,00", "TOTALE 1,00", "BUONO VALIDO FINO AL 15/12/2025", "03/09/2026 18:05")
    assert (out["purchase_date"], out["purchase_time"]) == ("2026-09-03", "18:05")


@pytest.mark.parametrize("riga", ["28-11-2028 18:42", "31/02/2026", "28/11/1999", "45/13/2026"])
def test_data_impossibile_o_nel_futuro_non_viene_restituita(riga):
    out = corpo("LATTE 1,00", "TOTALE 1,00", riga)
    assert out["purchase_date"] is None and out["purchase_time"] is None
    assert any("data" in w for w in out["warnings"])


def test_data_assente():
    out = corpo("LATTE 1,00", "TOTALE 1,00")
    assert out["purchase_date"] is None
    assert "Non ho trovato la data dello scontrino." in out["warnings"]


# ═════════════════════════════════════════════════════════════════════════════
# Totale e controllo della somma
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("riga", [
    "TOTALE COMPLESSIVO 23,40", "TOTALE COMPLESSIVO € 23,40", "TOTALE EURO 23,40", "TOTALE € 23,40", "TOTALE EUR 23,40",
    "TOTALE 23,40", "TOTALE: 23,40", "TOT. EURO 23,40", "** TOTALE ** 23,40", "Totale complessivo 23.40",
    "IMPORTO PAGATO 23,40", "TOTALE DA PAGARE 23,40", "T0TALE C0MPLESSIV0 23,4O", "TOTALE COMPLESSIVO 2340",
    "T O T A L E  E U R O  2 3 , 4 0",
])
def test_forme_del_totale(riga):
    out = corpo("SPESA GROSSA 23,40", riga)
    assert out["total_amount"] == 23.40 and out["total_check"] == "ok"
    assert out["items_count"] == 1                             # il totale non e' un articolo


def test_fra_piu_totali_vince_il_piu_affidabile():
    out = corpo("LATTE 10,00", "SUBTOTALE 10,00", "TOTALE SCONTI 3,00", "IMPORTO PAGATO 9,98",
                "TOTALE EURO 10,01", "TOTALE COMPLESSIVO 10,00")
    assert out["total_amount"] == 10.0
    out = corpo("LATTE 10,00", "IMPORTO PAGATO 9,98", "TOTALE EURO 10,01")
    assert out["total_amount"] == 10.01


def test_totale_e_importo_su_due_righe():
    assert corpo("LATTE 1,00", "TOTALE COMPLESSIVO", "1,00")["total_amount"] == 1.0
    assert corpo("LATTE 1,00", "TOTALE", "COMPLESSIVO 1,00")["total_amount"] == 1.0


def test_il_subtotale_non_e_il_totale():
    out = corpo("LATTE 1,29", "PANE 1,00", "SUBTOTALE 2,29")
    assert out["total_amount"] is None and out["total_check"] == "unknown"
    assert "Non ho trovato il totale dello scontrino." in out["warnings"]
    # contante e resto ci sono, ma il totale non si ricava: non si inventa
    out = corpo("LATTE 1,29", "PANE 1,00", "CONTANTE 5,00", "RESTO 2,71")
    assert out["total_amount"] is None and out["total_check"] == "unknown"


@pytest.mark.parametrize("totale,esito", [
    ("2,29", "ok"), ("2,30", "ok"), ("2,27", "ok"), ("2,34", "ok"), ("2,24", "ok"),   # pochi centesimi
    ("2,35", "mismatch"), ("2,23", "mismatch"), ("3,29", "mismatch"), ("22,90", "mismatch"),
])
def test_confronto_fra_somma_e_totale(totale, esito):
    out = corpo("LATTE 1,29", "PANE 1,00", f"TOTALE COMPLESSIVO {totale}")
    assert out["sum_items"] == 2.29 and out["total_check"] == esito
    avviso = [w for w in out["warnings"] if "diversa dal totale" in w]
    assert bool(avviso) == (esito == "mismatch")
    if avviso:
        assert avviso == [
            f"La somma degli articoli (2,29 EUR) e' diversa dal totale dello scontrino ({totale} EUR): controlla le righe."
        ]


# ═════════════════════════════════════════════════════════════════════════════
# Rumore dell'OCR
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("riga,prezzo", [
    ("LATTE PS 1L O,99", 0.99), ("LATTE PS 1L 0,9O", 0.90), ("LATTE PS 1L 1O,5O", 10.50),      # O per 0
    ("LATTE PS 1L l,29", 1.29), ("LATTE PS 1L I,29", 1.29), ("LATTE PS 1L 1,l9", 1.19),         # l e I per 1
    ("LATTE PS 1L |,29", 1.29), ("LATTE PS 1L I2,99", 12.99), ("LATTE PS 1L l2,99", 12.99),
    ("LATTE PS 1L 1,2S", 1.25), ("LATTE PS 1L S,99", 5.99), ("LATTE PS 1L 5,S0", 5.50),         # S per 5
    ("LATTE PS 1L 1,Z9", 1.29), ("LATTE PS 1L 1,B9", 1.89),                                     # Z per 2, B per 8
    ("LATTE PS 1L O,99 B", 0.99), ("LATTE PS 1L 4,00% O,99", 0.99),
])
def test_cifre_lette_come_lettere_nel_prezzo(riga, prezzo):
    out = corpo(riga, "TOTALE 99,99")
    assert voci(out) == [("LATTE PS 1L", 1, prezzo, prezzo, 0.0)]


def test_le_lettere_del_nome_non_diventano_cifre():
    # "1L" resta un litro: accanto al prezzo c'e' una colonna incollata, non un "111,29".
    assert voci(corpo("LATTE PS 1L1,29", "TOTALE 1,29")) == [("LATTE PS 1L", 1, 1.29, 1.29, 0.0)]
    assert nomi(corpo("OLIO SOLE 1L 2,99", "BIBITA ZERO 0,99", "TOTALE 3,98")) == ["OLIO SOLE 1L", "BIBITA ZERO"]


def test_parole_chiave_con_cifre_al_posto_delle_lettere():
    out = corpo("LATTE 1,29", "5CONTO FIDATY -0,29", "SUBT0TALE 1,00", "T0TALE C0MPLESSIVO 1,00",
                "C0NTANTE 5,00", "RE5TO 4,00")
    assert voci(out) == [("LATTE", 1, 1.29, 1.00, 0.29)]
    assert out["total_amount"] == 1.0 and out["total_check"] == "ok"


def test_quantita_con_cifre_lette_male():
    out = corpo("MELE 1,81", "O,456 kg x 3,98 €/kg", "LATTE 2,58", "2 x l,29", "TOTALE 4,39")
    assert voci(out) == [("MELE", 0.456, 3.98, 1.81, 0.0), ("LATTE", 2, 1.29, 2.58, 0.0)]


def test_segni_tipografici_e_spazi_strani():
    per, meno, nbsp = chr(0xD7), chr(0x2013), chr(0xA0)
    out = corpo(f"LATTE{nbsp}PS{nbsp}1L{nbsp}{nbsp}2,58", f"2 {per} 1,29", f"SCONTO {meno}0,58", "TOTALE\t2,00")
    assert voci(out) == [("LATTE PS 1L", 2, 1.29, 2.00, 0.58)]
    assert out["total_amount"] == 2.0 and out["total_check"] == "ok"


def test_prezzo_senza_separatore_solo_se_qualcosa_lo_conferma():
    # "500" in fondo a un nome non e' 5,00: senza conferma resta testo, e il prezzo vero e' sotto.
    out = corpo("PASTA BARILLA 500", "0,99", "TOTALE 0,99")
    assert voci(out) == [("PASTA BARILLA 500", 1, 0.99, 0.99, 0.0)]
    # stessa cosa per "3 33" (tre lattine da 33): con il prezzo sotto e' parte del nome
    out = corpo("BIRRA MORETTI 3 33", "2,49", "TOTALE 2,49")
    assert voci(out) == [("BIRRA MORETTI 3 33", 1, 2.49, 2.49, 0.0)]


# ═════════════════════════════════════════════════════════════════════════════
# Avvisi
# ═════════════════════════════════════════════════════════════════════════════

def test_avviso_poche_righe_leggibili():
    out = corpo("LATTE 1,29", "PAN@ C0M#NE", "BISC0TTI ??", "YOG", "PANE 1,00", "TOTALE 9,00")
    assert nomi(out) == ["LATTE", "PANE"]
    assert out["warnings"][:2] == [
        "Poche righe leggibili: 3 righe non sono chiare, controlla che non manchi nessun articolo.",
        "La somma degli articoli (2,29 EUR) e' diversa dal totale dello scontrino (9,00 EUR): controlla le righe.",
    ]


def test_avviso_nessun_articolo():
    out = corpo("ciao", "come va", "TOTALE 9,00")
    assert out["items"] == [] and out["items_count"] == 0 and out["sum_items"] == 0.0
    assert out["total_amount"] == 9.0 and out["total_check"] == "unknown"
    assert out["warnings"][0] == "Non ho riconosciuto nessun articolo: rifai la foto piu' da vicino e con piu' luce."


def test_scontrino_pulito_non_ha_avvisi():
    for testo in (ESSELUNGA, LIDL, EUROSPIN, CONAD, CARREFOUR, MD, PENNY_RIGHE_SPEZZATE, PAM_COLONNE_FUSE):
        assert leggi(testo)["warnings"] == []


def test_gli_avvisi_sono_frasi_in_italiano():
    out = parse_receipt_text(["x"], oggi=OGGI)
    assert out["warnings"] and all(isinstance(w, str) and w[0].isupper() and w.endswith(".") for w in out["warnings"])


# ═════════════════════════════════════════════════════════════════════════════
# Robustezza: mai un'eccezione, mai un'uscita che non si possa spedire
# ═════════════════════════════════════════════════════════════════════════════

def _controlla_forma(out: dict) -> None:
    assert set(out) == CHIAVI_SCONTRINO
    assert out["items_count"] == len(out["items"])
    assert out["total_check"] in ("ok", "mismatch", "unknown")
    assert out["total_amount"] is None or out["total_amount"] > 0
    somma = 0
    for a in out["items"]:
        assert set(a) == CHIAVI_ARTICOLO
        assert a["name"] and len(a["name"]) <= parser.MAX_CARATTERI_RIGA
        assert a["quantity"] > 0 and a["unit_price"] >= 0 and a["discount"] >= 0 and a["total_price"] >= 0
        assert a["kind"] in ("product", "bag", "deposit", "generic")
        somma += round(a["total_price"] * 100)
    assert abs(somma - round(out["sum_items"] * 100)) <= 1
    assert all(isinstance(w, str) and w for w in out["warnings"])
    json.dumps(out, ensure_ascii=False).encode("utf-8")


@pytest.mark.parametrize("ingresso", [
    None, [], "", [""], ["   ", "\t"], 42, 3.5, {"a": 1}, [None, 3, b"bytes", ["x"]],
    ["-" * 300, "=" * 300, "*" * 10], ["€" * 500], ["%%%% 1,29 %%%"], ["x 1,29"], ["2 x"], ["1,29"],
    ["TOTALE"], ["TOTALE COMPLESSIVO", "DOCUMENTO COMMERCIALE"], ["SCONTO -1,00"], ["STORNO 1,00"],
    ["N.PEZZI 3"], ["0,456 kg x 3,98"], ["28-11-2026"], ["DOCUMENTO COMMERCIALE"] * 50,
    [chr(0xD83D), chr(0) + chr(1), chr(0x202E) + "PANE 1,00"],      # surrogato isolato, controlli, bidi
    ["中文 1,29", "١٢٣", "😀 1,00", "Ⅷ ½ ² ㎏ ‰"],
])
def test_ingresso_strano_non_fa_mai_eccezione(ingresso):
    out = parser._interpreta(ingresso, OGGI)       # la funzione interna: nessuna rete di sicurezza
    _controlla_forma(out)
    assert parse_receipt_text(ingresso, oggi=OGGI) == out


def test_testo_vuoto():
    for vuoto in (None, [], "", ["", "  "]):
        out = parse_receipt_text(vuoto, oggi=OGGI)
        assert out["items"] == [] and out["total_amount"] is None and out["total_check"] == "unknown"
        assert out["store_name"] is None and out["purchase_date"] is None
        assert out["warnings"] == [
            "Non ho trovato testo leggibile: rifai la foto con piu' luce e lo scontrino ben disteso."
        ]


def test_testo_unico_con_gli_a_capo_vale_come_lista_di_righe():
    assert parse_receipt_text(ESSELUNGA, oggi=OGGI) == leggi(ESSELUNGA)
    assert parse_receipt_text(ESSELUNGA.replace("\n", "\r\n"), oggi=OGGI) == leggi(ESSELUNGA)


def test_righe_lunghissime_e_testo_enorme():
    out = parser._interpreta(["A" * 100_000, "1,29 " * 50_000, "LATTE 1,29", "TOTALE 1,29"], OGGI)
    _controlla_forma(out)
    assert ("LATTE", 1, 1.29, 1.29, 0.0) in voci(out)
    # oltre il limite si legge solo l'inizio, e lo si dice
    out = parser._interpreta(["DOCUMENTO COMMERCIALE"] + [f"PRODOTTO {i} 1,00" for i in range(1000)], OGGI)
    _controlla_forma(out)
    assert out["items_count"] == parser.MAX_RIGHE - 1
    assert out["warnings"][0] == "Testo troppo lungo: ho letto solo le prime 400 righe."


def test_spazzatura_casuale():
    pezzi = [
        "LATTE", "PANE", "TOTALE", "COMPLESSIVO", "SUBTOTALE", "SCONTO", "PROMO", "STORNO", "RESO", "CAUZIONE", "x", "X",
        "*", "kg", "€", "EUR", "/kg", "%", "4,00%", "22%", "VI", "A", "B", "S", "-", "N.PEZZI", "QTA", "PZ", "1,29",
        "0,50", "0,456", "129", "1 29", "O,99", "l,29", "1,2S", "-0,50", "0,50-", "28-11-2026", "28/11/26", "18:42",
        "18.42", "DOCUMENTO", "COMMERCIALE", "di cui IVA", "RESTO", "CONTANTE", "PAGAMENTO", "IMPORTO", "ARTICOLI",
        "12", "2", "0", "8001234567890", "ESSELUNGA", "COOP", "VIA", "P.IVA", "ORA", "BUONO", "PUNTI", "T O T A L E",
        "", " ", "\t", "'", '"', ".", ",", ":", "(", "#", "@", chr(0xE9), chr(0xDF), chr(0xA0), chr(0xD83D), chr(0),
        chr(0x1F600), chr(0x4E2D), chr(0x663), chr(0xBD), chr(0xD7), chr(0x2212),
    ]
    caratteri = "ABCDEILMNOPRSTUVZ abcdeilmnoprstu0123456789,.-*%€xX/:'  "
    caso = random.Random(20261128)
    for _ in range(400):
        righe = []
        for _ in range(caso.randint(0, 30)):
            if caso.random() < 0.6:
                righe.append(" ".join(caso.choice(pezzi) for _ in range(caso.randint(0, 8))))
            else:
                righe.append("".join(caso.choice(caratteri) for _ in range(caso.randint(0, 60))))
        _controlla_forma(parser._interpreta(righe, OGGI))


def test_un_errore_interno_non_arriva_a_chi_chiama(monkeypatch):
    def rotto(*args, **kwargs):
        raise RuntimeError("guasto")
    monkeypatch.setattr(parser, "_interpreta", rotto)
    out = parse_receipt_text(["LATTE 1,29"], oggi=OGGI)
    _controlla_forma(out)
    assert out["items"] == [] and out["warnings"] == ["Non sono riuscito a leggere questo scontrino."]


def test_il_parser_e_puro_niente_database_niente_rete():
    import inspect
    sorgente = inspect.getsource(parser)
    for vietato in ("sqlalchemy", "httpx", "requests", "anthropic", "socket", "open(", "logging", "os.environ"):
        assert vietato not in sorgente, vietato
