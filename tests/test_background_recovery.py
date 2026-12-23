import time
import unittest
from unittest.mock import Mock, patch

import tests
from server import pipeline, store
from server.source_recovery import SourceRecovery
from tests import test_listing_pipeline as fixtures
from tests.test_denied_pipeline import _success, _result


def denied(code=403, **kw):
    return _result("fail", "denied", blocked=True, http_status=code, **kw)


def finish(reader):
    with unittest.TestCase().assertRaises(StopIteration) as caught:
        next(reader)
    return caught.exception.value


class BackgroundTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.policy = SourceRecovery(clock=lambda: self.now, delays=(), background=True)

    def deny(self, **kw):
        finish(self.policy.read("crexi", lambda: denied(**kw)))

    def check(self, fn):
        return finish(self.policy.background_probe("crexi", fn, lambda: False))

    def test_long_backoff_and_resume(self):
        self.deny()
        self.assertEqual(self.policy.check_at("crexi"), 1800)
        self.now = 1799
        fn = Mock(return_value=denied(429))
        self.check(fn)
        fn.assert_not_called()
        self.now = 1800
        self.check(fn)
        fn.assert_called_once()
        self.assertEqual(self.policy.check_at("crexi"), 5400)
        self.now = 5400
        self.check(lambda: _success("crexi", 100))
        self.assertTrue(self.policy.available("crexi"))
        self.assertIsNone(self.policy.check_at("crexi"))

    def test_manual_blocks_never_probed(self):
        for code, kw in [(401, {}), (403, dict(requires_verification=True)), (429, dict(auth_required=True))]:
            self.setUp()
            self.deny(code=code, **kw)
            self.assertIsNone(self.policy.check_at("crexi"))
            self.now = 100000
            fn = Mock()
            self.check(fn)
            fn.assert_not_called()

    def test_retry_after_across_break_and_challenge(self):
        self.deny(retry_after="7200")
        saved = self.policy.snapshot()
        self.setUp()
        self.policy.restore(saved)
        self.assertEqual(self.policy.check_at("crexi"), 7200)
        self.now = 7200
        self.check(lambda: denied(requires_verification=True))
        self.assertIsNone(self.policy.check_at("crexi"))
        self.assertFalse(self.policy.available("crexi"))

    def test_timeout_or_bad_page_never_restores(self):
        self.deny()
        for fn in [Mock(side_effect=TimeoutError()), lambda: {"status":"warn"},
                   lambda: dict(_success("crexi", 100), bad_city=True),
                   lambda: dict(_success("crexi", 100), parse_failed=True),
                   lambda: dict(_success("crexi", 100), page_ok=False)]:
            self.now = self.policy.check_at("crexi")
            self.check(fn)
            self.assertEqual(self.policy.check_at("crexi"), self.now + 3600)

    def test_cancellation_does_not_read(self):
        self.deny()
        self.now = 1800
        fn = Mock()
        finish(self.policy.background_probe("crexi", fn, lambda: True))
        fn.assert_not_called()
        self.assertFalse(self.policy.available("crexi"))


class QueueResumeTests(unittest.TestCase):
    setUp = fixtures.ListingPipelineTests.setUp

    def test_manual_hold_crosses_shift_without_web_request(self):
        args = dict(city="Birmingham", state="AL", workers=2, target=5,
                    source="crexi,loopnet", recovery_group="test-group")
        try:
            with patch.object(pipeline.crexi, "search_candidates") as held, \
                    patch.object(pipeline.loopnet, "search_candidates", return_value=_result("warn", "none", empty=True)):
                pipeline.TaskRunner("first", dict(args, verification_holds=["crexi"])).run()
                runner = pipeline.TaskRunner("second", args)
                runner.run()
                held.assert_not_called()
                self.assertTrue(runner._source_recovery.failure("crexi"))
        finally:
            pipeline._shift_recovery.pop("test-group", None)

    def test_real_queue_rejoins_from_probe_without_reread(self):
        runner = pipeline.TaskRunner("offline", dict(city="Birmingham", state="AL", workers=2,
            target=5, source="loopnet,crexi", price_min=500, price_max=2000))
        policy = runner._source_recovery
        policy._delays = ()
        policy._clock = lambda: time.monotonic() - 2000
        finish(policy.read("loopnet", denied))
        policy._clock = time.monotonic
        feed = pipeline.feed_of("loopnet")[0]
        with patch.object(feed, "search_candidates", return_value=dict(_success("loopnet", 903), total_pages=1)) as first, \
                patch.object(feed, "fetch_broker_info", return_value={}), \
                patch.object(pipeline.crexi, "search_candidates", return_value=_result("warn", "none", empty=True)):
            runner.run()
        logs = [ev.get("message","") for ev in runner.history]
        self.assertTrue(any("后台检测：试读" in msg for msg in logs), logs)
        self.assertTrue(any("已恢复" in msg for msg in logs), logs)
        self.assertEqual(first.call_count, 1, logs)
        self.assertEqual(len(store.list_records()), 1, logs)
