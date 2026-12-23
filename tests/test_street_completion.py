"""合成图片、临时数据库、假模型，验证按需补图与真实放行。"""
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from PIL import Image

from tests import test_listing_pipeline as fx
from server import config, pipeline, store, excel_export, photo_policy, record_retry
from server.steps import street_sources as sources, streetview as sv


def verified(path, score=.8):
    check = dict(view=1, scene="facade", feature="arched entrance", confidence=score, source=[1])
    return dict(status="pass", message="matched", screenshot=path, extra_shots=[],
                detail=dict(conclusion="pass", listing_use="office", source_exteriors=[1],
                            view_files={"1": path}, view_checks=[check], valid_views=[1], matched_views=[1]))


class CompletionTests(TestCase):
    def setUp(self):
        self.enterContext(patch.object(sv, "_maps_cancelled", return_value=False))
        self.enterContext(patch.object(sources, "credit"))
        self.used = []
        def fake(address, tag, cancelled, report, *, exclude=()):
            self.excluded = exclude.copy() if exclude else []
            for name in ("Mapillary", "Mapillary", "KartaView"):
                self.used.append(name)
                report.append(dict(source=name, views=[{}]))
                yield name, ["frame"]
        self.enterContext(patch.object(sources, "batches", fake))

    def check(self, first, *items):
        with patch.object(sv, "_assess_views", side_effect=items):
            return sv.supplement_street("123 Main St", "r12", ["original"], first, pipeline._street_conflict,
                photo_complete=lambda r: bool(photo_policy.confident_views(r["detail"]))
                    or len(r["detail"]["matched_views"]) >= 3)

    def test_mapillary_pass_still_needs_karta_and_preserves_numbering(self):
        first = dict(status="suspect", message="Google Maps 访问失败", detail={})
        unclear = dict(status="suspect", message="unclear", detail={"conclusion": "suspect"})
        out = self.check(first, verified("a"), unclear, verified("b", .98))
        self.assertEqual(self.used, ["Mapillary", "Mapillary", "KartaView"])
        self.assertEqual(out["detail"]["view_files"], {"1": "a", "2": "b"})
        self.assertEqual(out["detail"]["matched_views"], [1, 2])
        self.assertEqual(photo_policy.confident_views(out["detail"]), {2})
        self.assertEqual(out["extra_shots"], ["b"])

    def test_earlier_shots_excluded_and_three_enough(self):
        out = self.check(verified("original"), verified("two"), verified("three"))
        self.assertEqual(self.excluded, ["original"])
        self.assertEqual(len(self.used), 2)
        self.assertEqual(out["detail"]["valid_views"], [1, 2, 3])

    def test_new_lock_drops_unbound_previous_view(self):
        current = verified("red", .99)
        current["detail"].update(multi_building=True, target_building={"number": "123"})
        out = self.check(verified("blue"), current)
        self.assertEqual(out["detail"]["view_files"], {"1": "red"})
        self.assertEqual(out["detail"]["matched_views"], [1])

    def test_locked_building_cannot_merge_neighbor(self):
        first = verified("red")
        first["detail"].update(multi_building=True, target_building={"number": "123"})
        out = self.check(first, verified("blue", .99))
        self.assertEqual(out["status"], "suspect")
        self.assertEqual(out["detail"]["matched_views"], [])

    def test_unresolved_multiple_buildings_cannot_fall_back_to_single(self):
        first = dict(status="suspect", message="多栋楼", detail=dict(multi_building=True, conclusion="suspect"))
        self.assertEqual(self.check(first, verified("blue", .99))["status"], "suspect")
        self.assertFalse(self.used)

    def test_cancel_preserves_previously_verified_street(self):
        with patch.object(sv, "_maps_cancelled", side_effect=[False, True, True]):
            out = self.check(verified("original"))
        self.assertEqual(out["status"], "pass")
        self.assertEqual(out["screenshot"], "original")

    def test_high_confidence_stops_immediately_and_conflict_cannot_be_ignored(self):
        self.check(verified("single", .95))
        self.assertFalse(self.used)
        bad = verified("two", .99)
        bad["detail"]["visible_number"] = "456"
        self.assertTrue(pipeline._street_conflict("123 Main St", self.check(verified("one"), bad)))
        self.assertEqual(len(self.used), 1)


