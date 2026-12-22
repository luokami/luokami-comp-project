"""Exercise the normal and retry flows with simulated views, mocked services and isolated SQLite."""
import unittest
from unittest.mock import patch

import tests
from tests import test_listing_pipeline as fixtures
from tests.test_business_check import limited_comparison
from server import config, pipeline, record_retry, store
from server.steps import opencorporates, streetview


class OfficeVisibilityPipelineTests(unittest.TestCase):
    run_listing = fixtures.ListingPipelineTests.run_listing

    def setUp(self):
        fixtures.ListingPipelineTests.setUp(self)
        self.enterContext(patch.object(pipeline.email_enrich, "after_pass"))
        self.enterContext(patch.object(pipeline.recovery, "listing_photos", return_value=["original.jpg"]))
        pipeline.streetview.download_photo_urls.return_value = ["original.jpg"]
        pipeline.deepseek_client.check_office_photos.return_value = {"conclusion": "office"}
        pipeline.streetview.check_street_view.side_effect = streetview.check_street_view
        self.enterContext(patch.object(streetview, "read_with_recovery", return_value=["view.jpg"]))
        self.enterContext(patch.object(streetview, "dedupe_photos", side_effect=lambda paths, **kwargs: paths))
        self.enterContext(patch.object(streetview, "_select_views", return_value=(["view.jpg"], [])))
        self.vision = self.enterContext(patch.object(
            streetview.deepseek_client, "compare_images", side_effect=lambda *a, **kw: limited_comparison()))
        self.enterContext(patch.dict("os.environ", BUSINESS_SERPER_ENABLED="0"))
        self.enterContext(patch.object(config, "OPENCORPORATES_LIMIT", 5))
        self.enterContext(patch.multiple(opencorporates, _cache_get=lambda key: None,
                                         _breaker_check=lambda: None, _throttle=lambda: None,
                                         _breaker_on_success=lambda: None, _cache_put=lambda *a: None))
        self.companies = self.enterContext(patch.object(
            opencorporates.browser, "read_with_recovery", return_value=(5, "", "")))
        pipeline.opencorporates.check_duplicates.side_effect = opencorporates.check_duplicates

    def listing(self, label="Office", **card):
        return self.run_listing("commercialcafe", dict(
            spaces=[fixtures.suite(101, 800, 1250, use_type=label)],
            photo_urls=["https://example.org/office.jpg"]), email="avery@example.org", phone="205-555-0134", **card)

    def test_partial_view_plus_five_companies_passes_with_warning(self):
        row = self.listing()
        self.assertEqual(row["conclusion"], "通过", row["notes"])
        self.assertIn("未完全核实", row["quality"]["business"]["reason"])
        self.assertIn("未完全核实", row["step3"])
        self.assertIn("Found 5", row["step4"])
        self.companies.assert_called_once()
        self.assertEqual(store.count_known(), 1)

    def test_six_companies_still_rejected_after_matched_view(self):
        self.companies.return_value = (6, "", "")
        row = self.listing()
        self.assertEqual(row["quality"]["business"]["status"], "pass")
        self.assertEqual(row["conclusion"], "不通过")
        self.companies.assert_called_once()
        self.assertEqual(store.count_known(), 0)

    def test_partial_view_with_unknown_label_is_not_a_storefront(self):
        row = self.listing("")
        self.assertEqual(row["conclusion"], "通过", row["notes"])
        self.assertEqual(store.count_known(), 1)

    def test_wrong_building_still_rejects_after_smarty_pass(self):
        self.vision.side_effect = None
        self.vision.return_value = dict(limited_comparison(), conclusion="reject",
                                       valid_views=[], best_view=0, reason="目标门牌处建筑结构冲突")
        row = self.listing()
        self.assertEqual(row["conclusion"], "不通过")
        self.assertEqual(store.count_known(), 0)

    def test_retry_limited_view_allows_independent_use_evidence_but_not_conflicts(self):
        with patch.object(pipeline.streetview, "check_street_view", return_value={
                "status": "suspect", "message": "街景连接超时", "screenshot": ""}):
            row = self.listing("", address="123 Example St Suite 101, Birmingham, AL 35203")
        self.assertEqual(row["conclusion"], "待重试")
        row = store.get_record(row["id"])
        conflict = dict(row, quality=dict(row["quality"], conflicts=["同套间冲突"]))
        with self.assertRaises(ValueError):
            record_retry.prepare(conflict)
        ready = record_retry.prepare(row)
        self.assertEqual(ready["plan"]["phase"], "verify34")
        pipeline.TaskRunner("retry-limited-view", ready["params"]).run()
        got = store.get_record(row["id"])
        self.assertEqual(got["conclusion"], "通过", got["notes"])
        self.assertIn("未完全核实", got["step3"])
        self.companies.assert_called_once()
        pipeline.smarty.verify_address.assert_called_once()
