import unittest
from scripts.collection_shift import parse_args, run


class ShiftTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.active = False
        self.starts = []
        self.stops = []
        self.passed = 7
        self.manual = False

    def sleep(self, seconds):
        self.now += seconds

    def start(self, params):
        self.deadline = params['stop_at']
        self.active = True
        self.starts.append((self.now, params["target"], params["cities"][0]))
        return "owned"

    def status(self):
        if self.manual:
            self.active = False
        elif self.now >= self.deadline:
            self.stops.append(self.now)
            self.active = False
        return dict(task_running=self.active, task_id="owned")

    def result(self, tid):
        return dict(approved=self.passed, processed=20, stopped=True, deadline_stopped=not self.manual, city_name="B", city_index=2)

    def simulate(self, end, first_end=None):
        run(self, dict(target=500, cities=["A", "B", "C"]), end,
            first_end=first_end, now=lambda: self.now, sleep=self.sleep, log=lambda *a, **k: None)

    def test_resume_keeps_first_deadline(self):
        self.now = 3555
        self.simulate(33005, first_end=7200)
        self.assertEqual(self.starts, [(3555, 500, "A"), (9000, 493, "B"), (18000, 486, "C")])
        self.assertEqual(self.stops, [7200, 16200, 33005])

    def test_reload_during_break_keeps_elapsed_rest(self):
        self.now = 8000
        self.simulate(33005, first_end=7200)
        self.assertEqual(self.starts, [(9000, 500, "A"), (18000, 493, "B")])
        self.assertEqual(self.stops, [16200, 33005])

    def test_first_deadline_cannot_extend_cutoff(self):
        self.simulate(3600, first_end=7200)
        self.assertEqual(self.stops, [3600])

    def test_cli_timezone_and_legacy_form(self):
        from contextlib import redirect_stderr
        from io import StringIO
        legacy = ["plan.json", "--until", "2026-12-23T08:00:00+08:00"]
        self.assertIsNone(parse_args(legacy).first_end)
        resumed = parse_args(legacy + ["--first-end", "2026-12-22T16:00:00+00:00"])
        self.assertEqual(resumed.until.timestamp() - resumed.first_end.timestamp(), 8 * 3600)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            parse_args(legacy + ["--first-end", "2026-12-22T16:00:00"])

    def test_two_shifts_then_cutoff(self):
        self.simulate(33005)
        self.assertEqual(self.starts, [(0,500,"A"), (9000,493,"B"), (18000,486,"C")])
        self.assertEqual(self.stops, [7200,16200,33005])

    def test_cutoff_during_break(self):
        self.simulate(8000)
        self.assertEqual(self.stops, [7200])
        self.assertEqual(self.now, 8000)

    def test_manual_stop_not_restarted(self):
        self.manual = True
        self.simulate(33000)
        self.assertEqual(len(self.starts), 1)
        self.assertFalse(self.stops)

    def test_no_restart_after_target(self):
        self.passed = 500
        self.simulate(33000)
        self.assertEqual(len(self.starts), 1)

    def test_no_start_after_deadline(self):
        self.simulate(-1)
        self.assertFalse(self.starts)

class DeadlineTests(unittest.TestCase):
    def test_server_arms_deadline_and_respects_manual_stop(self):
        import tests
        import run
        from unittest.mock import patch, Mock
        for manual in [False, True]:
            task = Mock(done=False, stopped=manual, deadline_stopped=False)
            with patch.dict(run.RUNNERS, {"own":task}):
                run._scheduled_stop("own", 0)
                self.assertEqual(task.deadline_stopped, not manual)
                self.assertEqual(task.stop.call_count, int(not manual))

    def test_response_lost_recovers_only_matching_schedule(self):
        import httpx
        from unittest.mock import Mock
        from scripts.collection_shift import LocalService
        api = Mock()
        api.get.return_value.raise_for_status.return_value.json.return_value = {"running":False}
        api.post.side_effect = httpx.ReadTimeout("read")
        service = LocalService(api)
        service.status = Mock(side_effect=[dict(task_running=False),
            dict(task_running=True,schedule_id="s",task_id="owned")])
        self.assertEqual(service.start({"schedule_id":"s"}), "owned")
        api.post.assert_called_once()

    def test_late_manual_stop_does_not_resume(self):
        sim = ShiftTests()
        sim.setUp()
        old = sim.sleep
        def sleep(seconds):
            old(seconds)
            if sim.now >= 7200:
                sim.manual = True
        sim.sleep = sleep
        sim.simulate(33000)
        self.assertEqual(len(sim.starts), 1)
        self.assertFalse(sim.stops)

    def test_limited_sources_not_reopened_within_window(self):
        sim = ShiftTests()
        sim.setUp()
        sim.status = lambda: {"task_running":False}
        sim.result = lambda tid: dict(approved=0, processed=2, stopped=False, deadline_stopped=False,
                                      city_name="A",city_index=1,pause_reason="limited")
        sim.simulate(33000)
        self.assertEqual([v[0] for v in sim.starts], [0,9000,18000])