class ApprovalTests(TestCase):
    def setUp(self):
        real = pipeline._approval_photo_count
        fx.ListingPipelineTests.setUp(self)
        self.enterContext(patch.object(pipeline, "_approval_photo_count", real))
        self.enterContext(patch.object(pipeline.email_enrich, "after_pass"))
        self.enterContext(patch.object(pipeline.Evidence, "collect_phone"))
        self.enterContext(patch.object(pipeline.Evidence, "supplement"))

    def run_case(self, confidence):
        def compare(*args, tag, **kwargs):
            path = Path(config.SHOTS_DIR) / f"{tag}_photo_sv_ok_34_-118_87_pano_101.png"
            path.parent.mkdir(exist_ok=True)
            Image.effect_noise((400, 300), 30).convert("RGB").save(path)
            result = verified(str(path), confidence)
            result["detail"]["view_checks"][0].update(source=[], number="123", plate_location="over entrance")
            return result
        pipeline.streetview.check_street_view.side_effect = compare
        return fx.ListingPipelineTests.run_listing(self, "crexi", {},
            address="123 Example St Ste 101, Birmingham, AL 35203", spaces=[fx.suite(101, 800, 1250)])

    def test_single_verified_angle_admits_and_export_does_not_request_more(self):
        row = self.run_case(.95)
        self.assertEqual(row["conclusion"], "通过", row["notes"])
        self.assertTrue(photo_policy.high_confidence_photo(row))
        self.assertFalse(excel_export._needs_photo(row))
        self.assertEqual(store.count_known(), 1)
        from openpyxl import load_workbook
        for success in (True, False):
            path = str(Path(config.DATA_DIR) / "test.xlsx")
            with patch.object(excel_export, "_embed", return_value=success):
                excel_export.export_records([row], out_path=path)
            book = load_workbook(path)
            self.assertEqual("图片不足" in book.sheetnames, not success)
            book.close()

    def test_old_multi_building_refresh_requires_new_lock(self):
        row = self.run_case(.94)
        quality = row["quality"]
        quality["verification"]["street"]["detail"]["reason"] = "相邻红色金属板楼体"
        store.update_record(row["id"], quality=quality)
        runner = pipeline.TaskRunner("retry", record_retry.prepare(store.get_record(row["id"]))["params"])
        with patch.object(runner, "_retry_photo_evidence", return_value=([], row["screenshots"])):
            runner.run()
        kwargs = pipeline.streetview.check_street_view.call_args.kwargs
        self.assertTrue(kwargs["reread_buildings"])
        self.assertNotIn("prior_street", kwargs)

    def test_optional_timeout_preserves_prior_and_excluded_view(self):
        row = self.run_case(.94)
        quality = row["quality"]
        prior = quality["verification"]["street"]
        prior["detail"]["view_checks"][0]["confidence"] = .99
        quality["street_export"] = {Path(prior["screenshot"]).name: False}
        store.update_record(row["id"], quality=quality)
        params = record_retry.prepare(store.get_record(row["id"]))["params"]
        runner = pipeline.TaskRunner("retry", params)
        calls = []
        def timeout(*args, prior_street, photo_complete, **kwargs):
            calls.append(photo_complete(prior_street))
            raise TimeoutError()
        pipeline.streetview.check_street_view.side_effect = timeout
        from concurrent.futures import Future
        def submit(task):
            job = Future()
            job.set_deadline = lambda *args: None
            try:
                job.set_result(task())
            except TimeoutError as exc:
                job.set_exception(exc)
            return job
        pipeline.browser.submit.side_effect = submit
        with patch.object(runner, "_retry_photo_evidence", return_value=([], row["screenshots"])):
            runner.run()
        self.assertEqual(calls, [False])
        after = store.get_record(row["id"])
        self.assertEqual(after["conclusion"], "待重试")
        self.assertEqual(after["quality"]["verification"]["street"]["status"], "pass")

    def test_low_confidence_keeps_photo_retry(self):
        row = self.run_case(.94)
        self.assertEqual(row["conclusion"], "待重试")
        self.assertTrue(row["quality"]["photo_incomplete"])

    def test_company_failure_still_blocks(self):
        pipeline.opencorporates.check_duplicates.return_value = dict(status="fail", message="too many")
        self.assertEqual(self.run_case(.99)["conclusion"], "不通过")
