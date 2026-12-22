import os
import queue
import threading
import unittest
from unittest.mock import Mock, patch

import tests
from server import browser


class AuxiliaryCleanupTests(unittest.TestCase):
    def test_idle_lane_closes_browser_and_accepts_next_job(self):
        box, event = {}, threading.Event()
        q = Mock()
        q.get.side_effect = [queue.Empty(), (lambda: 42, box, event), None]
        with patch.object(browser, "close_current") as close, \
                patch.object(browser, "stop_requested", return_value=False):
            browser._aux_loop(q, "_w2")
        self.assertEqual(box["ok"], 42)
        self.assertTrue(event.is_set())
        self.assertEqual(close.call_count, 2)
        self.assertEqual(q.get.call_args.kwargs, {"timeout": 60})

    def test_stop_and_lane_shutdown_release_resources_after_job(self):
        box, event = {}, threading.Event()
        q = Mock()
        q.get.side_effect = [(lambda: 42, box, event), None]
        with patch.object(browser, "close_current") as close, \
                patch.object(browser, "stop_requested", return_value=True):
            browser._aux_loop(q, "_w2")
        self.assertTrue(event.is_set())
        self.assertEqual(close.call_count, 2)

    def test_owner_environment_is_restored_after_failed_launch(self):
        try:
            from playwright._impl import transport
        except ImportError:
            from playwright._impl import _transport as transport
        with patch.object(browser.sys, "platform", "win32"), \
                patch.dict(os.environ, {"PROPERTY_BROWSER_OWNER_PID": "previous"}), \
                patch.object(transport, "compute_driver_executable"), \
                patch.object(browser, "sync_playwright") as pw:
            def fail():
                self.assertEqual(os.environ["PROPERTY_BROWSER_OWNER_PID"], str(os.getpid()))
                raise RuntimeError("offline")
            pw.return_value.start.side_effect = fail
            with self.assertRaises(RuntimeError):
                browser._start_background_playwright()
            self.assertEqual(os.environ["PROPERTY_BROWSER_OWNER_PID"], "previous")
