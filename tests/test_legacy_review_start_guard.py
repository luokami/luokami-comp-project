"""Admission races only: fake records/workers/models, no production DB or paid work."""
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import tests
import run
from fastapi import HTTPException
from server import blind_review, legacy_review, pipeline, task_start_guard


class ObservedLock:
    """Expose a contender reaching acquire, without scheduler sleeps."""
    def __init__(self):
        self.lock = threading.Lock()
        self.waiting = threading.Event()

    def __enter__(self):
        if not self.lock.acquire(blocking=False):
            self.waiting.set()
            if not self.lock.acquire(timeout=5):
                raise AssertionError("admission lock did not release")
        return self

    def __exit__(self, *exc):
        self.lock.release()

    def locked(self):
        return self.lock.locked()


class LegacyStartGuardTests(unittest.TestCase):
    def setUp(self):
        self.lock = ObservedLock()
        self.enterContext(patch.object(task_start_guard, "start_lock", self.lock))
        self.enterContext(patch.object(run, "_task_start_lock", self.lock))
        self.runners = {}
        self.enterContext(patch.object(pipeline, "RUNNERS", self.runners))
        self.enterContext(patch.object(run, "task_running", side_effect=pipeline.task_running))
        self.enterContext(patch.object(run, "_addr_correct_lock", threading.Lock()))
        self.enterContext(patch.object(run, "_addr_correct_job", dict(
            running=False, finished=False, stop=False, total=0, done=0,
            corrected=0, cached=0, failed=0, error="", samples=[])))
        self.enterContext(patch.object(blind_review, "_busy", threading.Lock()))
        self.enterContext(patch.object(run, "_email_record_lock", threading.Lock()))
        self.enterContext(patch.object(run.address_evidence, "running", return_value=False))
        self.enterContext(patch.object(run.excel_export, "backfill_status", return_value={"running": False}))
        self.worker = Mock()
        # Replace only run's namespace, not Python's threading module used by request threads.
        self.enterContext(patch.object(run, "threading", SimpleNamespace(Thread=self.worker)))
        self.prepare = self.enterContext(patch.object(legacy_review, "prepare", return_value=(
            dict(_legacy_review=True, workers=1, target=1), [1], [])))
        self.start = self.enterContext(patch.object(run, "start_task", side_effect=self.publish))
        root = Path(blind_review.config.SHOTS_DIR).resolve()
        self.row = dict(id=1, address="123 Main St", quality={}, conclusion="待人工",
                        created_at="offline", listing_url="https://example.com/offline",
                        screenshots=[str(root / "r1_street1.jpg"), str(root / "r1_photo1.jpg")])
        self.get = self.enterContext(patch.object(run.store, "get_record", return_value=self.row))
        self.list_rows = self.enterContext(patch.object(run.store, "list_records", return_value=[]))
        self.write = self.enterContext(patch.object(run.store, "set_record_display_address"))
        self.enterContext(patch.object(run.store, "_con", side_effect=AssertionError("database forbidden")))
        self.model = self.enterContext(patch.object(blind_review.deepseek_client, "compare_images",
                                                   side_effect=AssertionError("model forbidden")))
        self.smarty = self.enterContext(patch.object(run.smarty, "standardize_address",
                                                    side_effect=AssertionError("Smarty forbidden")))
        self.compare = self.enterContext(patch.object(blind_review, "_compare", return_value={"common": []}))
        self.enterContext(patch.object(Path, "is_file", return_value=True))
        self.enterContext(patch.object(blind_review, "dedupe_photos", side_effect=lambda paths, **kw: paths))
        self.enterContext(patch.object(blind_review.excel_export, "is_street_photo",
                                      side_effect=lambda name: "street" in name))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network forbidden")))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("process forbidden")))

    def publish(self, tid, params):
        self.runners[tid] = SimpleNamespace(done=False, params=params)

    def legacy(self):
        return run.api_legacy_reviews(dict(items=[{}], price_min=0, price_max=5000))

    def other(self, kind):
        return (run.api_history_correct_addresses() if kind == "correct"
                else blind_review.review(1, self.row))

    def assert_conflict(self, call):
        with self.assertRaises(HTTPException) as ctx:
            call()
        self.assertEqual(ctx.exception.status_code, 409)

    def test_live_legacy_rejects_both_before_thread_database_or_model(self):
        self.publish("legacy", dict(_legacy_review=True))
        before = dict(run._addr_correct_job)
        for kind in ("correct", "blind"):
            self.assert_conflict(lambda: self.other(kind))
        self.assertEqual(run._addr_correct_job, before)
        self.assertFalse(blind_review._busy.locked())
        for mock in (self.worker, self.get, self.list_rows, self.write, self.model, self.compare, self.smarty):
            mock.assert_not_called()

    def test_correct_already_reserved_rejects_legacy_without_preparing(self):
        self.assertTrue(self.other("correct")["running"])
        self.assert_conflict(self.legacy)
        self.prepare.assert_not_called()
        self.start.assert_not_called()
        self.worker.assert_called_once()

    def test_blind_already_reserved_rejects_legacy_without_preparing(self):
        with blind_review._busy:
            self.assert_conflict(self.legacy)
        self.prepare.assert_not_called()
        self.start.assert_not_called()

    def test_legacy_admitted_first_serializes_both_competing_starts(self):
        for kind in ("correct", "blind"):
            with self.subTest(kind=kind):
                self.runners.clear()
                self.lock.waiting.clear()
                entered, release = threading.Event(), threading.Event()
                def publish_later(tid, params):
                    entered.set()
                    if not release.wait(5):
                        raise AssertionError("test did not release legacy startup")
                    self.publish(tid, params)
                with patch.object(run, "start_task", side_effect=publish_later), ThreadPoolExecutor(2) as pool:
                    first = pool.submit(self.legacy)
                    try:
                        self.assertTrue(entered.wait(3))
                        second = pool.submit(self.other, kind)
                        self.assertTrue(self.lock.waiting.wait(3))
                    finally:
                        release.set()
                    self.assertTrue(first.result(3)["ok"])
                    self.assert_conflict(lambda: second.result(3))
        self.worker.assert_not_called()
        self.get.assert_not_called()
        self.compare.assert_not_called()

    def test_other_admitted_first_serializes_both_competing_legacy_starts(self):
        original_check = task_start_guard.legacy_running
        for kind in ("correct", "blind"):
            with self.subTest(kind=kind):
                run._addr_correct_job["running"] = False
                self.lock.waiting.clear()
                checked, release, finish = threading.Event(), threading.Event(), threading.Event()
                def checked_before_publish():
                    result = original_check()
                    checked.set()
                    if not release.wait(5):
                        raise AssertionError("test did not release competing startup")
                    return result
                def slow_compare(*args):
                    if not finish.wait(5):
                        raise AssertionError("test did not finish mocked model")
                    return {"common": []}
                with patch.object(task_start_guard, "legacy_running", side_effect=checked_before_publish), \
                        patch.object(blind_review, "_compare", side_effect=slow_compare), ThreadPoolExecutor(2) as pool:
                    first = pool.submit(self.other, kind)
                    try:
                        self.assertTrue(checked.wait(3))
                        second = pool.submit(self.legacy)
                        self.assertTrue(self.lock.waiting.wait(3))
                        release.set()
                        self.assert_conflict(lambda: second.result(3))
                    finally:
                        release.set()
                        finish.set()
                    first.result(3)
        self.prepare.assert_not_called()
        self.start.assert_not_called()

    def test_correct_worker_launch_and_smarty_run_outside_both_admission_locks(self):
        self.list_rows.return_value = [dict(id=1, address="offline")]
        def standardize(*args, **kwargs):
            self.assertFalse(self.lock.locked())
            self.assertFalse(run._addr_correct_lock.locked())
            return dict(status="pass", standard="offline")
        self.smarty.side_effect = standardize
        self.enterContext(patch.object(run.proxy_runtime, "check_once", return_value=True))
        self.worker.return_value.start.side_effect = lambda: self.worker.call_args.kwargs["target"]()
        result = self.other("correct")
        self.assertFalse(result["running"])
        self.assertTrue(result["finished"])
        self.smarty.assert_called_once()

    def test_blind_comparison_runs_without_start_lock_and_busy_releases_on_error(self):
        def compare(*args):
            self.assertFalse(self.lock.locked())
            self.assertTrue(blind_review._busy.locked())
            raise ValueError("offline model error")
        self.compare.side_effect = compare
        with self.assertRaises(HTTPException) as ctx:
            self.other("blind")
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertFalse(blind_review._busy.locked())
        self.assertFalse(self.lock.locked())

    def test_nonlegacy_and_completed_legacy_preserve_existing_entry_behavior(self):
        self.publish("ordinary", {})
        self.runners["finished"] = SimpleNamespace(done=True, params=dict(_legacy_review=True))
        self.assertFalse(task_start_guard.legacy_running())
        self.assertEqual(self.other("blind"), {"common": []})
        self.assertTrue(self.other("correct")["running"])
        self.assert_conflict(lambda: self.other("correct"))
        self.worker.assert_called_once()
        self.compare.assert_called_once()
