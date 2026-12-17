"""Offline single-city acceptance tests using the real worker queue and SQLite."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import tests  # Initialize the isolated store also with unittest discover -s tests.
from server import config, pipeline, store


def suite(number, size, monthly, **fields):
    return {"name": f"Suite {number}", "size": str(size), "rate": "",
            "monthly": monthly, **fields}


class ListingPipelineTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            config, DATA_DIR=root, DB_PATH=root / "app.db",
            SHOTS_DIR=root / "shots", CHROME_PROFILE_DIR=root / "chrome",
        ))
        store.init_db()
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network")))
        self.enterContext(patch("server.browser.sync_playwright", side_effect=AssertionError("browser")))
        for name in ("browser", "deepseek_client", "smarty", "streetview", "opencorporates"):
            self.enterContext(patch.object(pipeline, name))
        pipeline.browser.submit.side_effect = lambda fn: Mock(result=Mock(return_value=fn()))
        pipeline.streetview.grab_listing_photos.return_value = []
        pipeline.streetview.download_photo_urls.return_value = []
        passed = {"status": "pass", "message": "offline", "screenshot": ""}
        pipeline.streetview.check_street_view.return_value = passed
        pipeline.opencorporates.check_duplicates.return_value = passed
        pipeline.smarty.verify_address.return_value = passed
        self.lookup = self.enterContext(patch.object(pipeline.cross_lookup, "lookup_contact", return_value={}))
        self.lookup_suites = self.enterContext(patch.object(
            pipeline.crexi, "lookup_suites_by_address", return_value={},
        ))

    def run_listing(self, source, detail, **card):
        feed, _, domain = pipeline.feed_of(source)
        url = f"https://www.{domain}/listing/offline"
        old_id = store.insert_record({
            "source": source, "address": "456 Archive St, Birmingham, AL 35203",
            "price": "$2,950/SF/MO", "agent": "Prior Broker", "conclusion": "不通过",
        })
        historical = store.get_record(old_id)
        candidate = {"source": source, "listing_url": url,
                     "address": "123 Example St, Birmingham, AL 35203",
                     "agent": "Avery Reed", "phone": "", "email": "",
                     "area": "", "price": "", **card}
        runner = pipeline.TaskRunner("offline", {
            "city": "Birmingham", "state": "AL", "source": source, "listing_urls": url,
            "price_min": 500, "price_max": 2000, "workers": 1, "target": 1,
        })
        with patch.object(feed, "candidates_from_urls", return_value={"candidates": [candidate]}), \
                patch.object(feed, "fetch_broker_info", return_value=detail) as fetch:
            runner.run()
        logs = "\n".join(event.get("message", "") for event in runner.history)
        self.assertNotIn("Traceback", logs)
        fetch.assert_called_once_with(url)
        self.assertEqual(store.get_record(old_id), historical)
        rows = [row for row in store.list_records() if row["id"] != old_id]
        self.assertEqual(len(rows), 1, logs)
        self.assertEqual(rows[0]["source"], source)
        self.assertEqual(store.count_known(), runner.approved)
        return rows[0]

    def test_crexi_empty_detail_preserves_api_suite(self):
        row = self.run_listing("crexi", {}, spaces=[suite(101, 800, 1250)])
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual(row["area"], "800")
        self.assertIn("1250", row["price"].replace(",", ""))

    def test_crexi_different_broker_does_not_supply_contacts(self):
        row = self.run_listing("crexi", {
            "agent": "Sam Greene", "phone": "205-555-0189", "email": "sam@example.org",
            "spaces": [suite(101, 800, 1250)],
        })
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual((row["agent"], row["phone"], row["email"]), ("Avery Reed", "", ""))

    def test_crexi_fills_missing_email_without_replacing_api_quote_or_phone(self):
        row = self.run_listing("crexi", {
            "agent": "Avery Reed", "phone": "205-555-0100", "email": "avery@example.org",
            "spaces": [suite(101, 950, None)],
        }, phone="205-555-0189", spaces=[suite(101, 800, 1250)])
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual((row["phone"], row["email"]), ("205-555-0189", "avery@example.org"))
        self.assertEqual(row["area"], "800")
        self.assertIn("1250", row["price"].replace(",", ""))

    def test_crexi_same_number_different_street_discards_detail_including_photos(self):
        row = self.run_listing("crexi", {
            "address": "123 Other St, Birmingham, AL 35203",
            "agent": "Avery Reed", "phone": "205-555-0189", "email": "avery@example.org",
            "spaces": [suite(202, 1500, 1800)], "photo_urls": ["https://example.org/other.jpg"],
        }, spaces=[suite(101, 800, 1250)])
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual(row["address"], "123 Example St, Birmingham, AL 35203")
        self.assertEqual(row["area"], "800")
        self.assertIn("1250", row["price"].replace(",", ""))
        self.assertEqual((row["phone"], row["email"]), ("", ""))
        pipeline.streetview.download_photo_urls.assert_not_called()
        pipeline.streetview.grab_listing_photos.assert_not_called()
        self.assertFalse(pipeline.streetview.check_street_view.call_args.args[1])

    def test_commercialcafe_same_broker_and_largest_affordable_suite(self):
        row = self.run_listing("commercialcafe", {
            "agent": "Avery Reed", "phone": "205-555-0189", "email": "avery@example.org",
            "spaces": [suite(101, 800, 1250), suite(203, 1200, 1850), suite(302, 1800, 2500)],
        })
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual((row["phone"], row["email"]), ("205-555-0189", "avery@example.org"))
        self.assertEqual(row["area"], "1200")
        self.assertIn("203", row["price"])
        self.assertIn("1850", row["price"].replace(",", ""))
        self.lookup.assert_not_called()

    def test_commercialcafe_rejects_different_broker_at_same_address(self):
        self.lookup.return_value = {
            "agent": "Sam Greene", "phone": "205-555-0189", "email": "sam@example.org",
        }
        row = self.run_listing("commercialcafe", {"spaces": [suite(101, 800, 1250)]})
        self.lookup.assert_called_once()
        self.assertEqual((row["agent"], row["phone"], row["email"]), ("Avery Reed", "", ""))

    def test_commercialcafe_undisclosed_rent_cannot_borrow_crexi_quote(self):
        self.lookup_suites.return_value = {
            "address": "123 Example St, Birmingham, AL 35203",
            "spaces": [suite(202, 1500, 1800)],
        }
        row = self.run_listing("commercialcafe", {}, undisclosed=True)
        self.assertEqual(row["conclusion"], "待核查")
        self.assertFalse(row["price"])
        self.assertEqual(store.count_known(), 0)
        self.lookup_suites.assert_not_called()
        pipeline.smarty.verify_address.assert_not_called()

    def test_suspect_unit_rate_is_not_a_confirmed_monthly_rent(self):
        rate = "$2,950/SF/MO"
        row = self.run_listing("crexi", {
            "spaces": [suite(101, 800, None, rate=rate, suspected_total=2950)],
        }, price=rate, area="800")
        self.assertEqual(row["conclusion"], "待核查")
        self.assertFalse(row["price"])
        self.assertFalse(row["step2"])
        self.assertEqual(store.count_known(), 0)
        pipeline.smarty.verify_address.assert_not_called()

    def test_listed_unit_takes_priority_over_larger_affordable_unit(self):
        listed = "123 Example St Ste 101, Birmingham, AL 35203"
        row = self.run_listing("commercialcafe", {
            "spaces": [suite(202, 1500, 1800), suite(101, 800, 1250)],
        }, address=listed)
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual((row["address"], row["area"]), (listed, "800"))
        self.assertIn("1250", row["price"].replace(",", ""))
        self.assertEqual([entry["raw"] for entry in store.list_known()], [listed])

    def test_unverified_unit_cannot_be_replaced_by_mined_unit(self):
        building = "123 Example St, Birmingham, AL 35203"
        listed = "123 Example St Ste 101, Birmingham, AL 35203"
        other = "123 Example St Ste 202, Birmingham, AL 35203"
        pipeline.smarty.api_mine_suites.return_value = [other]
        pipeline.smarty.web_mine_suites.return_value = [other]
        pipeline.smarty.verify_address.side_effect = [
            {"status": "fail", "message": "Missing suite"},
            {"status": "fail", "message": "Invalid suite"},
            {"status": "pass", "message": "Verified", "standard_address": other},
        ]
        row = self.run_listing("crexi", {}, spaces=[suite(101, 800, 1250)])
        self.assertEqual(row["conclusion"], "不通过")
        self.assertNotIn("202", row["address"])
        self.assertEqual(store.list_known(), [])
        self.assertEqual([call.args[0] for call in pipeline.smarty.verify_address.call_args_list],
                         [building, listed])
        pipeline.smarty.api_mine_suites.assert_not_called()
        pipeline.smarty.web_mine_suites.assert_not_called()
        pipeline.streetview.check_street_view.assert_not_called()
        pipeline.opencorporates.check_duplicates.assert_not_called()

    def test_different_standard_unit_cannot_validate_the_requested_unit(self):
        pipeline.smarty.verify_address.side_effect = [
            {"status": "fail", "message": "Missing suite"},
            {"status": "pass", "message": "Verified",
             "standard_address": "123 Example St STE 202, Birmingham, AL 35203"},
        ]
        row = self.run_listing("crexi", {}, spaces=[suite(101, 800, 1250)])
        self.assertEqual(row["conclusion"], "不通过")
        self.assertNotIn("202", row["address"])
        self.assertEqual(store.list_known(), [])
        pipeline.smarty.api_mine_suites.assert_not_called()
        pipeline.streetview.check_street_view.assert_not_called()

    def test_verified_unit_is_used_for_remaining_checks_and_archive(self):
        building = "123 Example St, Birmingham, AL 35203"
        listed = "123 Example St Ste 101, Birmingham, AL 35203"
        pipeline.smarty.verify_address.side_effect = [
            {"status": "fail", "message": "Missing suite"},
            {"status": "pass", "message": "Verified", "standard_address": listed},
        ]
        row = self.run_listing("commercialcafe", {"spaces": [suite(101, 800, 1250)]})
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual([call.args[0] for call in pipeline.smarty.verify_address.call_args_list],
                         [building, listed])
        self.assertEqual(row["address"], listed)
        self.assertEqual([entry["raw"] for entry in store.list_known()], [listed])
        self.assertEqual(pipeline.streetview.check_street_view.call_args.args[0], listed)
        self.assertEqual(pipeline.opencorporates.check_duplicates.call_args.args[0], listed)

    def test_same_building_different_unit_cannot_supply_price_or_phone(self):
        listed = "123 Example St Ste 101, Birmingham, AL 35203"
        row = self.run_listing("crexi", {
            "address": "123 Example St Ste 202, Birmingham, AL 35203",
            "agent": "Avery Reed", "phone": "205-555-0189",
            "price": "$1,800/MO", "area": "1500", "spaces": [suite(202, 1500, 1800)],
        }, address=listed, spaces=[suite(101, 800, 1250)])
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual((row["address"], row["area"], row["phone"]), (listed, "800", ""))
        self.assertIn("1250", row["price"].replace(",", ""))
        self.assertNotIn("1800", row["price"].replace(",", ""))
