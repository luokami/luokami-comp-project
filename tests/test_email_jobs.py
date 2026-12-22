"""手动补查的后台执行、停止、身份和费用边界。全部请求均为模拟。"""
import threading
import time
import unittest
from unittest.mock import patch

import tests
import run
from server import config, email_enrich, store


class EmailJobTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(run, "_email_job", run._new_email_job()))
        self.enterContext(patch.object(config, "EMAIL_ENRICH_ENABLED", True))
        self.proxy = self.enterContext(patch.object(run.proxy_runtime, "check_once", return_value=True))
        self.rows = {i: dict(id=i, conclusion="通过", email="", address=f"{i} Main St",
                             phone="", agent="Jane Doe", created_at="2026-12-19", listing_url="")
                     for i in [1, 2]}
        self.enterContext(patch.object(store, "get_record", side_effect=self.rows.get))
        self.enrich = self.enterContext(patch.object(email_enrich, "enrich_record"))
        self.body = dict(records=[dict(record_id=k, expected=dict(row)) for k, row in self.rows.items()],
                         dry_run=False, allow_paid=True, allow_paid_fallback=False,
                         serper_only_paid=True, refresh_miss=True)
        self.entered, self.release = threading.Event(), threading.Event()
        self.addCleanup(self.finished)
        self.addCleanup(self.release.set)

    def blocked(self, row, **options):
        self.entered.set()
        self.release.wait(3)
        return {"status": "hit" if row["id"] == 1 else "phone_only"}

    def finished(self):
        deadline = time.monotonic() + 4
        while run.api_email_status()["running"] and time.monotonic() < deadline:
            time.sleep(.01)
        result = run.api_email_status()
        self.assertFalse(result["running"])
        return result

    def test_background_status_and_single_flight(self):
        self.enrich.side_effect = self.blocked
        started = run.api_email_start(self.body)
        self.assertTrue(started["running"])
        self.assertTrue(self.entered.wait(2))
        self.assertEqual(run.api_email_status()["current_id"], 1)
        self.assertFalse(run.api_email_start(self.body)["ok"])
        self.assertFalse(run.api_email_record({**self.body, **self.body["records"][0]})["ok"])
        self.assertFalse(run.api_email_enrich({})["ok"])
        self.assertFalse(run.api_email_stop(dict(job_id="old"))["ok"])
        self.release.set()
        result = self.finished()
        self.assertEqual((result["completed"], result["hits"], result["phones"]), (2, 1, 1))
        self.assertFalse(result["stopped"])
        self.assertEqual(self.enrich.call_count, 2)
        for call in self.enrich.call_args_list:
            self.assertEqual(call.kwargs, dict(allow_paid=True, allow_paid_fallback=False,
                                              serper_only_paid=True, refresh_miss=True))

    def test_stop_keeps_inflight_result(self):
        self.enrich.side_effect = self.blocked
        job = run.api_email_start(self.body)
        self.assertTrue(self.entered.wait(2))
        self.assertTrue(run.api_email_stop(job)["stopping"])
        self.release.set()
        result = self.finished()
        self.assertTrue(result["stopped"])
        self.assertEqual((result["completed"], result["hits"]), (1, 1))
        self.enrich.assert_called_once()

    def test_network_recovery_does_not_replay_paid_queries(self):
        self.proxy.side_effect = [False, True, True]
        self.enrich.side_effect = [{"status": "miss"}, {"status": "page_unavailable"}]
        with patch.object(run._email_stop, "wait", return_value=False):
            run.api_email_start(self.body)
            result = self.finished()
        self.assertEqual(result["counts"], {"miss": 1, "page_unavailable": 1})
        self.assertEqual([c.args[0]["id"] for c in self.enrich.call_args_list], [1, 2])
        self.assertTrue(self.proxy.call_args.kwargs["reuse_ready"])

    def test_only_failed_free_lookups_are_cleared(self):
        with email_enrich.contact_batch() as cache:
            for paid in (True, False):
                cache.members("query", lambda: {"status": "unavailable"}, paid=paid)
            cache.members("valid", lambda: {"status": "hit"})
            cache.discard_unavailable()
            self.assertEqual(cache.members("query", lambda: "new"), "new")
            self.assertEqual(cache.members("query", lambda: "new", paid=True)["status"], "unavailable")
            self.assertEqual(cache.members("valid", lambda: "new")["status"], "hit")

    def test_outage_keeps_remaining_separate_from_errors(self):
        self.proxy.side_effect = [True, False, False, False]
        self.enrich.return_value = {"status": "api_error"}
        with patch.object(run._email_stop, "wait", return_value=False):
            run.api_email_start(self.body)
            result = self.finished()
        self.assertEqual(result["counts"], {"api_error": 1})
        self.assertEqual((result["completed"], result["interrupted_id"]), (1, 2))
        self.assertTrue(result["error"])
        self.enrich.assert_called_once()

    def test_failed_page_revalidates_before_next_record(self):
        for status in ("directory_unavailable", "page_unavailable", "api_error"):
            self.enrich.side_effect = [{"status": status}, {"status": "miss"}]
            run.api_email_start(self.body)
            self.assertEqual(self.finished()["counts"], {status: 1, "miss": 1})
            self.assertFalse(self.proxy.call_args.kwargs["reuse_ready"])

    def test_stop_during_network_check(self):
        def probe(**kwargs):
            self.entered.set()
            self.release.wait(3)
            return True
        self.proxy.side_effect = probe
        job = run.api_email_start(self.body)
        self.assertTrue(self.entered.wait(2))
        self.assertIn("检测网络", run.api_email_status()["stage"])
        run.api_email_stop(job)
        self.release.set()
        result = self.finished()
        self.assertTrue(result["stopped"])
        self.assertFalse(result["error"])
        self.enrich.assert_not_called()

    def test_changed_during_probe_not_sent(self):
        def edit(**kwargs):
            self.rows[1]["agent"] = "Changed"
            return True
        self.proxy.side_effect = edit
        self.enrich.return_value = {"status": "no_key"}
        run.api_email_start(self.body)
        result = self.finished()
        self.assertEqual(result["counts"], {"changed": 1, "no_key": 1})
        self.enrich.assert_called_once()

    def test_target_rechecked_before_each_record(self):
        self.enrich.side_effect = self.blocked
        run.api_email_start(self.body)
        self.assertTrue(self.entered.wait(2))
        self.rows[2]["address"] = "renumbered"
        self.release.set()
        result = self.finished()
        self.assertEqual((result["completed"], result["failed"]), (2, 1))
        self.enrich.assert_called_once()

    def test_invalid_batch_does_not_start(self):
        for kwargs in (dict(records=[]), dict(records=[{}]), dict(records=self.body["records"] * 2),
                       dict(allow_paid=1), dict(allow_paid_fallback=True), dict(serper_only_paid=False)):
            with self.assertRaises(run.HTTPException):
                run.api_email_start(dict(self.body, **kwargs))
        self.assertFalse(run.api_email_status()["job_id"])
        self.proxy.assert_not_called()

    def test_failure_releases_lock_without_exposing_exception(self):
        self.enrich.side_effect = ValueError("secret")
        run.api_email_start(self.body)
        result = self.finished()
        self.assertTrue(result["error"])
        self.assertNotIn("secret", str(result))
        self.enrich.side_effect = [{"status": "miss"}, {"status": "api_error"}]
        self.assertTrue(run.api_email_start(self.body)["ok"])
        result = self.finished()
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["error"], "")

    def test_thread_start_failure(self):
        with patch.object(threading.Thread, "start", side_effect=RuntimeError()):
            self.assertFalse(run.api_email_start(self.body)["ok"])
        self.assertFalse(run.api_email_status()["running"])
        self.assertFalse(run._email_record_lock.locked())
