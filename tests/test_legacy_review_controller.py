"""Offline tests for journaled operator submission; no production APIs/DB."""
import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError


class LegacyReviewControllerTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "data/legacy-review-20261223/review_batch.py"
        spec = importlib.util.spec_from_file_location("legacy_controller_test", path)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.out = Path(self.temp)
        self.module.OUT = self.out
        self.module.request = Mock()
        self.module.quota_snapshot = Mock(return_value={"smarty_local_attempts": 0})
        self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError("HTTP forbidden")))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network forbidden")))
        self.enterContext(patch("sqlite3.connect", side_effect=AssertionError("database forbidden")))
        self.items = [{"id": rid, "conclusion": "待核查", "created_at": "old", "revision": f"v{rid}",
                       "source": "loopnet"}
                      for rid in range(1, 427)]
        self.save("inventory.json", {"items": self.items})
        self.first = {"id": 1, "expected_created_at": "old", "expected_revision": "v1",
                      "budget": [0, 5000], "phase": "listing", "eligible": True}

    def save(self, name, value):
        (self.out / name).write_text(json.dumps(value), encoding="utf-8")

    def invoke(self, action, *extra):
        with patch("sys.argv", ["review_batch.py", action, "--tag", "pilot1", *extra]), contextlib.redirect_stdout(io.StringIO()):
            self.module.main()

    def plan(self):
        self.save("plan-pilot1.json", {"budget": [0, 5000], "ready": [self.first]})

    def test_preview_incomplete_scope_is_not_saved(self):
        self.module.request.return_value = {"items": [self.first]}
        with self.assertRaisesRegex(RuntimeError, "scope"):
            self.invoke("plan")
        self.assertFalse((self.out / "plan-pilot1.json").exists())

    def test_changed_record_is_skipped_without_advancing_confirmation(self):
        response = [{"id": rid, "eligible": False, "reason": "not eligible"} for rid in range(1, 427)]
        response[0] = {**self.first, "expected_revision": "new"}
        self.module.request.return_value = {"items": response}
        self.invoke("plan")
        result = json.loads((self.out / "plan-pilot1.json").read_text(encoding="utf-8"))
        self.assertEqual(result["ready"], [])
        self.assertEqual(len(result["skipped"]), 426)

    def test_busy_task_never_writes_submission_intent_or_posts(self):
        self.plan()
        self.module.request.return_value = {"task_running": True}
        with self.assertRaisesRegex(RuntimeError, "running"):
            self.invoke("start", "--limit", "6")
        self.module.request.assert_called_once_with("/api/status")
        self.assertFalse((self.out / "sent-pilot1.json").exists())

    def test_edited_plan_cannot_expand_identity(self):
        self.first["expected_revision"] = "new"
        self.plan()
        with self.assertRaisesRegex(RuntimeError, "authorization"):
            self.invoke("start", "--limit", "6")
        self.module.request.assert_not_called()

    def test_uncertain_post_never_replays(self):
        self.plan()
        self.module.request.side_effect = [{"task_running": False}, TimeoutError("response unknown")]
        with self.assertRaises(TimeoutError):
            self.invoke("start", "--limit", "6")
        self.assertTrue((self.out / "sent-pilot1.json").exists())
        self.assertFalse((self.out / "submission-pilot1.json").exists())
        self.module.request.side_effect = None
        self.module.request.return_value = {"task_running": False}
        self.module.request.reset_mock()
        with self.assertRaises(FileExistsError):
            self.invoke("start", "--limit", "6")
        self.module.request.assert_called_once_with("/api/status")
        with self.assertRaisesRegex(RuntimeError, "Unresolved"):
            self.invoke("plan")

    def test_success_persists_exact_budget_and_acknowledgment(self):
        self.plan()
        self.module.request.side_effect = [{"task_running": False}, {"task_id": "pilot", "accepted": [1], "skipped": []}]
        self.invoke("start", "--limit", "6")
        route, body = self.module.request.call_args.args
        self.assertEqual(route, "/api/legacy-reviews")
        self.assertEqual((body["price_min"], body["price_max"]), (0, 5000))
        self.assertEqual([item["id"] for item in body["items"]], [1])
        self.assertTrue((self.out / "submission-pilot1.json").exists())

    def test_server_error_remains_uncertain_and_cannot_replay(self):
        self.plan()
        error = HTTPError("http://127.0.0.1:8000/api/legacy-reviews", 500, "failed", {}, io.BytesIO(b"internal error"))
        self.module.request.side_effect = [{"task_running": False}, error]
        with self.assertRaises(HTTPError):
            self.invoke("start", "--limit", "6")
        self.assertTrue((self.out / "http-error-pilot1.json").exists())
        self.assertFalse((self.out / "submission-pilot1.json").exists())
        with self.assertRaisesRegex(RuntimeError, "Unresolved"):
            self.invoke("plan")

    def test_prelaunch_conflict_is_a_definitive_rejection(self):
        self.plan()
        error = HTTPError("http://127.0.0.1:8000/api/legacy-reviews", 409, "busy", {}, io.BytesIO(b"busy"))
        self.module.request.side_effect = [{"task_running": False}, error]
        with self.assertRaises(HTTPError):
            self.invoke("start", "--limit", "6")
        result = json.loads((self.out / "submission-pilot1.json").read_text(encoding="utf-8"))
        self.assertEqual(result["accepted"], [])
        self.assertTrue(result["definitive_rejection"])

    def mixed_plan(self):
        sources = ["commercialsearch", "loopnet", "commercialsearch", "crexi", "cbre", "crexi"]
        for row, source in zip(self.items, sources):
            row["source"] = source
        self.save("inventory.json", {"items": self.items})
        ready = [{**self.first, "id": rid, "expected_revision": f"v{rid}",
                  "source": "not-trusted-preview-source"} for rid in range(1, 7)]
        self.save("plan-pilot1.json", dict(budget=[0, 5000], ready=ready,
                                          skipped=[dict(id=7, reason="already ineligible")]))
        return ready

    def test_sources_filter_inventory_before_limit_and_audit_without_rewriting_plan(self):
        ready = self.mixed_plan()
        original_plan = (self.out / "plan-pilot1.json").read_bytes()
        def request(route, body=None):
            if route == "/api/status":
                return {"task_running": False}
            sent = json.loads((self.out / "sent-pilot1.json").read_text(encoding="utf-8"))
            self.assertEqual(sent["ids"], [2, 4])  # Intention precedes POST.
            self.assertEqual(body, {"items": [ready[1], ready[3]], "price_min": 0, "price_max": 5000})
            return dict(task_id="filtered", accepted=[2, 4], skipped=[])
        self.module.request.side_effect = request
        self.invoke("start", "--limit", "2", "--sources", "crexi,loopnet")
        sent = json.loads((self.out / "sent-pilot1.json").read_text(encoding="utf-8"))
        self.assertEqual(sent["requested_sources"], ["crexi", "loopnet"])
        self.assertEqual(sent["selected_sources"], ["loopnet", "crexi"])
        self.assertEqual(sent["deferred_sources"], ["commercialsearch", "cbre"])
        self.assertEqual(sent["source_deferred_ids"], [1, 3, 5])
        self.assertEqual(sent["limit_deferred_ids"], [6])
        self.assertNotIn("skipped", sent)
        self.assertEqual((self.out / "plan-pilot1.json").read_bytes(), original_plan)

    def test_no_sources_flag_keeps_original_slice_and_intent_shape(self):
        self.mixed_plan()
        self.module.request.side_effect = [{"task_running": False}, {"accepted": [1, 2]}]
        self.invoke("start", "--limit", "2")
        self.assertEqual([item["id"] for item in self.module.request.call_args.args[1]["items"]], [1, 2])
        sent = json.loads((self.out / "sent-pilot1.json").read_text(encoding="utf-8"))
        self.assertEqual(set(sent), {"at", "ids", "budget", "quota_before"})

    def test_sources_are_strictly_limited_to_seven_known_names(self):
        expected = {"loopnet", "crexi", "commercialcafe", "commercialsearch", "cityfeet", "officespace", "cbre"}
        self.assertEqual(set(self.module.SOURCES), expected)
        for source in expected:
            self.assertEqual(self.module.parse_sources(source), [source])
        self.assertEqual(self.module.parse_sources(" crexi,loopnet,crexi "), ["crexi", "loopnet"])
        for value in ("", " ", ",", "crexi,", ",crexi", "crexi,,loopnet", "CREXI", "loopnet,unknown"):
            with self.subTest(value=value), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
                self.invoke("start", "--limit", "2", "--sources", value)
            self.assertEqual(ctx.exception.code, 2)
        self.module.request.assert_not_called()
        self.module.quota_snapshot.assert_not_called()

    def test_sources_flag_cannot_narrow_plan_or_report(self):
        for action in ("plan", "report"):
            with self.subTest(action=action), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.invoke(action, "--sources", "crexi")
        self.module.request.assert_not_called()

    def test_empty_source_selection_fails_before_status_quota_intent_or_post(self):
        self.mixed_plan()
        original_plan = (self.out / "plan-pilot1.json").read_bytes()
        with self.assertRaisesRegex(RuntimeError, "Empty"):
            self.invoke("start", "--limit", "2", "--sources", "officespace")
        self.module.request.assert_not_called()
        self.module.quota_snapshot.assert_not_called()
        self.assertFalse((self.out / "sent-pilot1.json").exists())
        self.assertEqual((self.out / "plan-pilot1.json").read_bytes(), original_plan)

    def test_filtered_selected_identity_budget_and_listing_guards_still_fail_closed(self):
        for field, value in (("expected_revision", "tampered"), ("expected_created_at", "new"),
                             ("budget", [0, 6000]), ("phase", "step4")):
            with self.subTest(field=field):
                self.mixed_plan()
                plan = json.loads((self.out / "plan-pilot1.json").read_text(encoding="utf-8"))
                plan["ready"][1][field] = value
                self.save("plan-pilot1.json", plan)
                with self.assertRaisesRegex(RuntimeError, "authorization"):
                    self.invoke("start", "--limit", "1", "--sources", "loopnet")
        self.module.request.assert_not_called()

    def test_preview_order_validation_is_preserved_for_complete_scope(self):
        response = [{"id": rid, "eligible": False} for rid in range(1, 427)]
        response[0], response[1] = response[1], response[0]
        self.module.request.return_value = {"items": response}
        with self.assertRaisesRegex(RuntimeError, "reordered"):
            self.invoke("plan")
        self.assertFalse((self.out / "plan-pilot1.json").exists())

    def test_filtered_unknown_inventory_identity_or_source_is_not_silently_dropped(self):
        for key, value in (("id", 9999), ("source", "unknown")):
            with self.subTest(key=key):
                self.mixed_plan()
                self.items[0][key] = value
                self.save("inventory.json", {"items": self.items})
                with self.assertRaisesRegex(RuntimeError, "scope|source"):
                    self.invoke("start", "--limit", "1", "--sources", "crexi")
                self.items[0]["id"] = 1
                self.items[0]["source"] = "commercialsearch"
        self.module.request.assert_not_called()

    def test_filtered_uncertain_post_keeps_audit_and_never_replays(self):
        self.mixed_plan()
        self.module.request.side_effect = [{"task_running": False}, TimeoutError("unknown")]
        with self.assertRaises(TimeoutError):
            self.invoke("start", "--limit", "1", "--sources", "crexi")
        sent = json.loads((self.out / "sent-pilot1.json").read_text(encoding="utf-8"))
        self.assertEqual(sent["ids"], [4])
        self.assertEqual(sent["requested_sources"], ["crexi"])
        self.module.request.reset_mock()
        self.module.request.side_effect = None
        self.module.request.return_value = {"task_running": False}
        with self.assertRaises(FileExistsError):
            self.invoke("start", "--limit", "1", "--sources", "loopnet")
        self.module.request.assert_called_once_with("/api/status")
        self.assertEqual(json.loads((self.out / "sent-pilot1.json").read_text(encoding="utf-8")), sent)
        self.assertFalse((self.out / "submission-pilot1.json").exists())

    def test_complete_preview_still_excludes_previously_accepted_ids_before_source_selection(self):
        self.items[1]["source"] = "crexi"
        self.save("inventory.json", {"items": self.items})
        self.save("submission-earlier.json", {"accepted": [1]})
        response = [{"id": rid, "eligible": False, "reason": "not eligible"} for rid in range(2, 427)]
        response[0] = {**self.first, "id": 2, "expected_revision": "v2"}
        self.module.request.return_value = {"items": response}
        self.invoke("plan")
        self.assertEqual(self.module.request.call_args.args[1]["ids"], list(range(2, 427)))
        plan = json.loads((self.out / "plan-pilot1.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["previously_submitted"], [1])
        self.assertEqual(len(plan["skipped"]), 424)
        self.module.request.side_effect = [{"task_running": False}, {"accepted": [2]}]
        self.invoke("start", "--limit", "1", "--sources", "crexi")
        self.assertEqual([item["id"] for item in self.module.request.call_args.args[1]["items"]], [2])
