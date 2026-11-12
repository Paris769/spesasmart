"""Eurospin: stato completo, ereditarieta stabile e transazione atomica."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from scraping.spiders.eurospin_spider import EurospinSpider, SOURCE, _price_state

PID, SID, OTHER = (UUID(int=n) for n in (1, 2, 3))
PRODUCT = dict(barcode="eurospin_123", name="Latte 1 l", brand="Marca",
               image_url="immagine", price=1.2, original_price=None,
               promo_label=None, price_per_unit=1.2)


def price(**changes):
    row = dict(store_id=str(SID), price=Decimal("1.20"), original_price=None,
               promo_label=None, price_per_unit=Decimal("1.2000"), in_stock=True,
               promo_expires=None, source=SOURCE, is_current=True, quarantined=False)
    row.update(changes)
    return row


class FakeDB:
    def __init__(self, rows=None, direct=True):
        self.rows = deepcopy(rows if rows is not None else [price()])
        self.product = {k: PRODUCT[k] for k in ("name", "brand", "image_url")}
        self.direct = direct
        self.product_updates = self.inserts = self.refreshes = self.closures = 0
        self.in_transaction = False
        self.fail_insert = False
        self.rolled_back = False

    @asynccontextmanager
    async def transaction(self):
        snapshot = deepcopy(self.rows)
        self.in_transaction = True
        try:
            yield
        except Exception:
            self.rows = snapshot
            self.rolled_back = True
            raise
        finally:
            self.in_transaction = False

    async def fetch(self, sql, *args):
        assert self.in_transaction
        if "FROM products" in sql:
            return [dict(id=PID, barcode=PRODUCT["barcode"])] if self.direct else []
        if "FROM product_aliases" in sql:
            return [dict(product_id=PID, alias_barcode=PRODUCT["barcode"])]
        if "FOR UPDATE" in sql:
            assert "source = $3" in sql and "quarantined" in sql
            return [deepcopy(r) for r in self.rows if r["is_current"]
                    and r["source"] == args[2] and r["store_id"] in args[1]]
        assert "DISTINCT ON (store_id)" in sql and "source = ANY($3::text[])" in sql
        result = {}
        for row in reversed(self.rows):
            expiry = row["promo_expires"]
            original = row["original_price"]
            if (row["store_id"] in args[1] and row["source"] in args[2]
                and not row["quarantined"] and expiry and expiry >= date.today()
                and (original is None or original > Decimal(str(args[3])))):
                result.setdefault(row["store_id"], deepcopy(row))
        return list(result.values())

    async def execute(self, sql, *args):
        assert self.in_transaction
        if "UPDATE products" in sql:
            assert "name IS DISTINCT FROM $2" in sql
            assert "brand IS DISTINCT FROM COALESCE($3, brand)" in sql
            assert "image_url IS DISTINCT FROM COALESCE($4, image_url)" in sql
            new = dict(name=args[1], brand=args[2] or self.product["brand"],
                       image_url=args[3] or self.product["image_url"])
            if new != self.product:
                self.product_updates += 1
                self.product = new
        elif "SET scraped_at" in sql:
            assert "source = $3" in sql and "in_stock =" not in sql
            for r in self.rows:
                if r["is_current"] and r["store_id"] in args[1] and r["source"] == args[2]:
                    r["scraped_at"] = args[3]
                    self.refreshes += 1
        else:
            assert "SET is_current = FALSE" in sql
            for r in self.rows:
                if r["is_current"] and r["store_id"] in args[1]:
                    r["is_current"] = False
                    self.closures += 1
        return "UPDATE 1"

    async def executemany(self, sql, values):
        assert self.in_transaction
        assert "promo_expires" in sql and "in_stock" in sql
        if self.fail_insert:
            raise RuntimeError("insert fallito")
        for v in values:
            self.rows.append(price(store_id=str(v[1]), price=v[2], original_price=v[3],
                promo_label=v[4], price_per_unit=v[5], in_stock=v[6], promo_expires=v[7],
                source=v[8], scraped_at=v[9]))
            self.inserts += 1


def run(db, product=None, stores=None):
    return asyncio.run(EurospinSpider(None, db)._upsert_product_prices(
        product or dict(PRODUCT), stores or [str(SID)]))


@pytest.mark.parametrize("field,old,new", [
    ("price", 1.2, 1.3), ("promo_label", "Vecchia", "Nuova"),
    ("original_price", 2.0, 2.5), ("original_price", None, 2.0),
    ("original_price", 2.0, None), ("price_per_unit", None, 1.2),
    ("price_per_unit", 1.2, None), ("promo_label", None, "Promo"),
    ("promo_label", "Promo", None), ("in_stock", False, True),
    ("in_stock", True, False), ("in_stock", None, True),
])
def test_storicizza_ogni_differenza_significativa(field, old, new):
    db = FakeDB([price(**{field: old})])
    incoming = dict(PRODUCT, **{field: new})
    assert run(db, incoming)
    assert db.closures == db.inserts == 1
    assert db.refreshes == 0
    assert db.rows[-1][field] == new


def test_identico_solo_conferma_freschezza():
    db = FakeDB()
    run(db)
    assert db.inserts == db.closures == db.product_updates == 0
    assert db.refreshes == 1 and db.rows[0].get("scraped_at")


def test_differenza_prodotto_condizionata():
    db = FakeDB()
    run(db, dict(PRODUCT, name="Latte nuovo"))
    run(db, dict(PRODUCT, name="Latte nuovo"))
    assert db.product_updates == 1


def test_fonte_diversa_non_conferma_rilevazione():
    db = FakeDB([price(source="flyer")])
    run(db)
    assert db.closures == db.inserts == 1
    assert db.refreshes == 0
    assert db.rows[-1]["source"] == SOURCE


def test_promo_ereditata_non_oscilla_al_secondo_passaggio():
    expiry = date.today() + timedelta(days=10)
    db = FakeDB([price(source="flyer", original_price=Decimal("2.00"),
                       promo_label="Volantino", promo_expires=expiry)])
    run(db)
    assert db.rows[-1]["promo_label"] == "Volantino"
    assert db.rows[-1]["promo_expires"] == expiry
    # Anche se il prune elimina il flyer, la riga arricchita conserva la promo.
    db.rows = [r for r in db.rows if r["is_current"]]
    run(db)
    assert db.inserts == db.closures == 1
    assert db.refreshes == 1


@pytest.mark.parametrize("extra", [
    dict(promo_expires=date.today() - timedelta(days=1)),
    dict(quarantined=True), dict(source="altra_fonte"), dict(original_price=1.0),
])
def test_promo_inapplicabile_non_ereditata(extra):
    row = price(source="flyer", promo_label="Promo", original_price=2.0,
                promo_expires=date.today() + timedelta(days=1))
    row.update(extra)
    db = FakeDB([row])
    run(db)
    assert db.rows[-1]["promo_expires"] is None
    assert db.rows[-1]["promo_label"] is None


def test_transazione_ripristina_chiusura_se_insert_fallisce():
    db = FakeDB()
    db.fail_insert = True
    with pytest.raises(RuntimeError, match="insert fallito"):
        run(db, dict(PRODUCT, price=1.5))
    assert db.rolled_back and db.rows[0]["is_current"]


def test_alias_non_modifica_superstite():
    db = FakeDB(direct=False)
    run(db, dict(PRODUCT, name="Nome diverso"))
    assert db.product_updates == 0
    assert db.refreshes == 1


def test_negozi_con_stati_diversi():
    db = FakeDB([price(), price(store_id=str(OTHER), original_price=2.0)])
    run(db, stores=[str(SID), str(OTHER)])
    assert db.inserts == db.closures == db.refreshes == 1


def test_dry_run_non_accede_al_db():
    assert asyncio.run(EurospinSpider(None, object(), dry_run=True)._upsert_product_prices(
        dict(PRODUCT), [str(SID)]))


def test_precisione_numeric_come_postgres():
    assert _price_state(price(price=1.205))[0] == Decimal("1.21")
    assert _price_state(price(price_per_unit=1.23445))[3] == Decimal("1.2345")


def test_quarantena_con_stesso_prezzo_non_viene_riscritta():
    db = FakeDB([price(quarantined=True)])
    run(db)
    assert db.inserts == db.closures == db.refreshes == 0
    assert db.rows[0]["quarantined"] and db.rows[0]["is_current"]


def test_quarantena_superata_da_prezzo_nuovo():
    db = FakeDB([price(quarantined=True)])
    run(db, dict(PRODUCT, price=1.5))
    assert db.closures == db.inserts == 1
    assert not db.rows[-1]["quarantined"] and db.rows[-1]["price"] == 1.5
