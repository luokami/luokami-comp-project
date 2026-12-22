"""离线验证防 403 限流、厂商合并桶、滑动窗口配额、随机抖动、非办公预筛与单站详情会话。"""
import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tests
from server import browser, pipeline
from server.shared_pacing import SharedPacing, VENDOR_OF
from server.source_reads import SourceReads, detail_key
from server.source_recovery import SourceRecovery
from server.steps import crexi


class Anti403PacingTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.clock = lambda: self.now

    def finish(self, reader):
        with self.assertRaises(StopIteration) as done:
            next(reader)
        return done.exception.value

    def test_vendor_bucket_throttles_costar_and_yardi_without_blocking_other_vendors(self):
        pacing = SharedPacing(False, clock=self.clock, wall_clock=self.clock)
        reads = SourceReads(pacing, clock=self.clock, window_limits={})
        policy = SourceRecovery(clock=self.clock, scheduler=reads)

        self.assertEqual(VENDOR_OF["loopnet"], "costar")
        self.assertEqual(VENDOR_OF["cityfeet"], "costar")
        self.assertEqual(VENDOR_OF["commercialcafe"], "yardi")
        self.assertEqual(VENDOR_OF["commercialsearch"], "yardi")

        # LoopNet 开始后，同厂商 CityFeet 必须遵守 CoStar 5 秒间隔；Crexi 不受影响
        self.finish(policy.scheduled("loopnet", lambda: {"status": "pass"}, lambda: False))
        cf_reader = policy.scheduled("cityfeet", lambda: {"address": "A"}, lambda: False)
        wait = next(cf_reader)
        self.assertEqual(wait.reason, "同厂商排队")
        self.assertEqual(wait.resume_at, self.now + 5.0)
        self.assertEqual(
            self.finish(policy.scheduled("crexi", lambda: {"address": "B"}, lambda: False))["address"],
            "B",
        )
        self.now += 5.0
        self.assertEqual(self.finish(cf_reader)["address"], "A")

        # CommercialCafe 开始后，同厂商 CommercialSearch 必须遵守 Yardi 4.5 秒间隔
        self.finish(policy.scheduled("commercialcafe", lambda: {"status": "pass"}, lambda: False))
        cs_reader = policy.scheduled("commercialsearch", lambda: {"address": "C"}, lambda: False)
        wait_y = next(cs_reader)
        self.assertEqual(wait_y.reason, "同厂商排队")
        self.assertEqual(wait_y.resume_at, self.now + 4.5)
        self.now += 4.5
        self.assertEqual(self.finish(cs_reader)["address"], "C")

    def test_cooling_source_does_not_consume_vendor_gap(self):
        pacing = SharedPacing(False, clock=self.clock, wall_clock=self.clock)
        with pacing.try_acquire("loopnet", 10.0, vendor="costar", vendor_gap=5.0) as slot:
            self.assertTrue(slot.acquired)
        # 仅 2 秒后，loopnet 自身仍在冷却中，试探 loopnet 不得推进 costar 厂商时间戳
        self.now += 2.0
        with pacing.try_acquire("loopnet", 10.0, vendor="costar", vendor_gap=5.0) as denied:
            self.assertFalse(denied.acquired)
        # 再过 3 秒（距初始 5 秒），cityfeet 应能立刻拿到 costar 许可
        self.now += 3.0
        with pacing.try_acquire("cityfeet", 6.0, vendor="costar", vendor_gap=5.0) as cf:
            self.assertTrue(cf.acquired)

    def test_shared_vendor_lock_file_works_across_instances(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p1 = SharedPacing(root, clock=self.clock, wall_clock=self.clock)
            p2 = SharedPacing(root, clock=self.clock, wall_clock=self.clock)
            with p1.try_acquire("loopnet", 12.0, vendor="costar", vendor_gap=5.0) as s1:
                self.assertTrue(s1.acquired and s1.shared)
            self.assertTrue((root / "source_pacing" / "costar.lock").exists())
            with p2.try_acquire("cityfeet", 6.0, vendor="costar", vendor_gap=5.0) as s2:
                self.assertFalse(s2.acquired)
                self.assertEqual(s2.wait, 5.0)

    def test_sliding_window_limit_and_cache_hit_bypass(self):
        pacing = SharedPacing(False, clock=self.clock, wall_clock=self.clock)
        reads = SourceReads(pacing, clock=self.clock, gaps={"crexi": 1.0}, window_limits={"crexi": (60.0, 2)})
        policy = SourceRecovery(clock=self.clock, scheduler=reads)

        calls = []

        def fetch(tag):
            def _op():
                calls.append(tag)
                return {"address": tag}
            return _op

        k1 = detail_key("https://www.crexi.com/1")
        self.finish(policy.scheduled("crexi", fetch("A1"), lambda: False, cache_key=k1))
        self.now += 10.0
        self.finish(policy.scheduled("crexi", fetch("A2"), lambda: False, cache_key=detail_key("https://www.crexi.com/2")))
        self.now += 10.0
        # 缓存命中不消耗窗口配额
        self.assertEqual(
            self.finish(policy.scheduled("crexi", fetch("A1-again"), lambda: False, cache_key=k1))["address"],
            "A1",
        )
        self.assertEqual(calls, ["A1", "A2"])
        # 第 3 个真实请求触发窗口限流，需等到 100 + 60 = 160
        r3 = policy.scheduled("crexi", fetch("A3"), lambda: False, cache_key=detail_key("https://www.crexi.com/3"))
        pause = next(r3)
        self.assertEqual(pause.reason, "窗口限流")
        self.assertEqual(pause.resume_at, 160.0)
        self.now = 160.0
        self.assertEqual(self.finish(r3)["address"], "A3")

    def test_jitter_extends_start_gap_within_expected_range(self):
        pacing = SharedPacing(False, clock=self.clock, wall_clock=self.clock)
        reads = SourceReads(pacing, clock=self.clock, gaps={"crexi": 4.0}, jitter=0.35, rng=lambda: 1.0, window_limits={})
        policy = SourceRecovery(clock=self.clock, scheduler=reads)
        self.finish(policy.scheduled("crexi", lambda: {"status": "pass"}, lambda: False))
        wait = next(policy.scheduled("crexi", lambda: {"address": "X"}, lambda: False))
        self.assertAlmostEqual(wait.resume_at, self.now + 4.0 * 1.35, places=6)

    def test_card_excluded_use_skips_detail_page_fetch(self):
        self.assertTrue(pipeline._card_excluded_use({"use_type": "Retail"}))
        self.assertTrue(pipeline._card_excluded_use({"use_type": "Industrial", "spaces": [{"use_type": "Warehouse"}]}))
        self.assertFalse(pipeline._card_excluded_use({"use_type": "Retail", "spaces": [{"use_type": "Office"}]}))
        self.assertFalse(pipeline._card_excluded_use({"use_type": "Retail, Office"}))
        self.assertFalse(pipeline._card_excluded_use({"use_type": ""}))

        # Crexi / CBRE 明确非办公卡片一律不开详情页
        self.assertFalse(pipeline._detail_needed({"use_type": "Retail", "undisclosed": True}, "crexi", crexi, "unknown"))
        self.assertFalse(pipeline._detail_needed({"use_type": "Industrial"}, "cbre", crexi, "unknown"))
        self.assertTrue(pipeline._detail_needed({"use_type": "Office"}, "crexi", crexi, "unknown"))
        self.assertTrue(pipeline._detail_needed({"use_type": "Retail, Office"}, "crexi", crexi, "unknown"))

    def test_crexi_parse_card_text_extracts_use_type(self):
        retail_card = "For Lease\n$3.00/SF/MO\n123 Main St\nRetail\n1,200 SqFt\n123 Main St\nLos Angeles, CA 90001"
        self.assertEqual(crexi._parse_card_text(retail_card)["use_type"], "Retail")
        office_card = "For Lease\n$2.50/SF/MO\n11751 Mississippi\nOffice\n3 spaces available\n11751 Mississippi Ave\nLos Angeles, CA 90025"
        self.assertEqual(crexi._parse_card_text(office_card)["use_type"], "Office")
        mixed_card = "For Lease\nOffice Building Downtown\n500 Broadway\nLos Angeles, CA 90013"
        self.assertEqual(crexi._parse_card_text(mixed_card)["use_type"], "")

    def test_detail_lane_pins_source_to_single_thread_and_namespace(self):
        runner = pipeline.TaskRunner("t1", {"source": "crexi"})
        runner._detail_pools_enabled = True
        seen = []

        def fake_fetch():
            seen.append((threading.current_thread().ident, getattr(browser._tls, "ns", "")))
            return "ok"

        try:
            self.assertEqual(runner._run_in_detail_lane("crexi", fake_fetch), "ok")
            self.assertEqual(runner._run_in_detail_lane("crexi", fake_fetch), "ok")
            self.assertEqual(seen[0][0], seen[1][0])
            self.assertEqual(seen[0][1], "")
            self.assertEqual(seen[1][1], "")
        finally:
            with patch.object(browser, "close_current") as close_mock:
                runner._close_detail_pools()
                close_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
