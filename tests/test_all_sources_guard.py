"""离线验证城市切换只在所有已选来源终止恢复时暂停。"""
import unittest
from unittest.mock import patch

import tests
from server import pipeline
from server.source_recovery import SourceRecovery


class AllSourcesGuardTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(pipeline.browser, "close_current"))
        self.runner = pipeline.TaskRunner("offline-state", dict(
            scope="state", state="CA", cities=["San Diego", "Long Beach", "Anaheim", "Irvine"],
            source="CBRE, crexi,cbre,unknown", target=25))
        self.policy = self.runner._source_recovery = SourceRecovery(delays=())

    def exhaust(self, key, code):
        result = {"blocked": True, "http_status": code}
        with self.assertRaises(StopIteration):
            next(self.policy.read(key, lambda: result))
        self.assertIsNotNone(self.policy.failure(key))

    def test_partial_then_all_exhausted_preserves_unfinished_cities_and_counts(self):
        def run_city(city, state, remaining):
            if city == "San Diego":
                self.exhaust("cbre", 403)
                return 5
            self.exhaust("crexi", 429)
            self.runner._incomplete_cities.append(city)
            return 2

        with patch.object(self.runner, "_run_city", side_effect=run_city) as run:
            self.runner.run()
        self.assertEqual([c.args for c in run.call_args_list],
                         [("San Diego", "CA", 25), ("Long Beach", "CA", 20)])
        self.assertEqual((self.runner.city_index, self.runner.city_name, self.runner.approved),
                         (2, "Long Beach", 7))
        self.assertEqual(self.runner.remaining_cities, ["Long Beach", "Anaheim", "Irvine"])
        self.assertTrue(self.runner.pause_reason)
        self.assertTrue(self.runner.done)
        self.assertFalse(self.runner.stopped)
        self.assertIsNotNone(self.policy.failure("crexi"))
        final = self.runner.history[-2]
        self.assertEqual(final["level"], "warn")
        self.assertIn("未开始 2 个", final["message"])
        self.assertNotIn("已遍历", final["message"])

    def test_temporary_cooldown_is_not_a_terminal_failure(self):
        self.runner._source_recovery = SourceRecovery(delays=(60,))
        policy = self.runner._source_recovery
        for key in ("cbre", "crexi"):
            reader = policy.read(key, lambda: {"http_status": 403, "blocked": True})
            next(reader)
            reader.close()
            self.assertIsNotNone(policy.peek(key))
        with patch.object(self.runner, "_run_city", return_value=0) as run:
            self.runner.run()
        self.assertEqual(run.call_count, 4)
        self.assertFalse(self.runner.pause_reason)

    def test_single_source_terminal_verification_never_enters_next_city(self):
        self.runner.params["source"] = "cbre"
        with self.assertRaises(StopIteration):
            next(self.policy.read("cbre", lambda: {"requires_verification": True, "blocked": True}))
        with patch.object(self.runner, "_run_city") as run:
            self.runner.run()
        run.assert_not_called()
        self.assertEqual(self.runner.city_index, 0)
        self.assertEqual(self.runner.remaining_cities, self.runner.params["cities"])

    def test_target_and_user_stop_take_priority_over_pause(self):
        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                runner = pipeline.TaskRunner("offline-end", self.runner.params)
                self.policy = runner._source_recovery = SourceRecovery(delays=())

                def finish(*args):
                    self.exhaust("cbre", 403)
                    self.exhaust("crexi", 429)
                    runner.stopped = stopped
                    return 1 if stopped else 25

                with patch.object(runner, "_run_city", side_effect=finish) as run:
                    runner.run()
                run.assert_called_once()
                self.assertFalse(runner.pause_reason)
                self.assertIn("手动终止" if stopped else "目标达成", runner.history[-2]["message"])
