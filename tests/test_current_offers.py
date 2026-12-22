"""Current quotes require both a fresh observation and a matching successful check."""
from datetime import date
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

import app


class OfferTests(unittest.TestCase):
    def setUp(self):
        self.today = date(2026, 12, 22)
        self.catalog = pd.DataFrame(dict(supplier=list("ABCDE"), sku=["24"] * 5))
        self.current = self.catalog.iloc[:4].assign(
            price=80., regular_price=100., is_promo=True, reported_discount=20.,
            date=pd.Timestamp("2026-12-22"), checked_at=pd.Timestamp("2026-12-22 09:50", tz=app.KYIV))
        self.attempts = self.catalog.assign(
            status=["ok", "error", "out_of_stock", "price_missing", "out_of_stock"],
            checked_at=pd.Timestamp("2026-12-22 17:20", tz=app.KYIV))

    def offers(self):
        return app.current_offers(self.catalog, self.current, self.attempts, self.today)

    def test_unchanged_evening_and_failed_checks_keep_history(self):
        original = self.current.copy()
        rows = self.offers()
        self.assertEqual(list(rows.confirmed), [True, False, False, False, False])
        self.assertEqual(list(rows.offer_status), ["Подтверждена", "⚠ Не подтверждена",
                                                  "Нет в наличии", "Без цены", "Нет в наличии"])
        self.assertEqual(rows.loc[1, "price"], 80)
        self.assertTrue(app.table_prices(rows).loc[2:, app.PRICE_FIELDS].isna().all().all())
        pd.testing.assert_frame_equal(self.current, original)

    def test_missing_unknown_old_or_future_status_cannot_confirm(self):
        self.attempts = app.empty_attempts()
        self.assertFalse(self.offers().confirmed.any())
        for ts in ["2026-12-22 09:00", "2026-12-21 17:20", "2026-12-23 17:20"]:
            self.attempts = self.catalog.assign(status="ok", checked_at=pd.Timestamp(ts, tz=app.KYIV))
            self.assertFalse(self.offers().confirmed.any())
        self.attempts = self.catalog.assign(status="unknown", checked_at=pd.Timestamp("2026-12-22 17:20", tz=app.KYIV))
        self.assertFalse(self.offers().confirmed.any())

    def test_yesterday_is_fresh_but_day_before_is_hidden(self):
        self.today = date(2026, 12, 23)
        self.assertTrue(self.offers().confirmed.iloc[0])
        self.today = date(2026, 12, 24)
        self.assertTrue(self.offers().price.isna().all())

    def test_same_day_price_required_even_when_status_says_ok(self):
        self.attempts["checked_at"] += pd.Timedelta(days=1)
        self.today = date(2026, 12, 23)
        self.assertFalse(self.offers().confirmed.any())

    def test_duplicate_diagnostic_keys_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "HISTORY", Path(folder) / "history.csv"):
            pd.concat([self.attempts] * 2).assign(reason="").to_csv(
                Path(folder) / "collection_status.csv", index=False)
            with self.assertRaises(ValueError):
                app.load_attempts()

    def test_dashboard_excludes_unconfirmed_minimum_and_promo_without_erasing_history(self):
        script = """
import pandas as pd
from datetime import date
from app import current_offers, show_comparison, show_promo_history, KYIV, st
today = date(2026,12,22)
items = pd.DataFrame(dict(supplier=["A","B","C"], sku=["24"]*3))
mapping = items.assign(product_id="1", canonical_name="Гранат", unit="кг", match_type="equivalent")
data = items.assign(product="Гранат", url="https://example.org", price=[60.,80.,90.],
                    regular_price=[100.,None,None], is_promo=[True,False,False],
                    reported_discount=[40.,0.,0.], discount_pct=[40.,0.,0.],
                    date=pd.Timestamp(today), checked_at=pd.Timestamp("2026-12-22 09:50",tz=KYIV))
attempts = items.assign(status=["error","ok","ok"], checked_at=pd.Timestamp("2026-12-22 17:20",tz=KYIV))
offers = current_offers(items,data,attempts,today)
confirmed = offers.loc[offers.confirmed]
show_comparison(data,today,mapping,confirmed)
show_promo_history(data,confirmed.loc[confirmed.is_promo],today,mapping,st.container())
"""
        at = AppTest.from_string(script, default_timeout=10).run()
        self.assertFalse(at.exception)
        self.assertEqual([m.value for m in at.metric[:4]], ["80,00 ₴", "90,00 ₴", "10,00 ₴", "12,50%"])
        self.assertEqual(at.metric[4].value, "0")
        self.assertEqual(at.dataframe[0].value.iloc[0]["A"], 60.)
        self.assertEqual(at.dataframe[1].value.iloc[0]["status"], "Неизвестно")
