"""Offline dispatch tests with no production requests."""
import threading
import time
import unittest
from contextlib import closing
from server.candidate_dispatch import parallel_batches
from server.source_recovery import Cooling


class DynamicDispatchTests(unittest.TestCase):
    def execute(self, sources, stream, **options):
        noop = lambda *a: None
        return parallel_batches(sources, 3, stream, lambda: False, noop,
                                lambda k, e: self.fail(e), noop, noop, **options)

    def test_second_and_third_pages_do_not_wait_for_slow_first_page(self):
        release = threading.Event()
        started = threading.Event()
        def stream(source, sessions):
            if source == "cbre":
                started.set()
                release.wait(4)
                yield [99]
            else:
                self.assertTrue(started.wait(1))
                for i in range(3):
                    yield [i]
        with closing(self.execute(["cbre", "crexi"], stream)) as reader:
            try:
                for i in range(3):
                    group, gate = next(reader)
                    self.assertEqual(group["crexi"], [i])
                self.assertTrue(gate.wait(1.2))
                self.assertFalse(release.is_set())
            finally:
                release.set()
            self.assertIn([99], [g.get("cbre") for g, _ in reader])

    def test_peer_is_bounded_and_new_page_does_not_repeat(self):
        release = threading.Event()
        def stream(source, sessions):
            if source == "loopnet":
                release.wait(4)
            yield [source]
        with closing(self.execute(["cityfeet","loopnet"],stream)) as reader:
            try:
                start = time.monotonic()
                group, _ = next(reader)
                self.assertEqual(group, {"cityfeet":["cityfeet"]})
                self.assertLess(time.monotonic()-start, 2)
            finally:
                release.set()
            self.assertEqual([b["loopnet"] for b,_ in reader if b.get("loopnet")], [["loopnet"]])

    def test_stalled_queue_does_not_block_a_different_source(self):
        allow = threading.Event()
        def stream(source, sessions):
            yield [source]
        with closing(self.execute(["cbre","crexi"],stream,
                can_read=lambda key: key=="crexi" or allow.is_set())) as reader:
            group, _ = next(reader)
            self.assertEqual(group, {"crexi":["crexi"]})
            allow.set()
            self.assertIn(["cbre"],[b.get("cbre") for b,_ in reader])

    def test_cooling_while_another_read_runs(self):
        release = threading.Event()
        def stream(source, sessions):
            if source == "cbre":
                release.wait(4)
            else:
                yield Cooling(source,time.monotonic()+0.1,"limit",1)
            yield [source]
        with closing(self.execute(["crexi","cbre"],stream)) as reader:
            try:
                group, _ = next(reader)
                self.assertEqual(group, {"crexi":["crexi"]})
            finally:
                release.set()

    def test_short_cooling_keeps_a_bounded_comparison_window(self):
        def stream(source, sessions):
            if source == "cbre":
                yield Cooling(source, time.monotonic()+0.62, "busy", 0)
            else:
                time.sleep(0.02)
            yield [source]
        with closing(self.execute(["crexi","cbre"],stream)) as reader:
            first, ready = next(reader)
            self.assertEqual(first, {"crexi":["crexi"]})
            self.assertFalse(ready.wait(0.45))
            for batch, _ in reader:
                if batch.get("cbre"):
                    self.assertTrue(ready.is_set())
                    return
            self.fail("No comparison page returned")
