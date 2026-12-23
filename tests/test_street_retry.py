"""用合成 PNG 校验模型故障断点，不读取历史业务库，不启动浏览器。"""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

import tests
from server import config, record_retry, street_retry
from server.steps import streetview


class StreetRetryTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(config, "SHOTS_DIR", root))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network")))
        self.paths = []
        for i in range(3):
            image = Image.new("RGB", (480, 300), "gray")
            ImageDraw.Draw(image).rectangle((15, 10, 120 + i * 40, 200), fill="black")
            path = root / f"r23_maps_review_33.02_-117.123_{28+i}_pano_ab12_179799759101{i}.png"
            image.save(path)
            self.paths.append(str(path))
        self.url = "https://www.loopnet.com/Listing/23"
        self.address = "23 Main St, San Diego, CA 92111"
        self.result = dict(status="suspect", screenshot=self.paths[1], extra_shots=[self.paths[2]],
                           message="DeepSeek 对比调用失败: DeepSeek 连接或握手失败（TargetConnectError），连接未建立（街景入选 0/2 个角度）",
                           detail={"view_files": {"1": self.paths[1], "2": self.paths[2]}})
        self.v = dict(address=self.address, listing_url=self.url, street=None)
        street_retry.remember(self.v, 23, self.result)
        self.row = dict(id=23, step3="suspect：" + self.result["message"], step2="pass：地址",
                        source="loopnet", listing_url=self.url, address=self.address, conclusion="待重试",
                        screenshots=self.paths, quality=dict(verification=self.v,
                        listing=dict(source="loopnet", url=self.url), address_status="楼栋已核验",
                        terms=dict(base_monthly=700, area_sf=500, office_status="office")))

    def test_only_last_batch_is_reused_and_not_passed(self):
        resume = record_retry.prepare(self.row, (200, 1400))["ticket"].resume
        self.assertIsNone(resume["reuse_r3"])
        self.assertEqual(street_retry.validated_views(resume["retry_views"], "r23", self.address),
                         self.paths[1:])

    def test_no_reuse_after_identity_or_step_change(self):
        for fields in (dict(id=24), dict(address=self.address.replace("23", "27")),
                       dict(listing_url=self.url + "4"), dict(step3="suspect：未确认同楼"),
                       dict(screenshots=self.paths[:2])):
            self.assertIsNone(street_retry.for_record(dict(self.row, **fields), self.v))
        self.assertIsNone(street_retry.for_record(self.row, dict(self.v, street={"status": "pass"})))
        self.assertIsNone(street_retry.for_record(self.row, dict(self.v, retry_views=None)))

    def test_recheck_integrity_after_queue_wait(self):
        saved = street_retry.for_record(self.row, self.v)
        self.assertFalse(street_retry.validated_views(saved, "r24", self.address))
        self.assertFalse(street_retry.validated_views(saved, "r23", self.address + " Unit 2"))
        original = Path(self.paths[0]).read_bytes()
        for content in (original, b"invalid", b""):
            Path(self.paths[1]).write_bytes(content)
            self.assertFalse(street_retry.validated_views(saved, "r23", self.address))
        Path(self.paths[1]).unlink()
        self.assertFalse(street_retry.validated_views(saved, "r23", self.address))

    def test_no_ambiguous_batches_and_no_alternate_provider(self):
        for fields in (dict(detail={}), dict(status="pass"), dict(message="无可核实的挂牌原图"),
                       dict(extra_shots=[self.paths[0]]),
                       dict(detail=dict(self.result["detail"], street_source="Mapillary"))):
            v = dict(address=self.address, listing_url=self.url)
            street_retry.remember(v, 23, dict(self.result, **fields))
            self.assertNotIn("retry_views", v)
        v = dict(address=self.address, listing_url=self.url)
        street_retry.remember(v, 22, self.result)
        self.assertNotIn("retry_views", v)

    def test_renamed_views_leave_no_stale_entry(self):
        shots = self.paths.copy()
        selected, review = streetview._select_views(shots[1:], [1])
        self.assertEqual(len(selected), 1)
        result = dict(screenshot=selected[0], extra_shots=review)
        street_retry.drop_renamed(shots, result, self.v["retry_views"])
        self.assertEqual(shots, [self.paths[0], self.paths[2]])

    def test_model_failure_then_resume_reassesses_only_the_failed_google_batch(self):
        answer = dict(conclusion="pass", valid_views=[1], best_view=1, confidence=.98)
        failure = RuntimeError("DeepSeek 连接或握手失败（TargetConnectError），连接未建立")
        options = dict(tag="r23", photos=[self.paths[0]])
        with (patch.object(streetview, "_maps_cancelled", return_value=False),
              patch.object(streetview, "read_with_recovery", side_effect=lambda fn: fn()),
              patch.object(streetview, "_read_maps", return_value=self.paths[1:]) as fetch,
              patch.object(streetview.deepseek_client, "compare_images", side_effect=[failure, answer]) as model):
            first = streetview.check_street_view(self.address, **options)
            self.assertEqual(first["status"], "suspect")
            verification = dict(address=self.address, listing_url=self.url, street=None)
            street_retry.remember(verification, 23, first)
            self.row["quality"]["verification"] = verification
            self.row["step3"] = "suspect：" + first["message"]
            resume = record_retry.prepare(self.row, (200, 1400))["ticket"].resume
            final = streetview.check_street_view(self.address, retry_views=resume["retry_views"], **options)
            self.assertEqual(final["status"], "pass")
            self.assertEqual(model.call_count, 2)
            self.assertEqual(model.call_args.args[0], self.paths[1:])
            self.assertEqual(fetch.call_count, 1)
            self.assertIn("_photo_sv_ok_", final["screenshot"])
            self.assertTrue(Path(final["screenshot"]).exists())

    def test_invalid_file_at_execution_triggers_normal_google_collection(self):
        saved = record_retry.prepare(self.row, (200, 1400))["ticket"].resume["retry_views"]
        Path(self.paths[1]).unlink()
        with (patch.object(streetview, "_maps_cancelled", return_value=False),
              patch.object(streetview, "read_with_recovery", side_effect=lambda fn: fn()),
              patch.object(streetview, "_read_maps", return_value=[]) as fetch,
              patch.object(streetview.deepseek_client, "compare_images") as model):
            final = streetview.check_street_view(self.address, tag="r23", retry_views=saved)
            fetch.assert_called_once()
            model.assert_not_called()
            self.assertEqual(final["status"], "suspect")
