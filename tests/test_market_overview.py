"""Market summary and single-product comparisons must agree on confirmed quotes."""
import unittest

import pandas as pd
from streamlit.testing.v1 import AppTest

from app import market_table, style_market


class MarketOverviewTests(unittest.TestCase):
    def setUp(self):
        self.mapping = pd.DataFrame([
            ("01", "Лимон, кг", "АТБ", "1", "exact"),
            ("01", "Лимон, кг", "Фора", "1", "equivalent"),
            ("01", "Лимон, кг", "Варус", "1", "equivalent"),
            ("02", "Ківі, шт", "АТБ", "2", "equivalent"),
            ("02", "Ківі, шт", "Фора", "2", "unmatched"),
            ("03", "Лайм, кг", "Фора", "3", "equivalent"),
            ("04", "Хурма, кг", "Фора", "4", "unmatched"),
        ], columns=["product_id", "canonical_name", "supplier", "sku", "match_type"])
        self.confirmed = self.mapping.iloc[:5][["supplier", "sku"]].assign(
            price=[80., 80., 100., 40., 10.], is_promo=[True, False, True, pd.NA, False])

    def test_ties_promotions_and_numeric_spread(self):
        rows, minima, promos = market_table(self.mapping, self.confirmed)
        self.assertEqual(rows.loc["01", "spread_pct"], 25)
        self.assertEqual(set(minima.columns[minima.loc["01"]]), {"Фора", "АТБ"})
        self.assertEqual(set(promos.columns[promos.loc["01"]]), {"Варус", "АТБ"})
        style = style_market(rows, minima, promos)
        html = style.to_html()
        self.assertIn("✓ 80,00 ₴ · акция", html)
        self.assertIn("✓ 80,00 ₴</td>", html)
        self.assertIn("100,00 ₴ · акция", html)
        self.assertIn("25,00%", html)
        self.assertTrue(pd.api.types.is_numeric_dtype(style.data["АТБ"]))

    def test_missing_unmatched_and_one_supplier_have_no_minimum(self):
        rows, minima, promos = market_table(self.mapping, self.confirmed)
        self.assertNotIn("04", rows.index)
        self.assertTrue(pd.isna(rows.loc["02", "Фора"]))
        self.assertEqual(rows.loc["02", "АТБ"], 40)
        self.assertTrue(rows.loc[["02", "03"], "spread_pct"].isna().all())
        self.assertFalse(minima.loc[["02", "03"]].any().any())
        self.assertFalse(promos.loc["02"].any())
        self.assertIn("—", style_market(rows.iloc[1:], minima, promos).to_html())

    def test_equal_prices_are_zero_spread_and_all_minima(self):
        rows, minima, _ = market_table(self.mapping, self.confirmed.assign(price=22.))
        self.assertEqual(rows.loc["01", "spread_pct"], 0)
        self.assertTrue(minima.loc["01"].all())

    def test_no_confirmations_preserves_empty_quotes(self):
        rows, minima, promos = market_table(self.mapping, self.confirmed.iloc[:0])
        self.assertTrue(rows.drop(columns="canonical_name").isna().all().all())
        self.assertFalse(minima.any().any())
        self.assertFalse(promos.any().any())

    def test_market_sort_is_global_and_resets_only_its_own_page(self):
        at = AppTest.from_string("""
import pandas as pd
import streamlit as st
from app import show_market
items = pd.DataFrame([(str(i), f"Товар {i:02}", s, str(i), "exact", 100. if s=="A" else 100.+i, False)
                      for i in range(17) for s in ("A","B")],
                     columns=["product_id","canonical_name","supplier","sku","match_type","price","is_promo"])
st.session_state.compare_page = 2
show_market(items.drop(columns=["price","is_promo"]),items[["supplier","sku","price","is_promo"]])
""", default_timeout=10).run()
        self.assertFalse(at.exception)
        self.assertEqual(len(at.dataframe[0].value), 15)
        self.assertEqual(at.dataframe[0].value.spread_pct.iloc[0], 16)
        at.button(key="market_page_2").click().run()
        self.assertEqual(len(at.dataframe[0].value), 2)
        at.selectbox(key="market_order").select("Сначала меньший разброс").run()
        self.assertFalse(at.exception)
        self.assertEqual(at.session_state["market_page"], 1)
        self.assertEqual(at.session_state["compare_page"], 2)
        self.assertEqual(at.dataframe[0].value.spread_pct.iloc[0], 0)
        self.assertTrue(at.dataframe[0].value.spread_pct.is_monotonic_increasing)
