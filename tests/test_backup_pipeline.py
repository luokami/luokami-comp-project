"""Exercise OfficeSpace list/detail parsing through the single-city queue and SQLite."""
import queue
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import tests
from tests import test_listing_pipeline as fixtures
from server import pipeline, store
from server.steps import officespace, paginate


class _OfflineQueue(queue.Queue):
    """Reduce worker idle polling without changing producer or consumer behavior."""
    def get(self, block=True, timeout=None):
        return super().get(block, 0.05 if timeout == 2 else timeout)


class OfficeSpacePipelineTests(unittest.TestCase):
    def setUp(self):
        # Reuse just the isolated service mocks and temporary DB, not inherited tests.
        fixtures.ListingPipelineTests.setUp(self)
        self.enterContext(patch.object(pipeline, "queue", SimpleNamespace(
            Queue=_OfflineQueue, Empty=queue.Empty, Full=queue.Full,
        )))
        self.enterContext(patch.object(officespace, "browser", pipeline.browser))
        pipeline.browser.new_page_in.side_effect = lambda *args, **kwargs: Mock()
        pipeline.browser.shot.return_value = ""
        self.pages = []
        self.details = []

    def run_office(self, terms, *, card="1 Space", unit="", detail_unit="", repeat=False,
                   street="123 Example St", budget=2000, overlap=False):
        url = "https://www.officespace.com/al/birmingham/1234567-" + street.lower().replace(" ", "-")
        if unit:
            url += f"-suite-{unit}"
        address = street + (f" Suite {detail_unit}" if detail_unit else "") + ", Birmingham, AL 35203"
        listings = {url: (street, address)}
        last_url = "https://www.officespace.com/al/birmingham/7654321-789-third-st"
        if overlap:
            listings[last_url] = ("789 Third St", "789 Third St, Birmingham, AL 35203")

        def goto(page, destination, **kwargs):
            page.url = destination
            if destination in listings:
                self.details.append(destination)
            else:
                self.pages.append(destination)
            page_no = int(destination.partition("?page=")[2] or 1)
            visible_page = page_no if overlap and page_no <= 3 else 1
            card_url = last_url if visible_page == 3 else url

            def evaluate(script):
                if script == officespace._CARDS_JS:
                    return [{"url": card_url, "text": f"{listings[card_url][0]}\n{card}"}]
                if script == getattr(officespace, "_SCROLL_JS", None):
                    return False
                if script == officespace._PAGES_JS:
                    if overlap:
                        return {"total": 3, "maxPage": 3}
                    return {"total": 0 if repeat else 1, "maxPage": 0}
                if script == paginate._MARKER_JS:
                    return 0 if repeat else visible_page
                if script == officespace._DETAIL_JS:
                    return {"text": f"{listings[destination][1]}\n{terms}", "imgs": [], "contacts": []}
                return ""

            page.evaluate.side_effect = evaluate

        pipeline.browser.goto_retry.side_effect = goto
        runner = pipeline.TaskRunner("offline-office", {
            "city": "Birmingham", "state": "AL", "source": "officespace",
            "price_min": 500, "price_max": budget, "workers": 1, "target": 2 if repeat or overlap else 1,
        })
        runner.run()
        logs = "\n".join(event.get("message", "") for event in runner.history)
        self.assertNotIn("Traceback", logs)
        self.assertEqual(self.details, list(listings), logs)
        rows = store.list_records()
        self.assertEqual(len(rows), len(listings), logs)
        self.assertEqual(rows[0]["source"], "officespace")
        self.assertEqual(store.count_known(), runner.approved)
        return rows[0]

    def assert_rejected(self, row, expected="不通过"):
        self.assertEqual(row["conclusion"], expected)
        self.assertEqual(store.count_known(), 0)
        pipeline.smarty.verify_address.assert_not_called()

    def test_comma_in_square_feet_is_preserved_for_annual_rate(self):
        row = self.run_office("Price\n$9/SF/YR\nSize\n2,250 SF")
        self.assertEqual(row["area"], "2250")
        self.assertEqual(row["conclusion"], "通过")

    def test_only_selected_suite_capacity_reaches_excel(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from openpyxl import load_workbook
        from server import excel_export
        row = self.run_office("2 Spaces Available\nProperty Details\nProperty Size\n82,729 sqft\nSort by:\n"
                              "Private Office\n302\nSize\n485 SF\nCan fit*\n1 - 3 PPL\nPrice\n$1,500 /MO\n"
                              "Description\nSuite 999\nSize\n125 SF\nPrice\n$600 /MO\nShow more\n"
                              "Private Office\nSuite 102\nSize\n215 SF\nCan fit*\n3 PPL\nPrice\n$1,200 /MO\n"
                              "*OfficeSpace.com is suggesting 1 person = 125 SF.", budget=1300)
        self.assertEqual((row["conclusion"], row["area"]), ("通过", "215"))
        self.assertEqual(row["quality"]["terms"]["capacity"], "3")
        with TemporaryDirectory() as folder, patch.object(excel_export, "start_photo_backfill_async"):
            path = excel_export.export_records([row], out_path=str(Path(folder) / "check.xlsx"))
            wb = load_workbook(path)
            try:
                self.assertEqual(wb.active["E2"].value, 215)
                self.assertEqual(wb.active["E2"].number_format, '#,##0" SF · 约 3 人"')
            finally:
                wb.close()

    def test_john_hawkins_detail_confirms_starting_price_and_comma_area(self):
        row = self.run_office("Size\n2,250 SF\nPrice\n$3,375/MO",
                              street="3075 John Hawkins Pkwy", budget=3500,
                              card="1 Space, 1 - 18 ppl | (2,250 SF) From $3,375/MO")
        self.assertEqual(row["area"], "2250")
        self.assertEqual(row["conclusion"], "通过")
        self.assertIn("3375", row["price"].replace(",", ""))
        self.assertNotIn("from", row["price"].lower())

    def test_monthly_rent_above_budget_is_not_truncated(self):
        row = self.run_office("Price\n$2,250/MO\nSize\n800 SF")
        self.assert_rejected(row)

    def test_explicit_monthly_rent_with_capacity_is_not_square_footage(self):
        row = self.run_office("Price\n$1,200/MO\n1 Space, 6 PPL", card="1 Space, 6 PPL")
        self.assert_rejected(row, expected="待核查")
        self.assertEqual(row["area"], "6 PPL")

    def test_explicit_monthly_rent_without_contact_stores_empty_fields(self):
        row = self.run_office("Price\n$1,200/MO\nSize\n800 SF")
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual(row["area"], "800")
        self.assertEqual((row["phone"], row["email"]), ("", ""))

    def test_starting_price_is_not_fixed_rent(self):
        self.assert_rejected(self.run_office("Price\nFrom $1,200/MO\nSize\n800 SF"), expected="待核查")

    def test_price_range_is_not_fixed_rent(self):
        self.assert_rejected(self.run_office("Price\n$1,200 - $3,100/MO\nSize\n800 SF"), expected="待核查")

    def test_per_desk_price_is_not_total_rent(self):
        self.assert_rejected(self.run_office("Price\n$650/MO per desk\nSize\n800 SF"), expected="待核查")

    def test_another_unit_cannot_supply_quote(self):
        row = self.run_office("Price\n$1,200/MO\nSize\n800 SF", unit="101", detail_unit="202")
        self.assert_rejected(row)

    def test_no_quote_cannot_borrow_crexi_suite(self):
        self.lookup_suites.return_value = {
            "address": "123 Example St, Birmingham, AL 35203",
            "spaces": [fixtures.suite(202, 800, 1200)],
        }
        self.assert_rejected(self.run_office("Price\nContact for pricing\nSize\n800 SF"), expected="待核查")
        self.lookup_suites.assert_not_called()

    def test_unconfirmed_card_rent_cannot_hide_correct_detail_area(self):
        row = self.run_office("Price\nContact for pricing\nSize\n2,250 SF",
                              card="1 Space, 1 - 18 ppl | $1,200/MO")
        self.assert_rejected(row, expected="待核查")
        self.assertEqual(row["area"], "2250")
        self.assertFalse(row["price"])
        self.assertNotIn("1,200", row["step1"])

    def test_repeated_page_without_page_marker_stops_after_first_repeat(self):
        row = self.run_office("Price\n$1,200/MO\nSize\n800 SF", repeat=True)
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual(len(self.pages), 2, self.pages)

    def test_confirmed_overlapping_second_page_does_not_hide_third_page(self):
        self.run_office("Price\n$1,200/MO\nSize\n800 SF", overlap=True)
        self.assertEqual([url.partition("?page=")[2] or "1" for url in self.pages[:3]],
                         ["1", "2", "3"])
        self.assertEqual({row["raw"] for row in store.list_known()},
                         {"123 Example St, Birmingham, AL 35203", "789 Third St, Birmingham, AL 35203"})

    def test_annual_rate_must_not_be_applied_to_another_suites_smaller_area(self):
        row = self.run_office("Suite A\nSize\n500 SF\nSuite East\nPrice\n$24/SF/YR\nSize\n2,000 SF")
        self.assert_rejected(row, expected="待核查")
