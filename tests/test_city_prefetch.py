import threading
import time
import unittest
from unittest.mock import patch

import tests
from server import pipeline, store
from server.source_queue import SourceQueue
from server.source_recovery import SourceRecovery
from tests.test_denied_pipeline import _result, _success
from tests import test_listing_pipeline as fixtures


class PrefetchTests(unittest.TestCase):
    setUp = fixtures.ListingPipelineTests.setUp

    def test_capacity_counts_vendor_once_and_skips_cooling(self):
        recovery = SourceRecovery()
        q = SourceQueue(recovery, "crexi")
        for source in ("loopnet", "cityfeet", "crexi", "crexi"):
            q.put(dict(source=source, listing_url="url"))
        q.put(dict(source="crexi", detail_loaded=True))
        self.assertEqual(q.available_slots(), 3)
        with patch.object(recovery, "read_busy", side_effect=lambda key: key == "crexi"):
            self.assertEqual(q.available_slots(), 2)

    def run_overlap(self, cancel=False, deny=False, ambiguous=False, cooldown=False):
        started = threading.Event()
        overlap = []
        calls = []
        runner = pipeline.TaskRunner("test-ahead", dict(city="", scope="state", state="AL",
            cities=["Birmingham", "Mobile"], source="loopnet,crexi", workers=3,
            price_min=500, price_max=2000, target=5))
        runner._next_city = "Mobile"
        runner._city_deadline = time.time() + 10

        def slow(*args, **kwargs):
            overlap.append(started.wait(0.2 if deny else 4))
            return _result("warn", "empty", empty=True)

        def fast(city, *args, **kwargs):
            calls.append((city, kwargs["page"]))
            if city == "Birmingham":
                if deny:
                    return _result("fail", "blocked", blocked=True, requires_verification=True)
                return _result("warn", "empty", empty=True)
            started.set()
            if cancel:
                runner.stopped = True
            page = _success("loopnet", 812)
            page["candidates"][0]["address"] = "812 Example St, Mobile, AL 36602"
            if ambiguous:
                page["candidates"][0]["address"] = "812 Example St"
            if cooldown:
                return _result("fail", "HTTP 403", blocked=True, http_status=403)
            return page

        with patch.object(pipeline.feed_of("loopnet")[0], "search_candidates", side_effect=fast), \
                patch.object(pipeline.feed_of("loopnet")[0], "fetch_broker_info", return_value={}), \
                patch.object(pipeline.feed_of("crexi")[0], "search_candidates", side_effect=slow):
            runner._run_city("Birmingham", "AL", 5)
        logs = [e.get("message") for e in runner.history]
        self.assertEqual(overlap, [not deny], logs)
        self.assertEqual(calls, [("Birmingham", 1)] + ([] if deny else [("Mobile", 1)]), logs)
        self.assertFalse(store.page_seen_set(store.page_key("Birmingham", "AL", 500, 2000, source="loopnet")))
        expected = set() if cancel or deny or ambiguous or cooldown else {1}
        self.assertEqual(store.page_seen_set(store.page_key("Mobile", "AL", 500, 2000, source="loopnet")), expected, logs)
        self.assertEqual([r["quality"]["retry_context"]["search_scope"]["city"] for r in store.list_records()], ["Mobile"] if expected else [], logs)

    def test_next_city_one_page_while_current_source_busy(self):
        self.run_overlap()

    def test_cancel_keeps_page_unchecked(self):
        self.run_overlap(cancel=True)

    def test_blocked_source_not_reopened_for_next_city(self):
        self.run_overlap(deny=True)

    def test_unknown_city_keeps_page_unchecked(self):
        self.run_overlap(ambiguous=True)

    def test_prefetch_denial_returns_without_waiting_for_probe(self):
        start = time.monotonic()
        self.run_overlap(cooldown=True)
        self.assertLess(time.monotonic() - start, 10)
