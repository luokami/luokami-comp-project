"""离线验证真实调度、缓存、任务队列，不触碰业务库。"""
import queue
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import tests
from server.source_queue import SourceQueue
from server.source_reads import SourceReads, detail_key
from server.source_recovery import SourceRecovery
from server.shared_pacing import SharedPacing


class ScheduledTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        clock = lambda: self.now
        self.pacing = SharedPacing(False, clock=clock, wall_clock=clock)
        self.reads = SourceReads(self.pacing, clock=clock)
        self.policy = SourceRecovery(clock=clock, scheduler=self.reads)

    def read(self, op, key=None, site="crexi", **kwargs):
        return self.policy.scheduled(site, op, lambda: False, cache_key=key, **kwargs)

    def result(self, reader):
        with self.assertRaises(StopIteration) as done:
            next(reader)
        return done.exception.value

    def test_copy_per_listing_and_expiry(self):
        fetch = Mock(return_value={"address": "A", "spaces": [{"price": 12}]})
        key = detail_key(" https://crexi.com/a?unit=1 ")
        self.result(self.read(fetch, key))["spaces"].clear()
        self.assertEqual(len(self.result(self.read(fetch, key))["spaces"]), 1)
        fetch.assert_called_once()
        self.now += 6.25
        self.result(self.read(fetch, detail_key("https://crexi.com/a?unit=2")))
        self.now += 301
        self.result(self.read(fetch, key))
        self.assertEqual(fetch.call_count, 3)

    def test_list_and_detail_obey_same_site_minimum_start_gap(self):
        for site, gap in (("crexi", 6.25), ("commercialcafe", 6.25), ("commercialsearch", 6.25),
                          ("cityfeet", 7.5), ("cbre", 5), ("officespace", 2.5), ("loopnet", 15)):
            with self.subTest(site=site):
                self.now += 15
                self.result(self.read(lambda: {"status": "pass"}, site=site))
                fetch = Mock(return_value={"address": "A"})
                reader = self.read(fetch, detail_key("a"), site=site)
                self.assertEqual(next(reader).resume_at, self.now + gap)
                fetch.assert_not_called()
                self.now += gap
                self.assertEqual(self.result(reader)["address"], "A")
                fetch.assert_called_once()

    def test_only_successful_pages_cached(self):
        key = ("page", "city", 1)
        fetch = Mock(side_effect=[{"status":"fail"}, {"status":"pass", "candidates":[{"address":"A"}]}])
        self.result(self.read(fetch, key))
        self.now += 6.25
        self.result(self.read(fetch, key))["candidates"].clear()
        self.assertEqual(self.result(self.read(fetch, key))["candidates"][0]["address"], "A")
        self.assertEqual(fetch.call_count, 2)

    def test_busy_site_yields_and_other_site_runs(self):
        read = Mock(return_value={"address":"A"})
        with self.pacing.try_acquire("crexi", 0) as slot:
            self.assertTrue(slot.acquired)
            self.assertEqual(next(self.read(read)).attempt, 0)
            read.assert_not_called()
            self.result(self.read(read, site="cbre"))
        read.assert_called_once()

    def test_recovery_obeys_retry_after_and_disallows_optional_probes(self):
        read = Mock(side_effect=[{"http_status":429,"blocked":True,"retry_after":"80"}, {"address":"A"}])
        reader = self.read(read, detail_key("a"))
        self.assertEqual(next(reader).resume_at, 90)
        self.assertTrue(self.result(self.read(read, optional=True))["blocked"])
        self.now = 90
        self.assertEqual(self.result(reader)["address"], "A")
        self.assertEqual(read.call_count, 2)

    def test_body_denial_does_not_extend_cooldown_with_each_listing(self):
        fetch = Mock(return_value={"http_status":200,"blocked":True})
        for offset in (0, 1, 181):
            self.now += offset
            self.assertTrue(self.result(self.read(fetch, site="loopnet"))["blocked"])
        fetch.assert_called_once()
        with self.pacing.try_acquire("loopnet", 0) as slot:
            self.assertTrue(slot.acquired)

    def test_pending_ticket_waits_but_loaded_and_other_site_go_ahead(self):
        q = SourceQueue(self.policy, "crexi")
        q.defer({"listing_url":"a", "_queued":SimpleNamespace(resume=False)}, read_after=time.monotonic()+60)
        q.put({"source":"cbre", "listing_url":"b"})
        self.assertEqual(q.get(False)["listing_url"],"b")
        self.result(self.read(lambda: {"blocked":True,"http_status":401}))
        q.put({"listing_url":"c","_preloaded_detail":{"address":"A"}})
        self.assertEqual(q.get(False)["listing_url"],"c")
        with self.assertRaises(queue.Empty):
            q.get(False)
