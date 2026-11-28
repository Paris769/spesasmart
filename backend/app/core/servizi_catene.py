"""Condizioni della spesa online per catena: minimo d'ordine e costo del servizio.

Servono al piano "1+1" (services/piano_netto.py) per dire quanto costa DAVVERO
una spesa divisa su piu' negozi. Ogni valore porta fonte e data di lettura:
le catene cambiano soglie e tariffe, e un valore vecchio presentato come certo
e' peggio di un valore assente.

Regole:
- None significa "non lo sappiamo": il piano lo dichiara e parla di
  risparmio sui soli prodotti, invece di inventare uno zero.
- `verificato=False` quando la fonte e' secondaria o le fonti ufficiali si
  contraddicono: per prudenza si usa il minimo piu' alto.
- Valgono solo per i negozi "online" (external_id '%-online'): nei negozi
  fisici si compra alla cassa, senza minimo ne' costo di servizio.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

Tariffa = Callable[[float], Optional[float]]


def _fissa(valore: Optional[float]) -> Tariffa:
    return lambda _subtotale: valore


def _esselunga_consegna(subtotale: float) -> Optional[float]:
    # FAQ Esselunga: 7,90 EUR, 6,90 EUR sopra i 110 EUR.
    return 6.90 if subtotale > 110 else 7.90


# Carrefour CGV art. 7.3: 0,24 EUR fissi per i sacchetti, consegna e ritiro.
_CARREFOUR_SACCHETTI = 0.24


def _carrefour_consegna(subtotale: float) -> Optional[float]:
    # Carrefour CGV art. 7.4: 7,50 EUR sotto 50, 4,50 da 50, gratis da 130.
    if subtotale >= 130:
        tariffa = 0.0
    elif subtotale >= 50:
        tariffa = 4.50
    else:
        tariffa = 7.50
    return round(tariffa + _CARREFOUR_SACCHETTI, 2)


@dataclass(frozen=True)
class Servizio:
    minimo: Optional[float]
    costo: Tariffa


@dataclass(frozen=True)
class CondizioniCatena:
    ritiro: Optional[Servizio]
    consegna: Optional[Servizio]
    fonte: str
    letto_il: str
    verificato: bool
    nota: str = ""


SERVIZI_CATENE: dict[str, CondizioniCatena] = {
    "esselunga": CondizioniCatena(
        # Clicca e Vai / Locker: minimo 40 EUR, ritiro gratuito (0,10 EUR a
        # sacchetto, non conteggiati: il numero di sacchetti non si conosce).
        # Esselunga a Casa: minimo 60 EUR, 7,90 EUR (6,90 sopra 110 EUR);
        # prima consegna gratuita, over 70 e abbonati non modellati.
        ritiro=Servizio(minimo=40.0, costo=_fissa(0.0)),
        consegna=Servizio(minimo=60.0, costo=_esselunga_consegna),
        fonte="https://spesaonline.esselunga.it/commerce/nav/supermercato/customer-faq",
        letto_il="2026-11-28",
        verificato=True,
        nota="Ritiro gratuito, 0,10 EUR a sacchetto esclusi; consegna 7,90 EUR (6,90 sopra 110 EUR).",
    ),
    "carrefour": CondizioniCatena(
        # CGV art. 2.3 e 7.2: 25 EUR ritiro (gratuito), 35 EUR consegna. Una
        # FAQ della guida dice 25 anche per la consegna: vale il contratto.
        ritiro=Servizio(minimo=25.0, costo=_fissa(_CARREFOUR_SACCHETTI)),
        consegna=Servizio(minimo=35.0, costo=_carrefour_consegna),
        fonte="https://www.carrefour.it/condizioni-generali-di-vendita.html",
        letto_il="2026-11-28",
        verificato=True,
        nota="Ritiro gratuito; consegna 7,50 / 4,50 / gratis da 130 EUR; 0,24 EUR di sacchetti.",
    ),
}


# Negozi e-commerce con sola consegna che nel database sono registrati come
# punti vendita (external_id senza '-online'): vedi geo_coverage.py. Per il
# piano sono spesa online con consegna, con condizioni non ancora note.
SOLO_CONSEGNA = frozenset({"pam-a-casa", "easycoop-c_901"})


def condizioni(chain_slug: Optional[str]) -> Optional[CondizioniCatena]:
    return SERVIZI_CATENE.get((chain_slug or "").lower())
