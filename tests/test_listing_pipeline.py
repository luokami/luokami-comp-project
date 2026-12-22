"""Offline single-city acceptance tests using the real worker queue and SQLite."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import tests  # Initialize the isolated store also with unittest discover -s tests.
from server import browser as real_browser, config, pipeline, store
from server.shared_pacing import SharedPacing


class _FastSourceQueue(pipeline.SourceQueue):
    def get(self, block=True, timeout=None):
        return super().get(block, 0.05 if timeout == 2 else timeout)


def suite(number, size, monthly, **fields):
    return {"name": f"Suite {number}", "size": str(size), "rate": "",
            "monthly": monthly, **fields}


class ListingPipelineTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(pipeline, "SourceQueue", _FastSourceQueue))
        # 该组仅模拟图像判定。照片数量边界另由 test_pass_photo_gate 验证。
        self.enterContext(patch.object(pipeline, "_approval_photo_count", return_value=3))
        real_reads = pipeline.SourceReads
        self.enterContext(patch.object(pipeline, "SourceReads", side_effect=lambda *a, **kw: real_reads(
            SharedPacing(False), gaps={}, vendor_gaps={}, jitter=0, window_limits={})))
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
        pipeline.browser.stop_requested.return_value = False
        pipeline.browser.DETAIL_READ_SECONDS = real_browser.DETAIL_READ_SECONDS
        pipeline.browser.read_scope.side_effect = real_browser.read_scope
        pipeline.browser.submit.side_effect = lambda fn: Mock(result=Mock(return_value=fn()))
        pipeline.streetview.grab_listing_photos.return_value = []
        pipeline.streetview.download_photo_urls.return_value = []
        passed = {"status": "pass", "message": "offline", "screenshot": ""}
        pipeline.streetview.check_street_view.return_value = dict(
            passed, detail={"conclusion": "pass", "listing_use": "office"})
        pipeline.opencorporates.check_duplicates.return_value = dict(
            passed, message="Found 0 companies ≤ 5，查重通过")
        pipeline.smarty.verify_address.return_value = passed
        self.enterContext(patch.object(pipeline.loopnet, "read_delay", return_value=0))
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
        fetch.assert_called_once_with(url, **({"_scheduled": True} if source == "loopnet" else {}))
        self.assertEqual(store.get_record(old_id), historical)
        rows = [row for row in store.list_records() if row["id"] != old_id]
        self.assertEqual(len(rows), 1, logs)
        self.assertEqual(rows[0]["source"], source)
        self.assertEqual(store.count_known(), runner.approved)
        return rows[0]

    def test_shared_gallery_cannot_reject_before_address_check(self):
        pipeline.streetview.download_photo_urls.return_value = ["gallery.jpg"]
        pipeline.deepseek_client.check_office_photos.return_value = {"conclusion": "not_office"}
        self.run_listing("crexi", dict(shared_gallery=True, spaces=[suite(100, 800, 1250)],
                                      photo_urls=["https://example.org/a.jpg"]))
        pipeline.deepseek_client.check_office_photos.assert_called_once()
        pipeline.smarty.verify_address.assert_called_once()
        self.assertTrue(pipeline.streetview.check_street_view.call_args.kwargs["shared_gallery"])

    def test_collection_saves_phone_before_approval_and_exports_it(self):
        from server import excel_export
        from openpyxl import load_workbook
        agent = "Avery Reed（Example Realty）"
        member = {"status":"hit", "agent":agent, "phone":"", "email":"avery.reed@example.com",
                  "source":"SIOR", "kind":"SIOR 会员名录", "listing_url":"https://example.org/card"}
        result = dict(status="hit", phone="205-555-0189", source="CCIM", agent=agent,
                      kind="CCIM 会员名录", url="https://example.org/contact")
        with patch("server.email_enrich.association_contact", return_value=member), \
                patch("server.phone_lookup.lookup", return_value=result) as lookup:
            row = self.run_listing("crexi", dict(agent=agent, broker_license="01234567"),
                                   agent=agent, spaces=[suite(101, 800, 1250)])
        lookup.assert_called_once()
        self.assertFalse(lookup.call_args.kwargs["allow_paid"])
        self.assertEqual(lookup.call_args.args[0]["quality"]["broker_context"]["broker_license"], "01234567")
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual(row["phone"], result["phone"])
        self.assertNotIn("电话", row["quality"]["missing"])
        self.assertEqual(row["quality"]["contacts"]["phone"]["url"], result["url"])
        with patch.object(excel_export, "_needs_photo", return_value=False):
            output = excel_export.export_records(store.list_records(conclusion="通过"),
                out_path=str(config.DATA_DIR/"normal.xlsx"))
        book = load_workbook(output, read_only=True)
        try:
            self.assertEqual(book.active["G2"].value, result["phone"])
        finally:
            book.close()

    def test_no_phone_does_not_exclude_listing_from_normal_export(self):
        from server import excel_export
        from openpyxl import load_workbook
        with patch("server.phone_lookup.lookup", side_effect=TimeoutError):
            row = self.run_listing("crexi", {}, spaces=[suite(101, 800, 1250)])
        self.assertEqual(row["conclusion"], "通过")
        self.assertFalse(row["phone"])
        with patch.object(excel_export, "_needs_photo", return_value=False):
            output = excel_export.export_records(store.list_records(conclusion="通过"),
                out_path=str(config.DATA_DIR/"missing.xlsx"))
        book = load_workbook(output, read_only=True)
        try:
            self.assertEqual(book.active.max_row, 2)
            self.assertFalse(book.active["G2"].value)
        finally:
            book.close()

    def test_approved_listing_triggers_paid_only_after_free_sources(self):
        agent = "Avery Reed (Example Realty)"
        response = Mock(status_code=200)
        response.json.return_value = {"person": dict(first_name="Avery", last_name="Reed",
            email="avery.reed@example.com", email_status="verified", city="Birmingham", state="Alabama",
            organization={"name":"Example Realty"})}
        with patch.multiple(config, EMAIL_ENRICH_ENABLED=True, APOLLO_API_KEY="offline", HUNTER_API_KEY=""), \
                patch.object(pipeline.email_enrich, "association_contact", return_value={"status":"miss"}), \
                patch.object(pipeline.email_enrich, "_http_post", return_value=response) as post:
            row = self.run_listing("crexi", {"agent":agent}, agent=agent, spaces=[suite(101, 800, 1250)])
        post.assert_called_once()
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual(row["email"], "avery.reed@example.com")
        self.assertEqual(row["quality"]["contacts"]["email"]["source"], "Apollo")
        self.assertEqual(row["quality"]["terms"]["area_sf"], 800)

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
        self.assertEqual(row["conclusion"], "不通过")
        self.assertFalse(row["price"])
        self.assertEqual(store.count_known(), 0)
        self.lookup_suites.assert_not_called()
        pipeline.smarty.verify_address.assert_not_called()

    def test_suspect_unit_rate_is_not_a_confirmed_monthly_rent(self):
        rate = "$2,950/SF/MO"
        row = self.run_listing("crexi", {
            "spaces": [suite(101, 800, None, rate=rate, suspected_total=2950)],
        }, price=rate, area="800")
        self.assertEqual(row["conclusion"], "不通过")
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
        self.assertTrue(row["step2"].startswith("warn"))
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
        self.assertTrue(row["step2"].startswith("warn"))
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
