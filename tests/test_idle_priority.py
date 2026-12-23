"""只用内存中的模拟页面验证读取顺序、冷却与恢复。"""
import time
import unittest
from contextlib import ExitStack, closing

from server.candidate_dispatch import parallel_batches, serial_batches
from server.source_recovery import Cooling


class IdlePriorityTests(unittest.TestCase):
    def collect(self, parallel, pages):
        calls = []
        now = [0.0]

        def stream(key, _sessions):
            for result in pages[key]:
                calls.append((key, now[0]))
                yield result

        def pause(seconds):
            now[0] += seconds
            self.assertLessEqual(now[0], 6)

        noop = lambda *args: None
        errors = []
        args = (lambda: False, noop, lambda *e: errors.append(e))
        options = dict(clock=lambda: now[0], pause=pause)
        with ExitStack() as sessions:
            if parallel:
                batches = parallel_batches(list(pages), 1, stream, *args, noop, noop, **options)
            else:
                batches = serial_batches(list(pages), stream, sessions, *args, **options)
            list(batches)
        self.assertEqual(errors, [])
        return calls

    def test_three_empty_pages_yield_one_turn_then_recover(self):
        for parallel in (False, True):
            with self.subTest(parallel=parallel):
                events = self.collect(parallel, {"a": [[], [], [], [1], [2]], "b": [[1]] * 6})
                self.assertEqual("".join(k for k, _ in events), "abababbabab")
                self.assertTrue(all(t == 0 for _, t in events))

    def test_continual_empties_do_not_starve(self):
        for parallel in (False, True):
            events = self.collect(parallel, {"a": [[]] * 7, "b": [[1]] * 15})
            order = "".join(k for k, _ in events)
            self.assertEqual(order.count("a"), 7)
            self.assertNotIn("bbb", order[:order.rindex("a")])

    def test_cooling_does_not_delay_only_eligible_source(self):
        for parallel in (False, True):
            events = self.collect(parallel, {
                "a": [[], [], [], [], [1]],
                "b": [[1], [2], Cooling("b", 5, "busy", 0), [3]],
            })
            self.assertEqual([t for k, t in events if k == "a"], [0] * 5)
            self.assertEqual(events[-1], ("b", 5))

    def test_all_low_priority_sources_keep_rotating(self):
        for parallel in (False, True):
            events = self.collect(parallel, {"a": [[]] * 6, "b": [[]] * 6})
            self.assertEqual("".join(k for k, _ in events), "ab" * 6)

    def test_queued_partner_joins_same_batch_after_slot_frees(self):
        def stream(key, _sessions):
            if key == "cityfeet":
                time.sleep(0.04)
            yield [key]

        noop = lambda *args: None
        sources = ["loopnet", "crexi", "cityfeet"]
        with closing(parallel_batches(sources, 2, stream, lambda: False, noop,
                                      lambda key, err: self.fail(err), noop, noop)) as reader:
            groups = [group for group, _ in reader if group.get("loopnet")]
        self.assertEqual(groups, [{"loopnet": ["loopnet"], "cityfeet": ["cityfeet"]}])

    def test_queued_signal_without_cooling_keeps_comparison_window(self):
        def stream(key, _sessions):
            yield [key]

        noop = lambda *args: None
        with closing(parallel_batches(["a", "b"], 1, stream, lambda: False, noop,
                                      lambda key, err: self.fail(err), noop, noop)) as reader:
            first, gate = next(reader)
            self.assertEqual(first, {"a": ["a"]})
            self.assertFalse(gate.is_set())
            second, _ = next(reader)
            self.assertEqual(second, {"b": ["b"]})
            self.assertTrue(gate.is_set())
