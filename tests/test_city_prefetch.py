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

    def test_idle_refill_past_two_cities_keeps_other_source_cooldown(self):
        self.run_idle_refill(full=False)

    def test_no_extra_city_when_busy_and_ready_fill_four_windows(self):
        self.run_idle_refill(full=True)

    def run_idle_refill(self, full):
        cities = ["Birmingham", "Mobile", "Huntsville", "Montgomery"]
        runner = pipeline.TaskRunner("idle-refill", dict(scope="state", state="AL",
            source="loopnet,crexi", workers=4, price_min=500, price_max=2000, target=5))
        runner._next_city = cities[1]
        runner._city_order, runner.city_index = cities, 1
        runner._city_deadline = time.time() + 12
        runner._prefetched = set()
        deadline = time.monotonic() + 120
        runner._parked_details = [(dict(source="crexi", address="123 Main St, Birmingham, AL",
                                        listing_url="https://www.crexi.com/lease/properties/123"), deadline)]
        visits = []

        def listing(city, *args, **kwargs):
            visits.append(city)
            if city == cities[2]:
                with runner._stats_lock:
                    runner._busy.update((1, 2))
            return _result("warn", "empty", empty=True, page_ok=True, last_page=True, total_pages=1)

        capacity_checks = []
        def capacity():
            if full and len(visits) >= 3:
                capacity_checks.append(len(visits))
                if len(capacity_checks) == 1:
                    return 2
            return 0

        with patch.object(pipeline.feed_of("loopnet")[0], "search_candidates", side_effect=listing), \
             patch.object(pipeline.crexi, "search_candidates") as cooling, \
             patch.object(SourceQueue, "available_slots", side_effect=capacity):
            runner._run_city(cities[0], "AL", 5)
        cooling.assert_not_called()
        if full:
            self.assertEqual(capacity_checks[:2], [3, 3])
        self.assertEqual(visits, cities)
        self.assertTrue(any("空闲补货" in e.get("message", "") for e in runner.history))
        self.assertEqual(runner._parked_details[0][1], deadline)

    def test_cimls_skips_recent_then_advances_past_two_empty_cities(self):
        cities = ["Birmingham", "Mobile", "Huntsville", "Montgomery", "Tuscaloosa"]
        runner = pipeline.TaskRunner("cimls-next", dict(scope="state", state="AL",
            source="cimls,crexi", workers=4, price_min=500, price_max=2000, target=5))
        runner._next_city = cities[1]
        runner._city_order, runner.city_index = cities, 1
        runner._city_deadline = time.time() + 10
        for city in cities[:2]:
            key = store.page_key(city, "AL", 500, 2000, source="cimls")
            store.page_mark(key, 1)
            store.page_limit_set(key, 1)
        reached = threading.Event()
        visits = []
        def listing(city, *args, **kwargs):
            visits.append(city)
            if city == cities[-1]:
                reached.set()
            return _result("warn", "empty", empty=True, page_ok=True,
                           last_page=True, total_pages=1, skipped_count=int(city == cities[2]))
        def peer(*args, **kwargs):
            reached.wait(3)
            return _result("warn", "empty", empty=True)
        # 复现 13 条队列只有一个独立通道可领，其余条目不应拦住 CIMLS。
        with patch.object(SourceQueue, "qsize", return_value=13), \
             patch.object(SourceQueue, "available_slots", return_value=1), \
             patch.object(pipeline.feed_of("cimls")[0], "search_candidates", side_effect=listing), \
             patch.object(pipeline.crexi, "search_candidates", side_effect=peer):
            runner._run_city(cities[0], "AL", 5)
        self.assertEqual(visits, cities[2:])
        for city in cities[2:]:
            key = store.page_key(city, "AL", 500, 2000, source="cimls")
            self.assertEqual(bool(store.page_window(key)[2]), city != cities[2])
        row = runner.source_progress.snapshot()["rows"]["cimls"]
        self.assertEqual((row["listing_city"], row["skip_reason"], row["next_check_at"]),
                         (cities[-1], "", 0))

    def test_download_keeps_claim_but_releases_detail_capacity(self):
        q = SourceQueue(SourceRecovery(), "cbre", track=True)
        q.put(dict(source="cbre", listing_url="first"))
        claims = q.claims(lambda: False, threading.Event())
        card = next(claims)
        self.assertEqual(q.pending_reads("cbre"), 1)
        q.detail_finished(card)
        self.assertEqual(q.pending_reads("cbre"), 0)
        self.assertEqual(q.outstanding("cbre"), 1)
        claims.close()
        self.assertEqual(q.outstanding("cbre"), 0)
        q.put(dict(source="cbre", listing_url="second"))
        self.assertEqual(q.pending_reads("cbre"), 1)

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
