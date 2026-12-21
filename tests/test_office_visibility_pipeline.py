"""Exercise the normal and manual flows with simulated views, mocked services and isolated SQLite."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import tests
from tests import test_listing_pipeline as fixtures
from tests.test_business_check import limited_comparison
from server import config, pipeline, store
from server.steps import opencorporates, streetview


class OfficeVisibilityPipelineTests(unittest.TestCase):
    run_listing = fixtures.ListingPipelineTests.run_listing

    def setUp(self):
        fixtures.ListingPipelineTests.setUp(self)
        self.enterContext(patch.object(pipeline.email_enrich, "after_pass"))
        self.enterContext(patch.object(pipeline, "listing_photos", return_value=["original.jpg"]))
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

    def listing(self, label="Office"):
        return self.run_listing("commercialcafe", dict(
            spaces=[fixtures.suite(101, 800, 1250, use_type=label)],
            photo_urls=["https://example.org/office.jpg"]), email="avery@example.org", phone="205-555-0134")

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

    def test_manual_recheck_does_not_require_an_office_label(self):
        terms = dict(use_type="Office", office_status="office", conflicts=[])
        self.enterContext(patch.object(pipeline.threading, "Thread",
                                       side_effect=lambda **kw: SimpleNamespace(start=kw["target"])))
        for num, (quality, expected) in enumerate([
                (dict(terms=terms, conflicts=[]), "通过"),
                ({}, "通过"),
                (dict(use_type="Office", office_status="office"), "通过"),
                (dict(terms=terms, conflicts=["同套间冲突"]), "通过")], 1):
            with self.subTest(quality=quality):
                rid = store.insert_record(dict(address=f"{num} Example St, Birmingham, AL 35203",
                    source="crexi", conclusion="通过", step1="pass", step2="pass：双绿", quality=quality))
                self.assertTrue(pipeline.recheck_steps_34(rid)["started"])
                got = store.get_record(rid)
                self.assertEqual(got["conclusion"], expected, got["notes"])
                if expected == "通过":
                    self.assertIn("未完全核实", got["step3"])
