"""离线检查冷却移交的原子性、到期时间与同楼证据。"""
import queue
import threading
import unittest
from unittest.mock import Mock, patch

import tests
from server.listing_quality import Observations
from server.source_queue import SourceQueue
from server.source_recovery import Cooling


class ParkCoolingTests(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch("server.source_queue.time.monotonic", return_value=100))
        self.policy = Mock()
        self.policy.peek.return_value = None
        self.policy.read_busy.return_value = False
        self.q = SourceQueue(self.policy, "loopnet", track=True)
        self.cards = [dict(source="loopnet", listing_url=f"saved/{i}", _read_state={"attempts": 1})
                      for i in range(5)]
        self.q.defer(self.cards[0], read_after=460)
        for card in self.cards[1:]:
            self.q.put(card)

    def park(self):
        return self.q.park_cooling({"loopnet"}, {"cbre"})

    def test_five_candidates_keep_absolute_deadline_and_order(self):
        self.assertFalse(self.q.park_cooling({"loopnet", "cbre"}, {"cbre"}))
        self.assertFalse(self.q.park_cooling({"loopnet"}, {"loopnet"}))
        parked = self.park()
        self.assertTrue(self.q.empty())
        self.assertFalse(self.park())
        next_queue = SourceQueue(self.policy, "loopnet")
        self.clock.return_value = 459
        for card, after in parked:
            next_queue.defer(card, read_after=after)
        with self.assertRaises(queue.Empty):
            next_queue.get(False)
        self.clock.return_value = 460
        self.assertEqual([next_queue.get(False) for _ in range(5)], self.cards)
        self.assertTrue(next_queue.empty())

    def test_active_worker_and_local_work_block_handoff(self):
        self.q.put(dict(source="cbre", detail_loaded=True))
        self.assertFalse(self.park())
        claims = self.q.claims(lambda: False, threading.Event())
        self.assertEqual(next(claims)["source"], "cbre")
        self.assertFalse(self.park())
        claims.close()
        self.assertEqual(len(self.park()), 5)

    def test_short_delay_stays_local_and_server_pause_still_applies(self):
        self.clock.return_value = 455
        self.assertFalse(self.park())
        self.policy.peek.return_value = Cooling("loopnet", 520, "HTTP 403", 2)
        self.assertEqual(len(self.park()), 5)

    def test_only_original_building_evidence_survives(self):
        obs = Observations()
        a = "123 Main St, Birmingham, AL 35203"
        b = "123 Main St, Mobile, AL 36602"
        for address in [a, b]:
            obs.observe(dict(address=address + ", Suite 100"), "cbre")
        self.assertEqual(len(obs.cards), 2)
        obs.retain_buildings([a])
        self.assertEqual(len(obs.matches(a + ", Suite 100", "loopnet")), 1)
        self.assertFalse(obs.matches(b + ", Suite 100", "loopnet"))
