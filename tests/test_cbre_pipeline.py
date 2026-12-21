"""CBRE offline acceptance: real source parsing, city queue, and temporary SQLite."""
import queue
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import tests
from tests import test_backup_pipeline as backup
from tests import test_listing_pipeline as fixtures
from server import pipeline, store
from server.steps import cbre


_BASE = "https://www.cbre.com/properties/properties-for-lease/commercial-space/details"
_CITY = "Birmingham, AL 35203"
_OTHER_CITY = "Hoover, AL 35244"
_LOCAL = f"{_BASE}/US-SMPL-12345/123-example-st-birmingham-al"
_OTHER = f"{_BASE}/US-SMPL-56789/456-sample-st-hoover-al"
_RENT = "Suite 101\n800 sqft\nLease Rate\n$1,250/MO"


def card(url=_LOCAL, street="123 Example St", city=_CITY):
    return {"url": url, "text": f"Office For Lease\n{street}\n{city}\n800 sqft\nContact For Details"}


def detail(terms=_RENT, street="123 Example St", city=_CITY):
    return f"{street}\n{city}\nFor Lease\nSpaces Available\n{terms}\nGet in touch\nAvery Reed"


class CbrePipelineTests(unittest.TestCase):
    def setUp(self):
        fixtures.ListingPipelineTests.setUp(self)
        self.enterContext(patch.object(pipeline, "queue", SimpleNamespace(
            Queue=backup._OfflineQueue, Empty=queue.Empty, Full=queue.Full,
        )))
        self.enterContext(patch.object(cbre, "browser", pipeline.browser))
        self.enterContext(patch.object(cbre, "_apply_office_filter"))  # 筛选交互由专项测试覆盖。
        self.enterContext(patch.object(cbre, "_reveal_contacts", return_value=[
            {"name": "Avery Reed", "phone": "205-555-0189", "email": "avery@example.org"},
        ]))
        pipeline.browser.new_page_in.side_effect = self.new_page
        pipeline.browser.stop_requested.return_value = False
        pipeline.browser.shot.return_value = ""
        self.cards = {1: [card()]}
        self.bodies = {_LOCAL: detail(), _OTHER: detail(street="456 Sample St", city=_OTHER_CITY)}
        self.pages = []
        self.details = []
        self.reloads = []

    def new_page(self, *args, **kwargs):
        page = Mock()

        def goto(url, **kwargs):
            page.url = url
            is_detail = "/details/" in url
            if is_detail:
                self.details.append(url)
                cards, body = [], self.bodies[url]
            else:
                number = int(parse_qs(urlsplit(url).query).get("page", ["1"])[0])
                self.pages.append(number)
                cards = self.cards.get(number, [])
                body = "\n".join(c["text"] for c in cards) or "No results found"

            def evaluate(script):
                if script == cbre._CARDS_JS:
                    return cards
                if script == cbre._DETAIL_JS:
                    return {"text": body, "imgs": []}
                if script == "() => document.body.innerText":
                    return body
                if script == cbre._DETAIL_READY:
                    return is_detail
                if "transactiontype" in script or "property-card-link" in script:
                    return bool(cards)
                return None

            page.evaluate.side_effect = evaluate

        page.goto.side_effect = goto
        page.reload.side_effect = lambda **kwargs: self.reloads.append(page.url)
        return page

    def run_city(self, listing_urls=""):
        runner = pipeline.TaskRunner("offline-cbre", {
            "city": "Birmingham", "state": "AL", "source": "cbre", "listing_urls": listing_urls,
            "price_min": 500, "price_max": 2000, "workers": 1, "target": 2,
        })
        runner.run()
        logs = "\n".join(event.get("message", "") for event in runner.history)
        self.assertNotIn("Traceback", logs)
        self.assertEqual(bool(self.pages), not listing_urls, logs)
        rows = store.list_records()
        self.assertTrue(all(row["source"] == "cbre" for row in rows))
        self.assertEqual(store.count_known(), runner.approved)
        return rows

    def run_local(self, body):
        self.bodies[_LOCAL] = body
        rows = self.run_city()
        self.assertEqual(self.details, [_LOCAL])
        self.assertEqual(len(rows), 1)
        return rows[0]

    def assert_rejected(self, row, expected="不通过"):
        self.assertEqual(row["conclusion"], expected)
        self.assertEqual(store.count_known(), 0)
        pipeline.smarty.verify_address.assert_not_called()

    def test_same_state_other_city_card_is_not_stored(self):
        self.cards[1].append(card(_OTHER, "456 Sample St", _OTHER_CITY))
        rows = self.run_city()
        self.assertEqual([row["listing_url"] for row in rows], [_LOCAL])
        self.assertEqual(self.details, [_LOCAL])
        self.assertEqual(rows[0]["conclusion"], "通过")

    def test_manual_urls_are_filtered_by_city_too(self):
        rows = self.run_city(f"{_OTHER}\n{_LOCAL}")
        self.assertEqual([row["listing_url"] for row in rows], [_LOCAL])
        self.assertEqual(rows[0]["conclusion"], "通过")
        pipeline.smarty.verify_address.assert_called_once()
        self.assertIn("Birmingham, AL", pipeline.smarty.verify_address.call_args.args[0])

    def test_out_of_city_only_first_page_does_not_hide_local_second_page(self):
        self.cards = {1: [card(_OTHER, "456 Sample St", _OTHER_CITY)], 2: [card()]}
        rows = self.run_city()
        self.assertEqual(self.pages[:2], [1, 2])
        self.assertEqual(self.details, [_LOCAL])
        self.assertEqual([row["listing_url"] for row in rows], [_LOCAL])
        self.assertEqual(rows[0]["conclusion"], "通过")

    def test_detail_in_different_city_cannot_supply_rent_or_contact(self):
        row = self.run_local(detail(city=_OTHER_CITY))
        self.assert_rejected(row)
        self.assertEqual((row["address"], row["phone"], row["email"]), (f"123 Example St, {_CITY}", "", ""))

    def test_detail_on_different_street_cannot_supply_rent_or_contact(self):
        row = self.run_local(detail(street="123 Other St"))
        self.assert_rejected(row)
        self.assertEqual((row["address"], row["phone"], row["email"]), (f"123 Example St, {_CITY}", "", ""))

    def test_suites_use_their_own_monthly_rents_and_areas(self):
        row = self.run_local(detail(_RENT + "\nSuite 202\n1,500 sqft\nLease Rate\n$2,500/MO"))
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual(row["area"], "800")
        self.assertIn("1250", row["price"].replace(",", ""))
        self.assertIn("101", row["price"])

    def test_grouped_suite_area_is_stored_in_full(self):
        row = self.run_local(detail("Suite 101\n1，232 sqft\nLease Rate\n$1.15/sqft/mo"))
        self.assertEqual((row["conclusion"], row["area"]), ("通过", "1232"))
        from server.excel_export import _price_display
        self.assertEqual(_price_display(row["price"], row["area"]), "$1,417/月")

    def test_over_budget_suite_cannot_pass_on_last_three_digits(self):
        # 800 SF would be within the test budget. 12,800 SF is above it.
        row = self.run_local(detail("Suite 101\n12\u202f800 sqft\nLease Rate\n$1.15/sqft/mo"))
        self.assert_rejected(row)

    def test_unitless_rate_is_not_assumed_to_be_annual_per_square_foot(self):
        row = self.run_local(detail("Suite 101\n800 sqft\nLease Rate\n$24.50"))
        self.assert_rejected(row)
        self.assertNotIn("/SF/YR", row["price"].upper())

    def test_annual_rate_cannot_be_applied_to_unpriced_smaller_suite(self):
        row = self.run_local(detail("Suite 101\n500 sqft\nSuite 202\n2,000 sqft\nLease Rate\n$24/SF/YR"))
        self.assert_rejected(row)
        self.assertNotIn("$1,000/月", row["price"])

    def test_building_rate_neither_prices_inquiry_suite_nor_overrides_explicit_rent(self):
        body = detail("Suite 101\n1,200 sqft\nLease Rate\nContact Broker for Pricing\n"
                      "Suite 202\n800 sqft\nLease Rate\n$1,350/MO")
        row = self.run_local(body.replace("For Lease\n", "For Lease\nLease Price\n$18/SF/YR\n"))
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual(row["area"], "800")
        self.assertIn("202", row["price"])
        self.assertIn("1350", row["price"].replace(",", ""))

    def test_explicit_no_results_does_not_trigger_reload(self):
        self.cards = {}
        self.assertEqual(self.run_city(), [])
        self.assertEqual(self.reloads, [])
        self.assertEqual(self.pages, [1])
