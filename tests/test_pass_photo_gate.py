"""图片准入边界及断点续查，禁止联网，仅使用临时 SQLite。"""
import unittest
from unittest.mock import patch

import tests
from tests import test_listing_pipeline as fixtures
from server import config, excel_export, pipeline, record_retry, store


class PassPhotoGateTests(unittest.TestCase):
    def setUp(self):
        count = pipeline._display_photo_count
        fixtures.ListingPipelineTests.setUp(self)
        self.enterContext(patch.object(pipeline, "_display_photo_count", count))
        self.enrich = self.enterContext(patch.object(pipeline.email_enrich, "after_pass"))
        self.enterContext(patch.object(pipeline.Evidence, "supplement"))
        self.phone = self.enterContext(patch.object(pipeline.Evidence, "collect_phone"))
        self.enterContext(patch.multiple(config, PHONE_ENRICH_PAID=True, APOLLO_API_KEY="offline"))

    def run_photos(self, count):
        with patch.object(excel_export, "display_photos", return_value=list(range(count))) as display:
            row = fixtures.ListingPipelineTests.run_listing(
                self, "crexi", {}, address="123 Example St Ste 101, Birmingham, AL 35203",
                spaces=[fixtures.suite(101, 800, 1250)])
        display.assert_called_once()
        self.assertEqual(display.call_args.args[0]["id"], row["id"])
        return row

    def test_zero_images_hold_without_paid_lookup_or_archiving(self):
        row = self.run_photos(0)
        self.assertEqual(row["conclusion"], "待重试")
        self.assertEqual(row["notes"], "没有可导出的有效图片，待补图后再通过")
        self.assertTrue(row["quality"]["photo_incomplete"])
        self.assertTrue(row["step2"].startswith("pass"))
        self.assertTrue(row["quality"]["verification"]["duplicates"])
        self.assertFalse(store.is_failed_address(row["address"])[0])
        self.assertEqual(store.count_known(), 0)
        self.assertFalse(any(call.kwargs.get("allow_paid") for call in self.phone.call_args_list))
        self.enrich.assert_not_called()

    def test_one_image_after_confirmed_matching_admits_and_allows_last_payment_step(self):
        row = self.run_photos(1)
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual(store.count_known(), 1)
        self.assertTrue(any(call.kwargs.get("allow_paid") for call in self.phone.call_args_list))

    def test_retry_rechecks_street_and_keeps_duplicate_check_and_smarty(self):
        row = self.run_photos(0)
        resume = record_retry.prepare(row)["ticket"].resume
        self.assertTrue(resume["skip_smarty"])
        self.assertIsNone(resume["reuse_r3"])
        self.assertEqual(resume["reuse_r4"]["status"], "pass")
