"""Offline direction-search regression tests: no browser, model or production records."""
import unittest
from collections import deque
from contextlib import contextmanager
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from server.steps import streetview as sv


class DirectionSearchTests(unittest.TestCase):
    def setUp(self):
        self.primary = dict(status="suspect", screenshot="old", extra_shots=[],
                            detail=dict(conclusion="suspect", source_exteriors=True))
        self.enterContext(patch.object(sv, "_maps_cancelled", return_value=False))
        self.enterContext(patch.object(sv, "_maps_cooldown", return_value=None))
        self.enterContext(patch.object(sv, "_read_maps", return_value=["old"]))
        self.enterContext(patch.object(sv, "read_with_recovery", side_effect=lambda f: f()))
        self.assess = self.enterContext(patch.object(sv, "_assess_views", return_value=self.primary))
        self.sweep = self.enterContext(patch.object(sv, "_read_maps_sweep", return_value=["east", "west"]))

    def run_check(self, **kwargs):
        return sv.check_street_view("879 W 190th St, Gardena CA", tag="r3104", photos=["original"], **kwargs)

    def test_one_fallback_reassesses_all_candidates_with_unchanged_originals(self):
        passed = dict(status="pass", detail={})
        self.assess.side_effect = [self.primary, passed]
        self.assertIs(self.run_check(), passed)
        self.sweep.assert_called_once()
        args = self.assess.call_args.args
        self.assertEqual(args[1:], (["old", "east", "west"], ["original"]))
        self.assertEqual(passed["detail"]["google_direction_search"]["additional_views"], 2)

    def test_pass_fail_conflicts_model_failure_and_missing_originals_never_search(self):
        for change in (dict(status="pass"), dict(status="fail"), dict(blocked=True),
                       dict(maps_access={"kind": "challenge"}), dict(detail={}),
                       dict(detail=dict(conclusion="reject", source_exteriors=True)),
                       dict(detail=dict(conclusion="suspect", source_exteriors=False)),
                       dict(detail=dict(conclusion="suspect", source_exteriors=True, multi_building=True)),
                       dict(detail=dict(conclusion="suspect", source_exteriors=True, source_numbers=["999"])),
                       dict(detail=dict(conclusion="suspect", source_exteriors=True, visible_number="999"))):
            with self.subTest(change=change):
                self.assess.return_value = dict(self.primary, **change)
                self.run_check()
                self.sweep.assert_not_called()

    def test_prior_result_and_conflict_protection(self):
        self.run_check(prior_street=self.primary)
        self.sweep.assert_not_called()
        with patch.object(sv, "supplement_street", return_value=self.primary):
            self.run_check(conflict_check=lambda *a: True)
        self.sweep.assert_not_called()

    def test_cooldown_and_cancel_do_not_search(self):
        with patch.object(sv, "_maps_cooldown", return_value={"kind": "limited_view"}):
            self.run_check()
        with patch.object(sv, "_maps_cancelled", return_value=True):
            self.run_check()
        self.sweep.assert_not_called()

    def test_missing_originals_do_not_search(self):
        sv.check_street_view("879 W 190th St, Gardena CA", tag="r3104", photos=[])
        self.sweep.assert_not_called()

    def test_cancellation_after_sweep_never_submits_second_assessment(self):
        def cancelled_sweep(*args, **kwargs):
            sv._maps_cancelled.return_value = True
            return ["east"]
        self.sweep.side_effect = cancelled_sweep
        result = self.run_check()
        self.assertEqual(result["maps_access"]["kind"], "stopped")
        self.assertEqual(self.assess.call_count, 1)

    def test_empty_sweep_preserves_primary_and_access_failure_is_visible(self):
        self.sweep.return_value = []
        self.assertIs(self.run_check(), self.primary)
        self.sweep.assert_called_once()
        self.sweep.reset_mock()
        self.sweep.return_value = {"maps_access": {"kind": "challenge"}}
        self.assertEqual(self.run_check()["maps_access"]["kind"], "challenge")
        self.sweep.assert_called_once()

    def test_neighbor_search_runs_only_after_assessed_sweep_and_keeps_history(self):
        swept = dict(self.primary, screenshot="old", extra_shots=["east", "west"],
                     detail=dict(self.primary["detail"], reason="still uncertain"))
        passed = dict(status="pass", detail={})
        self.assess.side_effect = [self.primary, swept, passed]
        self.sweep.side_effect = [["east", "west"], ["left", "right"]]
        self.assertIs(self.run_check(), passed)
        calls = self.sweep.call_args_list
        self.assertEqual([c.kwargs["max_views"] for c in calls], [8, 6])
        self.assertEqual(calls[0].args[3], calls[1].args[3])
        self.assertEqual(self.assess.call_args.args[1:],
                         (["old", "east", "west", "left", "right"], ["original"]))
        history = passed["detail"]["google_direction_search"]
        self.assertEqual(history["additional_views"], 4)
        self.assertEqual([r["mode"] for r in history["rounds"]], [8, 6])
        self.assertEqual(history["rounds"][1]["previous_message"], "still uncertain")

    def test_neighbor_search_rechecks_conflicts_failures_and_stopping(self):
        for change in (dict(status="pass"), dict(status="fail"), dict(blocked=True),
                       dict(maps_access={"kind": "limited_view"}), dict(detail={}),
                       dict(detail=dict(conclusion="suspect", source_exteriors=True, source_numbers=["999"])),
                       dict(detail=dict(conclusion="suspect", source_exteriors=True, visible_number="999")),
                       dict(detail=dict(conclusion="suspect", source_exteriors=True, multi_building=True))):
            with self.subTest(change=change):
                self.sweep.reset_mock()
                self.assess.side_effect = [self.primary, dict(self.primary, **change)]
                self.run_check()
                self.sweep.assert_called_once()
                self.assertEqual(self.sweep.call_args.kwargs["max_views"], 8)

    def test_budget_expired_after_sweep_assessment_prevents_neighbors(self):
        clock = [100]
        def assess(*args, **kwargs):
            if self.assess.call_count == 2:
                clock[0] += sv._MAPS_STAGE_SECONDS
            return dict(self.primary, detail=dict(self.primary["detail"]))
        self.assess.side_effect = assess
        with patch.object(sv.time, "monotonic", side_effect=lambda: clock[0]):
            self.run_check()
        self.sweep.assert_called_once()

    def test_stop_during_second_assessment_prevents_neighbor_capture(self):
        def assess(*args, **kwargs):
            if self.assess.call_count == 2:
                sv._maps_cancelled.return_value = True
            return dict(self.primary, detail=dict(self.primary["detail"]))
        self.assess.side_effect = assess
        self.run_check()
        self.sweep.assert_called_once()


