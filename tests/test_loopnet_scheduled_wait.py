"""离线验证 LoopNet 计划等待与直接读取共用同一份限速状态。"""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import tests
from server.steps import loopnet


class ScheduledWaitTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.state = {"reqs": 2, "blocks": 0}
        self.last = {"t": self.now, "n": 2}
        self.enterContext(patch.multiple(
            loopnet, _last_req=self.last, _pending_read=None,
            time=SimpleNamespace(time=lambda: self.now),
            _load_state=self.state.copy, _save_state=self.state.update,
        ))
        self.uniform = self.enterContext(patch.object(loopnet.random, "uniform", return_value=0))
        self.open_page = self.enterContext(patch.object(loopnet.browser, "new_listing_page"))
        self.sleep = self.enterContext(patch.object(loopnet.browser, "interruptible_sleep"))
        self.enterContext(patch.object(loopnet.browser, "stop_requested", return_value=False))

    def test_burst_wait_is_shared_by_list_and_detail_and_claimed_once(self):
        self.assertEqual(loopnet.read_delay(), 102)
        self.now += 12
        self.assertEqual(loopnet.read_delay(), 90)
        self.assertEqual(self.uniform.call_count, 2)
        with self.assertRaises(loopnet.ReadDeferred) as pending:
            loopnet.search_candidates("Mesa", "AZ", 0, 5000, _scheduled=True)
        self.assertEqual(pending.exception.delay, 90)
        self.open_page.assert_not_called()
        self.assertEqual(self.state["reqs"], 2)
        self.now += 90
        with patch.object(loopnet.listing_access, "detail_page", return_value=({"gone": True}, "")):
            self.assertTrue(loopnet.fetch_broker_info(
                "https://www.loopnet.com/Listing/123/", _scheduled=True)["gone"])
        with self.assertRaises(loopnet.ReadDeferred):
            loopnet.fetch_broker_info("https://www.loopnet.com/Listing/456/", _scheduled=True)
        self.open_page.assert_called_once()
        self.sleep.assert_not_called()
        self.assertEqual(self.state["reqs"], 3)
        self.assertEqual(self.last, {"t": 1102, "n": 3})
        self.assertEqual(loopnet.read_delay(), 12)

    def test_direct_read_invalidates_pending_plan(self):
        self.last.update(t=0.0, n=1)
        self.assertEqual(loopnet.read_delay(), 0)
        loopnet._throttle()
        with self.assertRaises(loopnet.ReadDeferred):
            loopnet.search_candidates("Mesa", "AZ", 0, 5000, _scheduled=True)
        self.open_page.assert_not_called()
        self.assertEqual(loopnet.read_delay(), 102)
        self.assertEqual(self.state["reqs"], 3)

    def test_outer_recovery_wait_also_counts_toward_internal_burst_interval(self):
        self.now += 120
        self.assertEqual(loopnet.read_delay(), 0)
        self.sleep.assert_not_called()
        self.assertEqual(self.state["reqs"], 2)

    def test_denial_slows_future_reads_and_busy_lock_defers_without_sleep(self):
        with loopnet._throttle_lock:
            self.assertGreater(loopnet.read_delay(), 0)
            with self.assertRaises(loopnet.ReadDeferred):
                loopnet.fetch_broker_info("https://www.loopnet.com/Listing/123/", _scheduled=True)
        self.assertEqual(loopnet.read_delay(), 102)
        loopnet._record_block()
        self.assertAlmostEqual(loopnet.read_delay(), 102 * 1.6)
        self.open_page.assert_not_called()
        self.sleep.assert_not_called()
        self.assertEqual(self.state, {"reqs": 2, "blocks": 1})
