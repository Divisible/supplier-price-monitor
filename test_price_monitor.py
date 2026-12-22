"""Targeted promotion/history regressions; collection uses recorded page text."""
import csv
import json
import sys
import tempfile
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

# Browser/network are mocked; production parsing and persistence run unchanged.
sys.modules.setdefault("playwright.sync_api", types.SimpleNamespace(sync_playwright=MagicMock()))
import price_monitor as monitor
from openpyxl import load_workbook

NORMAL = "Лимон\n32550\nкг\n79\n90 грн\nВ кошик\nВ наявності"
PROMO = "Банан\n32485\nкг\n76,90 грн\n-10%\n68\n90 грн\nВ кошик\nВ наявності"
BASELINE = "date,checked_at,supplier,sku,product,currency,price,url\r\n2026-11-05,2026-11-05T18:31:20.233073+02:00,Фора,32485,\"Банан, кг\",UAH,74.80,https://fora.ua/product/banan-32485\r\n2026-11-05,2026-11-05T18:31:20.233073+02:00,Фора,32546,\"Апельсин, кг\",UAH,89.90,https://fora.ua/product/apelsyn-32546\r\n2026-11-05,2026-11-05T18:31:20.233073+02:00,Фора,32550,\"Лимон, кг\",UAH,79.90,https://fora.ua/product/lymon-32550\r\n"

class PromotionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.paths = patch.multiple(monitor, ROOT=root, HISTORY=root/"history.csv", OUTPUT=root/"report.xlsx")
        self.paths.start()
        self.addCleanup(self.paths.stop)
        monitor.HISTORY.write_text(BASELINE, encoding="utf-8", newline="")
        self.old = monitor.load_history()
        with (root/"products.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=monitor.LEGACY_FIELDS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(self.old)

    def collect(self, fail=False, day="2026-11-06"):
        page = MagicMock()
        current = {}
        products = {r["url"]: r for r in self.old}
        def navigate(url, **kwargs):
            current.clear()
            current.update(products[url])
            return types.SimpleNamespace(status=200)
        def details(script, sku):
            if sku == "32485":
                return PROMO + ("\n" if not fail else "")
            if fail and sku == "32550":
                return NORMAL.replace("79\n90 грн", "79\n90 грн\n80\n90 грн")
            return current["product"]+"\n"+sku+"\nкг\n"+current["price"].replace(".", "\n")+" грн\nВ кошик"
        page.goto.side_effect = navigate
        page.title.side_effect = lambda: current["product"]
        page.locator.return_value.first.evaluate.side_effect = details
        browser = MagicMock()
        browser.new_page.return_value = page
        playwright = MagicMock()
        playwright.return_value.__enter__.return_value.chromium.launch.return_value = browser
        clock = MagicMock()
        clock.now.return_value = datetime.fromisoformat(day + "T12:00:00+02:00")
        clock.fromisoformat.side_effect = datetime.fromisoformat
        with patch.object(monitor, "sync_playwright", playwright), patch.object(monitor, "datetime", clock):
            monitor.main()

    def test_normal(self):
        self.assertEqual(monitor.parse_product_prices(NORMAL, "32550"),
                         dict(price="79.90", regular_price="", discount_pct="0", is_promo="false"))

    def test_atb_http_diagnostic_persistence(self):
        product = dict(self.old[0], supplier="АТБ")
        with (monitor.ROOT / "products.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=monitor.FIELDS)
            writer.writeheader()
            writer.writerow(product)
        before = monitor.HISTORY.read_bytes()
        error = HTTPError("https://example.com/?token=secret", 403, "secret", {"Retry-After": "120", "Set-Cookie": "secret"}, None)
        with patch.object(monitor, "urlopen", side_effect=error) as request, \
                patch.object(monitor, "parse_atb_prices") as parse:
            with self.assertRaises(SystemExit) as exit_code:
                monitor.main()
        self.assertEqual(exit_code.exception.code, 3)
        request.assert_called_once()
        parse.assert_not_called()
        self.assertEqual(before, monitor.HISTORY.read_bytes())
        with monitor.HISTORY.with_name("collection_status.csv").open(encoding="utf-8") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(rows[0]["status"], "error")
        self.assertEqual(rows[0]["reason"], "HTTP 403; stage=FETCH_HTML; retry_after_seconds=120")

    def test_fora_unavailable_before_sku(self):
        card = "Яблуко Ред Чіф, кг\nнемає в наявності\nАртикул:\n593870\nкг\n29\n90 грн\nХОЧУ ЗАМОВИТИ"
        with self.assertRaises(monitor.OutOfStock):
            monitor.parse_product_prices(card, "593870", "кг")
        with self.assertRaisesRegex(monitor.ForaCardError, "^SKU_NOT_FOUND$"):
            monitor.parse_product_prices(card, "29", "кг")

    def test_fora_wrong_sales_unit(self):
        with self.assertRaisesRegex(monitor.ForaCardError, "^UNIT_MISMATCH$"):
            monitor.parse_product_prices(NORMAL, "32550", "шт")

    def test_promo(self):
        self.assertEqual(monitor.parse_product_prices(PROMO, "32485"),
                         dict(price="68.90", regular_price="76.90", discount_pct="10.40", is_promo="true"))

    def test_ambiguous(self):
        for text in (PROMO.replace("68\n90", "68\n90 грн\n67\n90"),
                     PROMO.replace("76,90", "60,90"),
                     PROMO.replace("-10%\n", ""),
                     NORMAL.replace("В кошик", "Рекомендації\nВ кошик"),
                     NORMAL + "\n32550",
                     NORMAL.replace("79\n90", "0\n00")):
            with self.subTest(text=text), self.assertRaises(ValueError):
                monitor.parse_product_prices(text, "32485" if "32485" in text else "32550")

    def test_legacy_migration(self):
        original = list(csv.DictReader(BASELINE.splitlines()))
        self.collect(day="2026-11-05")
        migrated = monitor.load_history()
        self.assertEqual([{k: r[k] for k in monitor.LEGACY_FIELDS} for r in migrated], original)
        self.assertTrue(all(r["is_promo"] == "" for r in migrated))
        self.assertEqual(len(migrated), 3)

    def test_same_day_retry(self):
        self.collect()
        first = monitor.HISTORY.read_bytes()
        self.collect()
        self.assertEqual(monitor.HISTORY.read_bytes(), first)
        self.assertEqual(len(monitor.load_history()), 6)

    def test_twice_daily_updates_keep_history_and_schema(self):
        self.collect()
        morning = monitor.load_history()
        fields = list(morning[0])
        prices = dict(price="70.00", regular_price="", discount_pct="0", is_promo="false")
        clock = MagicMock()
        clock.fromisoformat.side_effect = datetime.fromisoformat
        with patch.object(monitor, "sync_playwright", MagicMock()), \
                patch.object(monitor, "collect_fora", return_value=prices) as collect, \
                patch.object(monitor, "datetime", clock):
            for hour, update in ((17, {}), (18, {"price": "60.00"}),
                                 (19, {"regular_price": "75.00", "discount_pct": "20.00", "is_promo": "true"})):
                prices.update(update)
                clock.now.return_value = datetime.fromisoformat(f"2026-11-06T{hour}:00:00+02:00")
                monitor.main()
                saved = monitor.load_history()
                self.assertEqual(saved[:3], morning[:3])
                self.assertEqual(len(saved), 6)
                self.assertEqual(list(saved[0]), fields)
                self.assertEqual(len({monitor.history_key(r) for r in saved}), 6)
                self.assertTrue(all(all(r[k] == v for k, v in prices.items()) for r in saved[3:]))
            before = monitor.HISTORY.read_bytes()
            clock.now.return_value = datetime.fromisoformat("2026-11-06T20:00:00+02:00")
            monitor.main()  # An unchanged later success must preserve checked_at too.
            self.assertEqual(monitor.HISTORY.read_bytes(), before)
            collect.side_effect = TimeoutError()
            with self.assertRaises(SystemExit) as error:
                monitor.main()
            self.assertEqual(error.exception.code, 3)
            self.assertEqual(monitor.HISTORY.read_bytes(), before)

    def test_excel(self):
        self.collect()
        wb = load_workbook(monitor.OUTPUT)
        self.addCleanup(wb.close)
        self.assertEqual(wb.sheetnames, ["Current", "Changes", "History", "Errors"])
        row = next(r for r in list(wb["Current"].values)[1:] if r[2] == "32485")
        self.assertEqual(row[4:7], (68.9, 74.8, -7.89))
        self.assertEqual(row[8:], (76.9, 10.4, True))
        history = list(wb["History"].values)[1:]
        self.assertEqual(len(history), 6)
        self.assertEqual(history[0][8:], (None, None, None))
        self.assertEqual(history[3][8:], (76.9, 10.4, True))

    def test_failure_preserves_successful_observations(self):
        self.collect(fail=True)
        rows = monitor.load_history()
        self.assertEqual(rows[:3], self.old)
        self.assertEqual({r["sku"] for r in rows[3:]}, {"32485", "32546"})
        with monitor.HISTORY.with_name("collection_status.csv").open(encoding="utf-8") as f:
            statuses = {r["sku"]: r["status"] for r in csv.DictReader(f)}
        self.assertEqual(statuses, {"32485": "ok", "32546": "ok", "32550": "price_missing"})
        wb = load_workbook(monitor.OUTPUT)
        self.addCleanup(wb.close)
        self.assertEqual(wb["History"].max_row, 6)
        self.assertEqual(wb["Errors"].max_row, 2)

class AtbTests(unittest.TestCase):
    product = {"product": "Банан, кг", "sku": "29"}
    html = """
    <section class="product-page"><h1>Банан</h1>
    <span class="custom-tag__text"><strong data-available="1">29</strong></span>
    <div class="product-about__buy-row">
      <div class="product-price--unit"><data>12.00 грн/шт</data></div>
      <div class="product-price--weight product-price--sale">
        <data class="product-price__top"><span>60.<span>00</span></span>
          <abbr>грн<span>/кг</span></abbr></data>
        <data class="product-price__bottom"><span>75.<span>00</span></span></data>
      </div>
    </div></section>"""

    def test_weight_promo(self):
        self.assertEqual(monitor.parse_atb_prices(self.html, self.product),
                         dict(price="60.00", regular_price="75.00",
                              discount_pct="20.00", is_promo="true"))

    def test_reject_invalid_card(self):
        for before, after in [('>29<', '>129<'), ('/кг', '/шт'),
                              ('data-available="1"', 'data-available="0"'),
                              ('product-price--sale', '')]:
            with self.subTest(before=before), self.assertRaises(ValueError):
                monitor.parse_atb_prices(self.html.replace(before, after), self.product)


class CollectorDiagnosticTests(unittest.TestCase):
    def page(self, title="Лимон, кг", headings=None, sku_count=1, details=NORMAL):
        page = MagicMock()
        page.goto.return_value.status = 200
        page.title.return_value = title
        page.locator.return_value.all_text_contents.return_value = headings or ["Лимон, кг"]
        page.locator.return_value.first.evaluate.return_value = details
        page.get_by_text.return_value.count.return_value = sku_count
        return page

    product = dict(sku="32550", product="Лимон, кг", url="https://fora.ua/product/lymon-32550")

    def test_working_card(self):
        self.assertEqual(monitor.collect_fora(self.page(), self.product)["price"], "79.90")

    def test_fora_discount_equal_to_sku(self):
        details = ("Гранат, кг\nЄ в наявності\nАртикул:\n24\nкг\n169,90 грн\n-24%\n"
                   "129\n90 грн\nВ кошик\nВ наявності 0 кг\nВ обрані")
        product = dict(sku="24", product="Гранат, кг", url="https://fora.ua/product/granat-24")
        page = self.page(title="Гранат, кг", details=details)
        self.assertEqual(monitor.collect_fora(page, product),
                         dict(price="129.90", regular_price="169.90", discount_pct="23.54", is_promo="true"))
        for bad in (details + "\n24", details + "\nАртикул:\n52", details.replace("\n24\n", "\n42\n"),
                    details.replace("-24%", "-24%\n-24%"), details.replace("\nкг\n", "\nшт\n")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                monitor.parse_product_prices(bad, "24", "кг")

    def test_confirmed_soft_404(self):
        for title in ["404 - Сторінку не знайдено - Фора", "404 – інтернет-магазин Фора"]:
            page = self.page(title, ["4", "4"], 0)
            with self.subTest(title=title), self.assertRaisesRegex(monitor.ForaCardError, "^PRODUCT_PAGE_NOT_FOUND$"):
                monitor.collect_fora(page, self.product)
            page.locator.return_value.first.evaluate.assert_not_called()

    def test_incomplete_404_evidence_keeps_title_validation(self):
        for title, headings, count in [("404 – інтернет-магазин Фора", ["Лимон"], 0),
                                       ("404 – інтернет-магазин Фора", ["4", "4"], 1),
                                       ("Інший товар 404", ["4", "4"], 0)]:
            with self.subTest(title=title, headings=headings, count=count):
                with self.assertRaisesRegex(monitor.ForaCardError, "^PRODUCT_TITLE_MISMATCH$"):
                    monitor.collect_fora(self.page(title, headings, count), self.product)

    def test_foreign_sku_and_wrong_unit(self):
        for details, reason in [(NORMAL.replace("32550", "99999"), "SKU_NOT_FOUND"),
                                 (NORMAL.replace("\nкг\n", "\nшт\n"), "UNIT_MISMATCH")]:
            with self.subTest(reason=reason), self.assertRaisesRegex(monitor.ForaCardError, f"^{reason}$"):
                monitor.collect_fora(self.page(details=details), self.product)

    def test_out_of_stock_card(self):
        details = "Лимон, кг\nнемає в наявності\nАртикул:\n32550\nкг"
        with self.assertRaises(monitor.OutOfStock):
            monitor.collect_fora(self.page(details=details), self.product)

    def test_retry_after_allowlist(self):
        for value, suffix in [("120", "; retry_after_seconds=120"),
                              ("Sun, 15 Nov 2026 12:00:00 GMT", "; retry_after_date=Sun, 15 Nov 2026 12:00:00 +0000"),
                              ("secret\r\nAuthorization: token", ""), ("", "")]:
            error = HTTPError("https://example.com/secret", 403, "secret", {"Retry-After": value, "Set-Cookie": "secret"}, None)
            with self.subTest(value=value):
                self.assertEqual(monitor.atb_http_reason(error), "HTTP 403; stage=FETCH_HTML" + suffix)
        error = HTTPError("https://example.com/secret", 403, "secret", None, None)
        self.assertEqual(monitor.atb_http_reason(error), "HTTP 403; stage=FETCH_HTML")


class VarusWhitespaceTests(unittest.TestCase):
    def setUp(self):
        self.product = dict(supplier="Варус", sku="128935", product="Хурма Піраміда вагова, кг",
                            url="https://varus.ua/hurma-vag", currency="UAH")
        self.item = dict(sku="128935", name="Хурма Піраміда вагова ", unit="kg",
                         stock={"is_in_stock": True}, final_price="149.9", regular_price="149.9")
        self.route = "/kyiv/hurma-vag"
        self.offer = dict(price="149.9", priceCurrency="UAH", availability="https://schema.org/InStock")

    def collect(self):
        state = dict(route=dict(path=self.route), product=dict(current=self.item))
        schema = {"@type": "Product", "sku": self.product["sku"], "offers": self.offer}
        html = 'window.__INITIAL_STATE__=' + json.dumps(state) + ';<script type="application/ld+json">' + json.dumps(schema) + '</script>'
        with patch.object(monitor, "fetch_html", return_value=html) as fetch:
            result = monitor.collect_varus(self.product)
        fetch.assert_called_once_with("https://varus.ua/kyiv/hurma-vag")
        return result

    def test_confirmed_trailing_space_and_normal_price(self):
        self.assertEqual(self.collect(), dict(price="149.90", regular_price="", discount_pct="0", is_promo="false"))
        self.item["name"] = self.item["name"].strip()
        self.assertEqual(self.collect()["price"], "149.90")

    def test_promotion(self):
        self.item.update(final_price="100.00", regular_price="125.00")
        self.offer["price"] = "100.00"
        self.assertEqual(self.collect(), dict(price="100.00", regular_price="125.00", discount_pct="20.00", is_promo="true"))

    def test_identity_and_unit_stay_strict(self):
        for key, value in (("name", "Хурма Джиро вагова "), ("name", " Хурма Піраміда вагова"),
                           ("sku", "999"), ("unit", "pc")):
            old = self.item[key]
            with self.subTest(field=key), self.assertRaises(ValueError):
                self.item[key] = value
                self.collect()
            self.item[key] = old
        self.route = "/lviv/hurma-vag"
        with self.assertRaises(ValueError):
            self.collect()

    def test_other_sku_validation_unchanged(self):
        self.product["sku"] = self.item["sku"] = "2573109"
        self.product["product"] = "Лимон Мейер ваговий, кг"
        self.item["name"] = "Лимон Мейер ваговий"
        self.assertEqual(self.collect()["price"], "149.90")
        self.item["name"] += " "
        with self.assertRaises(ValueError):
            self.collect()

    def test_stock_and_unknown_are_distinct(self):
        self.item["stock"]["is_in_stock"] = False
        with self.assertRaises(monitor.OutOfStock):
            self.collect()
        self.item["stock"]["is_in_stock"] = None
        with self.assertRaises(ValueError) as error:
            self.collect()
        self.assertNotIsInstance(error.exception, monitor.OutOfStock)

    def test_missing_zero_inconsistent_price_and_request_failure(self):
        for price in (None, "0", "99.99"):
            self.item["final_price"] = price
            if price == "0":
                self.offer["price"] = "0"
            with self.subTest(price=price), self.assertRaises(monitor.PriceMissing):
                self.collect()
        with patch.object(monitor, "fetch_html", side_effect=TimeoutError()):
            with self.assertRaises(TimeoutError):
                monitor.collect_varus(self.product)
        with patch.object(monitor, "fetch_html", return_value="<html>No product state</html>"):
            with self.assertRaisesRegex(ValueError, "Missing VARUS product state"):
                monitor.collect_varus(self.product)


if __name__ == "__main__":
    unittest.main()