class SweepCaptureTests(unittest.TestCase):
    def test_neighbor_mode_captures_three_headings_at_each_new_panorama(self):
        page, cameras = Mock(), []

        def navigate(page, url, **kwargs):
            q = parse_qs(urlsplit(url).query)
            lat, lon = map(float, q["viewpoint"][0].split(","))
            pano, heading = q["pano"][0], int(q["heading"][0])
            cameras.append((pano, heading))
            page.url = f"/@{lat},{lon},3a,90y,{heading}h,96t/data=!1s{pano}!2e0!6s"

        with patch.multiple(sv, _open_address_view=Mock(return_value=(35, -118, 0, "front", (35.001, -118))),
                            _google_throttle=Mock(), _goto_retry=navigate,
                            stop_requested=lambda: False, _google_blocked=lambda p: False,
                            _google_limited=lambda p: False, shot=lambda p, tag: tag,
                            _capture_checkpoint=Mock(), _crop_clean=lambda p: p,
                            _usable_street_image=lambda p: True), \
                patch.object(sv, "_neighbor_view", side_effect=[(35, -118.0002, 20, "left"),
                                                               (35, -117.9998, 340, "right")]) as neighbor:
            shots = sv._capture_street_views(page, "address", "r3104", max_views=6)
        self.assertEqual(cameras, [("left", 20), ("left", 345), ("left", 55),
                                   ("right", 340), ("right", 305), ("right", 15)])
        self.assertEqual(len(shots), 6)
        self.assertEqual([c.args[-1] for c in neighbor.call_args_list], [-1, 1])

    def test_neighbor_mode_never_falls_back_to_original_panorama(self):
        with patch.multiple(sv, _open_address_view=Mock(return_value=(35, -118, 0, "front", (35.001, -118))),
                            _neighbor_view=Mock(return_value=None), stop_requested=lambda: False,
                            _google_blocked=lambda p: False), patch.object(sv, "shot") as shot, \
                patch.object(sv, "_goto_retry") as navigate:
            self.assertEqual(sv._capture_street_views(Mock(), "address", "r3104", max_views=6), [])
        shot.assert_not_called()
        navigate.assert_not_called()

    def test_eight_headings_wrap_at_north_without_moving_panorama(self):
        page, headings = Mock(), []

        def navigate(page, url, **kwargs):
            q = parse_qs(urlsplit(url).query)
            self.assertEqual(q["pano"], ["same_pano"])
            self.assertEqual(q["fov"], ["90"])
            self.assertEqual(q["pitch"], ["12"])
            self.assertEqual(q["viewpoint"], ["35,-118"])
            h = int(q["heading"][0])
            headings.append(h)
            page.url = f"/@35,-118,3a,90y,{h}h,96t/data=!1ssame_pano!2e0!6s"

        with patch.multiple(sv, _open_address_view=Mock(return_value=(35, -118, 333, "same_pano")),
                            _google_throttle=Mock(), _goto_retry=navigate,
                            stop_requested=lambda: False, _google_blocked=lambda p: False,
                            _google_limited=lambda p: False, shot=lambda p, tag: tag,
                            _capture_checkpoint=Mock(), _crop_clean=lambda p: p,
                            _usable_street_image=lambda p: True), patch.object(sv, "_side_view") as side:
            shots = sv._capture_street_views(page, "address", "r3104", max_views=8)
        self.assertEqual(headings, [153, 63, 243, 18, 108, 198, 288, 333])
        self.assertEqual(len(set(shots)), 8)
        side.assert_not_called()

    def test_budget_rechecked_after_queueing(self):
        @contextmanager
        def slot(*a, **kwargs):
            self.assertIn("until", kwargs)
            yield None

        with patch.object(sv, "_maps_slot", slot), patch.object(sv, "_maps_cancelled", return_value=False), \
                patch.object(sv.time, "monotonic", return_value=100), \
                patch.object(sv, "_execute_maps_capture", return_value=[]) as capture:
            sv._read_maps_sweep("address", "r", [], 120)
            capture.assert_not_called()
            sv._read_maps_sweep("address", "r", [], 160)
            self.assertEqual(capture.call_args.kwargs["timeout"], 60)
            self.assertEqual(capture.call_args.kwargs["max_views"], 8)
            sv._read_maps_sweep("address", "r", [], 145, max_views=6)
            self.assertEqual(capture.call_args.kwargs["timeout"], 45)
            self.assertEqual(capture.call_args.kwargs["max_views"], 6)

    def test_external_deadline_stops_waiting_without_acquiring_browser(self):
        with patch.object(sv, "_MAPS_WAITERS", deque()), \
                patch.object(sv, "_MAPS_ACTIVE", True), \
                patch.object(sv, "_MAPS_CAPTURE_LOCK") as lock, \
                patch.object(sv, "_maps_cancelled", return_value=False), \
                patch.object(sv, "_maps_cooldown", return_value=None), \
                patch.object(sv.time, "monotonic", return_value=100):
            with sv._maps_slot("address", until=99) as pause:
                self.assertEqual(pause["kind"], "busy")
            lock.acquire.assert_not_called()
            self.assertFalse(sv._MAPS_WAITERS)

    def test_sweep_has_no_second_page_retry(self):
        with patch.object(sv, "_maps_cooldown", return_value=None), \
                patch.object(sv, "stop_requested", return_value=False), \
                patch.object(sv, "new_maps_page", return_value=Mock()) as opened, \
                patch.object(sv, "close_maps_page"), \
                patch.object(sv, "_google_blocked", return_value=False), \
                patch.object(sv, "_google_limited", return_value=False), \
                patch.object(sv, "_capture_street_views", return_value=[]) as capture:
            self.assertEqual(sv._read_maps_serial("address", "r", [], max_views=8), [])
            opened.assert_called_once()
            self.assertEqual(capture.call_args.kwargs["max_views"], 8)
