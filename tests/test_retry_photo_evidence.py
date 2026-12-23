"""Photo-only retry uses the existing task lane and preserves verified evidence."""
from unittest.mock import Mock, patch
import unittest

import tests
from server import config, pipeline, record_retry, store
from server.steps import streetview
from tests import test_pass_photo_gate as fixture


CBRE = "https://www.cbre.com/properties/details/US-SMPL-80951/river-park"
ADDRESS = "1451 River Park Drive Ste 205, Sacramento CA 95815"


class CbrePhotoRetrySourceTests(unittest.TestCase):
    def test_registered_cbre_gallery_can_be_backfilled(self):
        detail = Mock(return_value={"address": ADDRESS, "photo_urls": ["https://www.cbre.com/photo.jpg"]})
        with patch.object(streetview, "stop_requested", return_value=False), \
                patch.object(streetview, "download_photo_urls", return_value=["photo.jpg"]) as download:
            self.assertEqual(streetview.grab_listing_photos(
                CBRE, "r1", address=ADDRESS, fetch_detail=detail), ["photo.jpg"])
        detail.assert_called_once_with(CBRE)
        download.assert_called_once()

    def test_wrong_building_suite_and_identity_conflicts_never_download(self):
        for detail in ({"address": ADDRESS.replace("205", "206")},
                       {"address": ADDRESS.replace("1451", "1452")},
                       {"address": ADDRESS, "identity_conflict": True}):
            with self.subTest(detail=detail), patch.object(streetview, "stop_requested", return_value=False), \
                    patch.object(streetview, "download_photo_urls") as download:
                result = streetview.grab_listing_photos(
                    CBRE, "r1", address=ADDRESS, fetch_detail=lambda _: dict(detail, photo_urls=["photo"]))
                self.assertEqual(result, [])
                download.assert_not_called()


class PhotoRetryPipelineTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.PassPhotoGateTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)

    def test_added_photos_complete_same_record_without_repeating_smarty_street_or_duplicates(self):
        row = store.get_record(self.case.run_photos(1)["id"])
        ready = record_retry.prepare(row)
        runner = pipeline.TaskRunner("offline-photo-retry", ready["params"])
        pipeline.streetview.grab_listing_photos.reset_mock()
        additions = [str(config.SHOTS_DIR / f"r{row['id']}_photo{i}.jpg") for i in range(3)]
        pipeline.streetview.grab_listing_photos.return_value = additions
        pipeline.streetview.dedupe_photos.side_effect = lambda paths: paths
        before = [service.call_count for service in (
            pipeline.smarty.verify_address, pipeline.streetview.check_street_view,
            pipeline.opencorporates.check_duplicates)]
        with patch.object(pipeline, "_approval_photo_count", return_value=3):
            runner.run()
        after = store.get_record(row["id"])
        self.assertEqual(after["conclusion"], "通过", after["notes"])
        self.assertFalse(after["quality"].get("photo_incomplete"))
        self.assertEqual(store.count_known(), 1)
        self.assertEqual([service.call_count for service in (
            pipeline.smarty.verify_address, pipeline.streetview.check_street_view,
            pipeline.opencorporates.check_duplicates)], before)
        pipeline.streetview.grab_listing_photos.assert_called_once()
        self.assertTrue(all(p in after["screenshots"] for p in additions))

    def test_download_failure_leaves_same_record_retry_and_does_not_enrich_or_archive(self):
        row = store.get_record(self.case.run_photos(1)["id"])
        ready = record_retry.prepare(row)
        runner = pipeline.TaskRunner("offline-photo-retry", ready["params"])
        pipeline.streetview.grab_listing_photos.reset_mock()
        pipeline.streetview.grab_listing_photos.side_effect = RuntimeError("HTTP 403")
        with patch.object(pipeline, "_approval_photo_count", return_value=1):
            runner.run()
        after = store.get_record(row["id"])
        self.assertEqual(after["conclusion"], "待重试")
        self.assertTrue(after["quality"]["photo_incomplete"])
        self.assertEqual(store.count_known(), 0)
        self.case.enrich.assert_not_called()
        self.assertFalse(any(c.kwargs.get("allow_paid") for c in self.case.phone.call_args_list))

    def test_photo_merge_preserves_old_shots_when_claim_timestamp_changed(self):
        row = store.get_record(self.case.run_photos(1)["id"])
        original = dict(row, created_at="2020-01-01T00:00:00")
        old_shot = str(config.SHOTS_DIR / f"r{row['id']}_smarty1.png")
        original["screenshots"] = [old_shot]
        store.update_record(row["id"], conclusion="核查中", screenshots=[])
        runner = pipeline.TaskRunner("offline-photo-retry", {})
        added = str(config.SHOTS_DIR / f"r{row['id']}_photo4.jpg")
        pipeline.streetview.grab_listing_photos.return_value = [added]
        pipeline.streetview.dedupe_photos.side_effect = lambda paths: paths
        photos, shots = runner._retry_photo_evidence(original, [])
        self.assertEqual(photos, [added])
        self.assertEqual(shots, [old_shot, added])
        self.assertEqual(store.get_record(row["id"])["screenshots"], shots)

    def test_changed_record_during_download_is_not_overwritten(self):
        row = store.get_record(self.case.run_photos(1)["id"])
        store.update_record(row["id"], conclusion="核查中")
        original = store.get_record(row["id"])
        added = str(config.SHOTS_DIR / f"r{row['id']}_photo4.jpg")

        def download(*args, **kwargs):
            store.update_record(row["id"], notes="edited while downloading")
            return [added]

        pipeline.streetview.grab_listing_photos.side_effect = download
        runner = pipeline.TaskRunner("offline-photo-retry", {})
        with self.assertRaises(store.ManualReviewPreserved):
            runner._retry_photo_evidence(original, [])
        final = store.get_record(row["id"])
        self.assertEqual(final["notes"], "edited while downloading")
        self.assertNotIn(added, final["screenshots"])

    def test_empty_and_exception_results_preserve_concurrent_notes_and_steps(self):
        row = store.get_record(self.case.run_photos(1)["id"])
        for raises in (False, True):
            with self.subTest(raises=raises):
                store.update_record(row["id"], conclusion="核查中", notes="before download")
                original = store.get_record(row["id"])

                def download(*args, **kwargs):
                    store.update_record(row["id"], notes="concurrent note")
                    if raises:
                        raise RuntimeError("offline failure")
                    return []

                pipeline.streetview.grab_listing_photos.side_effect = download
                runner = pipeline.TaskRunner("offline-photo-retry", {})
                with self.assertRaises(store.ManualReviewPreserved):
                    runner._retry_photo_evidence(original, [])
                final = store.get_record(row["id"])
                self.assertEqual(final["notes"], "concurrent note")
                self.assertEqual(final["conclusion"], "待重试")
                self.assertEqual(final["step2"], original["step2"])
                pipeline.streetview.grab_listing_photos.side_effect = None

    def test_claim_atomically_preserves_completed_checks_before_cancel(self):
        original = store.get_record(self.case.run_photos(1)["id"])
        ready = record_retry.prepare(original)
        self.assertTrue(store.claim_recovery(original, set(), ready["plan"]["budget"],
                        explicit=True, resume=ready["ticket"].resume))
        claimed = store.get_record(original["id"])
        for key in ("screenshots", "step2", "step3", "step4"):
            self.assertEqual(claimed[key], original[key])

    def test_photo_retry_does_not_reuse_unbound_duplicate_check(self):
        original = store.get_record(self.case.run_photos(1)["id"])
        original["quality"]["verification"]["listing_url"] = "https://www.loopnet.com/Listing/other/999/"
        resume = record_retry.prepare(original)["ticket"].resume
        self.assertIsNone(resume["reuse_r3"])
        self.assertIsNone(resume["reuse_r4"])

    def test_batch_photo_retry_uses_each_records_saved_budget(self):
        from copy import deepcopy
        import json
        from server import batch_retry
        original = store.get_record(self.case.run_photos(1)["id"])
        for limit, new_price, expected in ((2000, 3000, "不通过"), (8000, 6000, "通过")):
            with self.subTest(limit=limit):
                row = deepcopy(original)
                row["address"] = original["address"].replace("123 Example", f"{limit} Example")
                row["listing_url"] = f"https://www.crexi.com/lease/properties/{limit}/offline"
                row["price_check"] = json.loads(row["price_check"] or "{}")
                row["price_check"]["budget"] = [0, limit]
                row["quality"]["retry_context"]["budget"] = [0, limit]
                row["quality"]["listing"]["url"] = row["listing_url"]
                row["quality"]["verification"].update(address=row["address"], listing_url=row["listing_url"])
                rid = store.insert_record(row)
                self.assertTrue(rid)
                store.update_record(rid, step2=row["step2"], step3=row["step3"], step4=row["step4"],
                                    price_check=row["price_check"])
                plan = batch_retry.plan([rid])
                params, accepted, skipped = batch_retry.prepare(plan["items"])
                self.assertEqual(accepted, [rid], skipped)
                self.assertNotIn("price_max", params)
                detail = dict(address=row["address"], use_type="Office", photo_urls=["https://example.com/p.jpg"],
                              spaces=[dict(name="Suite 101", price=f"${new_price}/MO", monthly=new_price, area="800 SF")])
                runner = pipeline.TaskRunner("offline-batch-retry", params)
                with patch.object(runner, "_source_detail", return_value=detail), \
                        patch.object(streetview, "stop_requested", return_value=False), \
                        patch.object(streetview, "download_photo_urls", return_value=["added.jpg"]), \
                        patch.object(pipeline, "_approval_photo_count", return_value=3):
                    pipeline.streetview.grab_listing_photos.side_effect = streetview._grab_listing_photos
                    runner.run()
                final = store.get_record(rid)
                self.assertEqual(final["conclusion"], expected, ascii(final["notes"]))

    def test_cached_conflict_prevents_network_and_approval(self):
        rid = self.case.run_photos(1)["id"]
        store.update_record(rid, conclusion="核查中")
        current = store.get_record(rid)
        runner = pipeline.TaskRunner("offline-photo-retry", dict(price_min=0,price_max=5000))
        def cached(row, limit, check_info):
            return ["unexpected"] if check_info(dict(address=row["address"],available_date="Leased")) else []
        with patch.object(pipeline.local_gallery, "cached_photos", side_effect=cached), patch.object(
                pipeline.streetview, "grab_listing_photos") as remote:
            with self.assertRaises(store.ManualReviewPreserved):
                runner._retry_photo_evidence(current, [], budget=(0,5000))
            remote.assert_not_called()
        self.assertEqual(store.get_record(rid)["conclusion"],"不通过")

    def test_new_same_suite_conflicts_stop_photo_retry_before_download(self):
        original = store.get_record(self.case.run_photos(1)["id"])
        real_grab = streetview._grab_listing_photos
        for changed in ({"use_type": "Retail"}, {"available_date": "Leased"},
                        {"spaces": [{"name": "Suite 101", "price": "$9900/MO", "area": "500 SF", "monthly": 9900}]}):
            with self.subTest(changed=changed):
                store.update_record(original["id"], conclusion="核查中")
                current = store.get_record(original["id"])
                detail = dict(address=original["address"], photo_urls=["https://example.com/photo.jpg"], **changed)
                runner = pipeline.TaskRunner("offline-photo-retry", dict(price_min=0, price_max=5000))
                with patch.object(runner, "_source_detail", return_value=detail), \
                        patch.object(streetview, "stop_requested", return_value=False), \
                        patch.object(streetview, "download_photo_urls") as download:
                    pipeline.streetview.grab_listing_photos.side_effect = real_grab
                    with self.assertRaises(store.ManualReviewPreserved):
                        runner._retry_photo_evidence(current, [], budget=(0, 5000))
                download.assert_not_called()
                final = store.get_record(original["id"])
                self.assertEqual(final["conclusion"], "不通过")
                self.assertIn("补图时", final["notes"])


if __name__ == "__main__":
    unittest.main()
