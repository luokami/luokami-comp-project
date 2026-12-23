"""纯内存回放多来源领取、退避和跨轮合并。"""
import queue
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import tests
from server.source_queue import SourceQueue


def card(number, source="crexi", **fields):
    return dict(source=source, listing_url=f"private/{number}", **fields)


class DynamicQueueTests(unittest.TestCase):
    def setUp(self):
        self.busy, self.cool = set(), set()
        self.policy = Mock()
        self.policy.peek.side_effect = lambda source: True if source in self.cool else None
        self.policy.read_busy.side_effect = self.busy.__contains__
        self.q = SourceQueue(self.policy, "crexi")

    def test_preloaded_direct_and_resume_can_verify_during_cooldown(self):
        self.cool.add("cbre")
        self.busy.add("cityfeet")
        raw = card(1)
        self.q.put(raw)
        fast = [card(2, "cbre", _preloaded_detail={}), card(3, "cityfeet", _verification_ready=True),
                card(4, "loopnet", _queued=SimpleNamespace(resume={"skip_smarty": True}))]
        for item in fast:
            self.q.put(item)
        self.assertEqual([self.q.get(False) for _ in fast], fast)
        self.assertIs(self.q.get(False), raw)
        self.assertTrue(self.q.empty())

    def test_burst_keeps_raw_reads_progressing_and_preserves_fifo(self):
        raw = [card(i) for i in range(2)]
        fast = [card(i + 10, detail_loaded=True) for i in range(7)]
        for item in raw + fast:
            self.q.put(item)
        self.assertEqual([self.q.get(False) for _ in range(9)],
                         fast[:3] + raw[:1] + fast[3:6] + raw[1:] + fast[6:])

    def test_ready_source_rotation(self):
        for i in range(10):
            self.q.put(card(i))
        self.q.put(card(20, "cbre"))
        self.q.put(card(21, "officespace"))
        self.assertEqual([self.q.get(False)["source"] for _ in range(4)],
                         ["crexi", "cbre", "officespace", "crexi"])

    def test_round_gate_blocks_verification_but_allows_early_detail_read(self):
        gate = threading.Event()
        fast = card(1, _verification_ready=True, _round_ready=gate)
        raw = card(2, _round_ready=gate)
        self.q.put(fast)
        self.q.put(raw)
        self.assertIs(self.q.get(False), raw)
        self.q.defer(dict(raw, _awaiting_round=True))
        with self.assertRaises(queue.Empty):
            self.q.get(False)
        self.assertIn("等合并 2 条", self.q.wait_summary())
        gate.set()
        self.assertIs(self.q.get(False), fast)
        self.assertEqual(self.q.get(False)["listing_url"], raw["listing_url"])

    def test_depth_summary_and_nonblocking_capacity(self):
        q = SourceQueue(self.policy, "crexi", maxsize=2)
        self.assertIn("队列为空", q.wait_summary())
        self.cool.add("crexi")
        self.busy.add("loopnet")
        q.put(card(1))
        q.put(card(2, "loopnet"))
        with self.assertRaises(queue.Full):
            q.put(card(3), False)
        with self.assertRaises(queue.Empty):
            q.get(False)
        q.put(card(4))
        q.put(card(5, "cbre"))
        self.assertEqual(q.source_depth(" Crexi "), 2)
        self.assertEqual(q.source_depth("cbre"), 1)
        self.assertEqual(q.source_depth("cityfeet"), 0)
        summary = q.wait_summary()
        self.assertIn("冷却 Crexi 2条", summary)
        self.assertIn("同厂商忙 LoopNet 1条", summary)
        self.assertIn("可领取 1 条", summary)
        self.assertNotIn("private", summary)
        self.assertEqual(q.get(False)["source"], "cbre")
        self.assertEqual(q.qsize(), 3)
        self.busy.clear()
        self.assertEqual(q.get(False)["source"], "loopnet")
        self.cool.clear()
        self.assertEqual([q.get(False)["listing_url"] for _ in range(2)], ["private/1", "private/4"])

    def test_read_after_status_sentinel_and_negative_timeout(self):
        self.q.defer(card(1), read_after=time.monotonic() + 90)
        self.q.put(None)
        self.assertIsNone(self.q.get(False))
        self.assertIn("冷却", self.q.wait_summary())
        with self.assertRaises(ValueError):
            self.q.get(timeout=-1)
        with self.assertRaises(queue.Empty):
            self.q.get(timeout=0)
        self.assertEqual(self.q.source_depth("crexi"), 1)

    def test_cooldown_polling_is_once_per_source_per_scan(self):
        self.busy.add("cityfeet")
        for i in range(60):
            self.q.put(card(i, "cityfeet"))
        with self.assertRaises(queue.Empty):
            self.q.get(False)
        self.policy.peek.assert_called_once_with("cityfeet")
        self.policy.read_busy.assert_called_once_with("cityfeet")
        self.assertEqual(self.q.source_depth("cityfeet"), 60)
