import unittest
from unittest.mock import patch
import tests
from tests import test_listing_pipeline as fixture
from server import pipeline
from server.steps import streetview as sv


class NewPolicyTests(unittest.TestCase):
    setUp = fixture.ListingPipelineTests.setUp
    run_listing = fixture.ListingPipelineTests.run_listing

    def test_company_count_five_can_pass(self):
        pipeline.opencorporates.check_duplicates.return_value = {"status": "pass", "message": "Found 5 companies ≤ 5"}
        row = self.run_listing("crexi", {"spaces": [fixture.suite(101, 800, 1250)]})
        self.assertEqual(row["conclusion"], "通过")
        pipeline.opencorporates.check_duplicates.assert_called_once()

    def test_company_count_six_rejected(self):
        pipeline.opencorporates.check_duplicates.return_value = {"status": "fail", "message": "Found 6 companies > 5"}
        row = self.run_listing("crexi", {"spaces": [fixture.suite(101, 800, 1250)]})
        self.assertEqual(row["conclusion"], "不通过")
        self.assertIn("公司数", row["notes"])

    def test_known_fees_still_obey_budget(self):
        space = fixture.suite(101, 800, 1250, raw_price="$1,250/MO\nCAM $1,000/MO")
        row = self.run_listing("crexi", {"spaces": [space]})
        self.assertEqual(row["conclusion"], "不通过")
        self.assertIn("已披露", row["notes"])
        pipeline.streetview.check_street_view.assert_not_called()

    def test_total_rent_cannot_be_bypassed_and_smaller_affordable_suite_is_used(self):
        large = fixture.suite(101, 1200, 1500, quoted_total_monthly=2500)
        small = fixture.suite(102, 800, 1600, quoted_total_monthly=1800)
        row = self.run_listing("crexi", {"spaces": [large, small]})
        self.assertEqual(row["conclusion"], "通过")
        self.assertIn("102", row["price"])

    def test_manual_review_interrupts_all_automatic_writes_and_archive(self):
        from server import store
        rid = store.insert_record({"address":"55 Main St, Birmingham, AL", "conclusion":"核查中"})
        store.update_record(rid, conclusion="不通过", reviewed=1, notes="人工确认有铺面")
        with store.automatic_record_updates():
            for update in (
                lambda: store.update_record(rid, conclusion="通过"),
                lambda: store.set_record_display_address(rid, "56 Main St"),
                lambda: store.finalize_automatic_pass(rid, "55 Main St"),
            ):
                with self.assertRaises(store.ManualReviewPreserved):
                    update()
        self.assertEqual(store.get_record(rid)["notes"], "人工确认有铺面")
        self.assertEqual(store.list_known(), [])


class AddressViewFallbackTests(unittest.TestCase):
    def test_missing_listing_photo_uses_visible_address_but_never_wrong_number(self):
        for number in ("123", "999", ""):
            def pick(*a, **kw):
                kw["details"].update(visible_number=number, business={})
                return [1]
            with patch.object(sv, "read_with_recovery", return_value=["street.png"]), \
                 patch.object(sv, "dedupe_photos", side_effect=lambda x, **kwargs: x), \
                 patch.object(sv.deepseek_client, "pick_best_streetviews", side_effect=pick), \
                 patch.object(sv, "_select_views", return_value=(["street.png"], [])), \
                 patch.object(sv.business_check, "assess", return_value={"status":"pass","reason":"未见铺面"}):
                result = sv.check_street_view("123 Main St", photos=[], require_original=True,
                                             check_business=True, office_verified=True)
                self.assertEqual(result["status"], "pass" if number == "123" else "suspect")
