import unittest
from contextlib import ExitStack
from server.candidate_dispatch import serial_batches, parallel_batches, Round
from server.source_recovery import Cooling


class CoolingDispatchTests(unittest.TestCase):
    def test_healthy_source_advances_multiple_rounds_during_long_or_repeated_short_wait(self):
        for parallel in (False, True):
            for repeated in (False, True):
                with self.subTest(parallel=parallel, repeated=repeated):
                    now = [100.0]
                    def clock():
                        return now[0]
                    def pause(seconds):
                        now[0] += seconds
                    def stream(source, sessions):
                        if source == "loopnet":
                            for _ in range(40):
                                yield Cooling(source, clock() + (.2 if repeated else 600), "busy", 0)
                        else:
                            for i in range(3):
                                yield [{"address": str(i)}]
                    noop = lambda *a: None
                    cancelled = lambda: False
                    with ExitStack() as sessions:
                        if parallel:
                            reader = parallel_batches(["loopnet", "cityfeet"], 2, stream, cancelled,
                                noop, noop, noop, noop, clock=clock, pause=pause)
                        else:
                            reader = serial_batches(["loopnet", "cityfeet"], stream, sessions,
                                cancelled, noop, noop, clock=clock, pause=pause)
                        try:
                            healthy = []
                            for _ in range(20):
                                group, gate = next(reader)
                                if group.get("cityfeet"):
                                    healthy.append(group["cityfeet"])
                                    # Parallel callback may still be completing on its own thread.
                                    if len(healthy) >= 2:
                                        self.assertTrue(gate.wait(.5))
                                if len(healthy) == 3:
                                    break
                            self.assertEqual(len(healthy), 3)
                            self.assertLess(clock() - 100, 2)
                        finally:
                            reader.close()

    def test_one_round_has_one_grace_period_and_consistent_callback_decisions(self):
        now = [10.0]
        gate = Round(1)
        clock = lambda: now[0]
        first = Cooling("cbre", 10.2, "busy", 0)
        self.assertTrue(gate.holds(first, clock))
        now[0] = 11.1
        self.assertTrue(gate.holds(first, clock))
        self.assertFalse(gate.holds(Cooling("cbre", 11.3, "busy", 0), clock))
