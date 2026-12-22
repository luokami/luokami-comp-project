"""图片准入边界及断点续查，禁止联网，仅使用临时 SQLite。"""
import unittest
from unittest.mock import patch

import tests
from tests import test_listing_pipeline as fixtures
from server import config, excel_export, pipeline, record_retry, store


class PassPhotoGateTests(unittest.TestCase):
    def setUp(self):
        count = pipeline._approval_photo_count
        fixtures.ListingPipelineTests.setUp(self)
        self.enterContext(patch.object(pipeline, "_approval_photo_count", count))
        self.enrich = self.enterContext(patch.object(pipeline.email_enrich, "after_pass"))
        self.enterContext(patch.object(pipeline.Evidence, "supplement"))
        self.phone = self.enterContext(patch.object(pipeline.Evidence, "collect_phone"))
        self.enterContext(patch.multiple(config, PHONE_ENRICH_PAID=True, APOLLO_API_KEY="offline"))

    def run_photos(self, count):
        with patch.object(excel_export, "qualifying_photos", return_value=list(range(count))) as display:
            row = fixtures.ListingPipelineTests.run_listing(
                self, "crexi", {}, address="123 Example St Ste 101, Birmingham, AL 35203",
                spaces=[fixtures.suite(101, 800, 1250)])
        display.assert_called_once()
        self.assertEqual(display.call_args.args[0]["id"], row["id"])
        return row

    def test_zero_images_hold_without_paid_lookup_or_archiving(self):
        row = self.run_photos(0)
        self.assertEqual(row["conclusion"], "待重试")
        self.assertEqual(row["notes"], "合格图片不足3张（现有0张），待补图后再通过")
        self.assertTrue(row["quality"]["photo_incomplete"])
        self.assertTrue(row["step2"].startswith("pass"))
        self.assertTrue(row["quality"]["verification"]["duplicates"])
        self.assertFalse(store.is_failed_address(row["address"])[0])
        self.assertEqual(store.count_known(), 0)
        self.assertFalse(any(call.kwargs.get("allow_paid") for call in self.phone.call_args_list))
        self.enrich.assert_not_called()

    def test_three_images_admit_and_allow_last_payment_step(self):
        row = self.run_photos(3)
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual(store.count_known(), 1)
        self.assertTrue(any(call.kwargs.get("allow_paid") for call in self.phone.call_args_list))

    def assert_photo_shortage(self, count):
        row = self.run_photos(count)
        self.assertEqual(row["conclusion"], "待重试")
        self.assertTrue(row["quality"]["photo_incomplete"])
        self.assertEqual(store.count_known(), 0)
        self.assertFalse(any(call.kwargs.get("allow_paid") for call in self.phone.call_args_list))
        self.enrich.assert_not_called()

    def test_one_image_remains_retry_without_paid_lookup(self):
        self.assert_photo_shortage(1)

    def test_two_images_remain_retry_without_paid_lookup(self):
        self.assert_photo_shortage(2)

    def test_retry_preserves_completed_checks_while_requesting_more_photos(self):
        row = self.run_photos(0)
        resume = record_retry.prepare(row)["ticket"].resume
        self.assertTrue(resume["skip_smarty"])
        self.assertEqual(resume["reuse_r3"]["status"], "pass")
        self.assertEqual(resume["reuse_r4"]["status"], "pass")
        self.assertTrue(resume["refresh_photos"])

    def test_picture_shortage_keeps_bound_verified_street_for_photo_only_retry(self):
        row = self.run_photos(1)
        street = dict(status="pass", message="matched building", screenshot="", detail={"listing_use": "office"})
        quality = row["quality"]
        quality["verification"]["street"] = street
        quality["verification"]["address"] = row["address"]
        quality["verification"]["listing_url"] = row["listing_url"]
        store.update_record(row["id"], step3="pass：matched building", quality=quality)
        resume = record_retry.prepare(store.get_record(row["id"]))["ticket"].resume
        self.assertEqual(resume["reuse_r3"]["message"], street["message"])
        self.assertEqual(resume["reuse_r3"]["detail"], street["detail"])
        self.assertEqual(resume["reuse_r4"]["status"], "pass")
        self.assertTrue(resume["refresh_photos"])

    def test_unverified_street_is_not_reused_just_because_only_photos_are_missing(self):
        row = self.run_photos(1)
        quality = row["quality"]
        quality["verification"]["street"] = None
        store.update_record(row["id"], step3="suspect：unverified facade", quality=quality)
        resume = record_retry.prepare(store.get_record(row["id"]))["ticket"].resume
        self.assertIsNone(resume["reuse_r3"])
        self.assertEqual(resume["reuse_r4"]["status"], "pass")
