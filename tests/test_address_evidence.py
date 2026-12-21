"""离线验证单地址取证，禁用真实网络、浏览器和业务库。"""
import threading
import time
import unittest
from unittest.mock import Mock, patch

import tests
import run
from server import address_evidence as evidence, browser, config, store, task_evidence


class AddressEvidenceTests(unittest.TestCase):
    address = "123 Main Street Suite 4, City, WI 53005"
    standard = "123 MAIN ST STE 4, CITY WI 53005"

    def setUp(self):
        self.enterContext(patch.object(evidence, "_job", evidence._new_job()))
        self.enterContext(patch.object(config, "EMAIL_ENRICH_ENABLED", True))
        self.probe = self.enterContext(patch.object(run.proxy_runtime, "check_once", return_value=True))
        self.reset = self.enterContext(patch.object(browser, "reset_stop"))
        self.namespace = self.enterContext(patch.object(browser, "set_worker_ns"))
        self.close = self.enterContext(patch.object(browser, "close_current"))
        self.smarty = self.enterContext(patch.object(evidence.smarty_retry, "verify_address", return_value=dict(
            status="pass", standard_address=self.standard, screenshot="smarty.png", message="双绿")))
        self.maps = self.enterContext(patch.object(evidence.streetview, "capture_address_main", return_value=dict(
            status="pass", screenshot="main.png", message="已取得街景")))
        self.oc = self.enterContext(patch.object(evidence.opencorporates, "check_duplicates", return_value=dict(
            status="fail", screenshot="oc.png", message="Found 6 companies > 5")))
        for obj, method in ((store, "insert_record"), (store, "update_record"),
                            (store, "finalize_automatic_pass"), (task_evidence, "save")):
            self.addCleanup(self.enterContext(patch.object(obj, method)).assert_not_called)
        self.release = threading.Event()
        self.addCleanup(self.finished)
        self.addCleanup(self.release.set)

    def start(self):
        return run.api_address_evidence_start(dict(address=f" {self.address} "))

    def finished(self):
        deadline = time.monotonic() + 3
        while evidence.running() and time.monotonic() < deadline:
            time.sleep(.01)
        job = run.api_address_evidence_status()
        self.assertFalse(job["running"])
        return job

    def assert_busy(self, call, *args):
        with self.assertRaises(run.HTTPException) as caught:
            call(*args)
        self.assertEqual(caught.exception.status_code, 409)

    def test_standard_address_and_screenshots_even_when_company_limit_exceeded(self):
        self.assertEqual(run.api_address_evidence_status()["job_id"], "")
        started = self.start()
        job = self.finished()
        self.assertEqual(job["job_id"], started["job_id"])
        self.assertEqual((job["stage"], job["standard_address"]), ("done", self.standard))
        self.assertEqual(job["steps"]["smarty"]["status"], "pass")
        self.assertEqual(self.smarty.call_args.args, (self.address,))
        self.assertEqual(self.maps.call_args.args, (self.standard,))
        self.assertEqual(self.oc.call_args.args, (self.standard,))
        self.assertEqual([s["screenshot"] for s in job["steps"].values()], ["smarty.png", "main.png", "oc.png"])
        self.assertEqual(job["steps"]["opencorporates"]["status"], "fail")
        self.probe.assert_called_once_with(timeout=15)
        self.namespace.assert_called_once_with("address_evidence")
        self.close.assert_called_once()

    def test_changed_number_or_suite_keeps_smarty_card_and_original_target(self):
        for returned in (self.standard.replace("123", "124"), self.standard.replace("STE 4", "STE 5"),
                         self.standard.replace(" STE 4", ""), ""):
            with self.subTest(returned=returned):
                self.smarty.return_value["standard_address"] = returned
                self.start()
                job = self.finished()
                self.assertEqual(job["standard_address"], "")
                self.assertEqual(job["steps"]["smarty"]["status"], "suspect")
                self.assertEqual(job["steps"]["smarty"]["screenshot"], "smarty.png")
                self.assertEqual(self.maps.call_args.args, (self.address,))
                self.assertEqual(self.oc.call_args.args, (self.address,))
                for name in ("streetview", "opencorporates"):
                    self.assertIn("尚未通过验证", job["steps"][name]["message"])

    def test_quota_not_replayed_and_map_error_still_checks_original_address(self):
        self.smarty.return_value = dict(status="quota", standard_address="wrong", message="额度用尽")
        self.maps.side_effect = RuntimeError("sensitive")
        self.oc.return_value = dict(status="suspect", screenshot="challenge.png", message="访问失败 sensitive")
        self.start()
        job = self.finished()
        self.smarty.assert_called_once()
        self.assertEqual(job["standard_address"], "")
        self.assertEqual(self.maps.call_args.args, (self.address,))
        self.assertEqual(self.oc.call_args.args, (self.address,))
        self.assertNotIn("sensitive", str(job))
        self.assertEqual(job["steps"]["streetview"]["status"], "error")
        self.assertIn("尚未通过验证", job["steps"]["opencorporates"]["message"])
        self.assertEqual(job["steps"]["opencorporates"]["screenshot"], "challenge.png")

    def test_smarty_exception_preserves_later_captures(self):
        self.smarty.side_effect = RuntimeError("sensitive")
        self.start()
        job = self.finished()
        self.assertNotIn("sensitive", str(job))
        self.assertEqual(job["steps"]["smarty"]["status"], "error")
        self.assertEqual(job["steps"]["streetview"]["screenshot"], "main.png")
        self.assertIn("尚未通过验证", job["steps"]["streetview"]["message"])
        self.assertEqual(job["steps"]["opencorporates"]["screenshot"], "oc.png")

    def test_no_network_skips_all_sources_and_releases_job(self):
        self.probe.return_value = False
        self.start()
        job = self.finished()
        self.assertEqual(job["stage"], "error")
        self.assertTrue(all(s["status"] == "skipped" for s in job["steps"].values()))
        for provider in (self.smarty, self.maps, self.oc):
            provider.assert_not_called()
        self.close.assert_called_once()
        self.probe.return_value = True
        self.assertNotEqual(self.start()["job_id"], job["job_id"])
        self.assertEqual(self.finished()["stage"], "done")

    def test_validation_and_other_work_block_start_before_reset(self):
        for address in (None, 42, "  ", "two\naddresses", "a" * 301):
            with self.assertRaises(run.HTTPException) as caught:
                run.api_address_evidence_start(dict(address=address))
            self.assertEqual(caught.exception.status_code, 400)
        with patch.object(run, "task_running", return_value=True):
            self.assert_busy(self.start)
        with patch.object(run, "recheck_status", return_value={"running": True}):
            self.assert_busy(self.start)
        with run._email_record_lock:
            self.assert_busy(self.start)
        self.reset.assert_not_called()
        self.probe.assert_not_called()

    def test_single_flight_snapshot_and_reverse_exclusion(self):
        entered = threading.Event()

        def slow_check(*args, **kwargs):
            entered.set()
            self.release.wait(3)
            return self.smarty.return_value

        self.smarty.side_effect = slow_check
        started = self.start()
        self.assertTrue(started["running"])
        self.assertTrue(entered.wait(2))
        snapshot = run.api_address_evidence_status()
        self.assertEqual(snapshot["stage"], "smarty")
        snapshot["steps"]["smarty"]["status"] = "edited"
        self.assertEqual(run.api_address_evidence_status()["steps"]["smarty"]["status"], "running")
        self.assert_busy(self.start)
        old_task = Mock(done=True)
        with patch.dict(run.RUNNERS, {"old": old_task}):
            run.api_task_stop("old")
            old_task.stop.assert_not_called()
        with patch.object(run, "start_task") as main, patch.object(run, "recheck_steps_34") as recheck:
            self.assert_busy(run.api_task_start, dict(city="City", state="WI"))
            with self.assertRaises(run.HTTPException) as removed:
                run.api_record_recheck34(1)
            self.assertEqual(removed.exception.status_code, 410)
            main.assert_not_called()
            recheck.assert_not_called()
        record = dict(record_id=1, expected=dict.fromkeys(run._email_expected_fields, ""))
        options = dict(dry_run=False, allow_paid=True, serper_only_paid=True, allow_paid_fallback=False)
        self.assertFalse(run.api_email_start(dict(records=[record], **options))["ok"])
        self.assertFalse(run.api_email_record(dict(**record, **options))["ok"])
        self.assertFalse(run.api_email_enrich({})["ok"])
        self.assertFalse(run._email_record_lock.locked())
        self.reset.assert_called_once()
        self.release.set()
        self.assertEqual(self.finished()["job_id"], started["job_id"])
