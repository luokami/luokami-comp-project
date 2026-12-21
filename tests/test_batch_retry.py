"""批量重试使用真实的任务队列和临时 SQLite，外网及浏览器均隔离。"""
import json
import threading
import unittest
from unittest.mock import patch

import tests
import run
from server import pipeline, store
from tests import test_record_retry as single
from tests.test_listing_pipeline import suite


class BatchRetryTests(unittest.TestCase):
    setUp = single.RecordRetryTests.setUp
    create = single.RecordRetryTests.create
    verified = single.RecordRetryTests.verified

    def preview(self, *ids):
        response = self.client.post("/api/retries/plan", json={"ids": ids})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["max_workers"], 6)
        return response.json()["items"]

    def submit(self, items, status=200):
        response = self.client.post("/api/retries", json={"items": items})
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def test_plan_deduplicates_and_submission_rechecks_each_row(self):
        first, stale, manual = self.create(), self.create(202), self.create(303, reviewed=1)
        legacy = self.create(404, budget=None)
        items = self.preview(4040, manual["id"], first["id"], first["id"], stale["id"], legacy["id"])
        self.assertEqual([item["id"] for item in items], [4040, 3, 1, 2, 4])
        self.assertFalse(items[0]["eligible"])
        self.assertFalse(items[1]["eligible"])
        self.assertTrue(items[4]["requires_budget"])
        self.assertEqual(store.get_record(first["id"]), first)
        store.update_record(stale["id"], notes="确认后修改")
        result = self.submit([*items, items[2]])
        self.assertEqual(result["accepted"], [1])
        self.assertEqual([s["id"] for s in result["skipped"]], [4040, 3, 2, 4, 1])
        self.assertIn("变化", result["skipped"][2]["reason"])
        self.assertEqual((result["workers"], result["target"]), (1, 1))
        self.start.assert_called_once()
        self.assertEqual(store.get_record(first["id"]), first)

    def test_invalid_ids_and_all_skipped_never_launch(self):
        item, = self.preview(self.create(budget=None)["id"])
        for value in (0, True, -1, 1.0, "1", None, 2**63, {}, []):
            with self.subTest(value=value):
                self.assertEqual(self.client.post("/api/retries/plan", json={"ids": [1, value]}).status_code, 400)
                self.submit([item, dict(item, id=value)], 400)
        for bad in ({}, {"price_min": False, "price_max": 100}, {"price_min": 50, "price_max": 20},
                    {"expected_revision": ""}, {"expected_created_at": "old"}):
            self.assertEqual(self.submit([dict(item, **bad)], 409)["skipped"][0]["id"], 1)
        self.start.assert_not_called()

    def test_conflicting_legacy_listing_is_not_prompted_for_budget(self):
        row = self.create(budget=None, quality={"terms": {"availability": "unavailable"}})
        item, = self.preview(row["id"])
        self.assertFalse(item["eligible"])
        self.assertFalse(item["requires_budget"])
        result = self.submit([dict(item, price_min=1, price_max=3000)], 409)
        self.assertEqual(result["skipped"][0]["reason"], item["reason"])
        self.start.assert_not_called()

    def test_budget_and_task_exclusion(self):
        first, legacy = self.preview(self.create()["id"], self.create(202, budget=None)["id"])
        items = [dict(item, price_min=1.5, price_max=2200.75) for item in (first, legacy)]
        for busy in (patch.object(run, "task_running", return_value=True),
                     patch.object(run, "recheck_status", return_value={"running": True}),
                     patch.object(run.address_evidence, "running", return_value=True),
                     run._email_record_lock):
            with busy:
                self.submit(items, 409)
        self.start.assert_not_called()
        result = self.submit(items)
        self.assertEqual(result["accepted"], [1, 2])
        tid, params = self.start.call_args.args
        self.assertEqual([(item["price_min"], item["price_max"]) for item in params["_retry_items"]],
                         [single.BUDGET, (1.5, 2200.75)])
        with patch.dict(pipeline.RUNNERS, clear=True), patch.object(threading.Thread, "start"):
            runner = pipeline.start_task(tid, params)
        self.assertFalse(runner._save_evidence)
        with patch.object(run, "active_task", return_value=(tid, runner)):
            self.assertIn("批量重试", run._claim_email())
        self.assertFalse(run._email_record_lock.locked())
        status = run._task_snapshot(tid, runner)
        self.assertTrue(status["retry_batch"])
        self.assertEqual((status["workers_n"], status["target"]), (2, 2))

    def test_six_workers_refill_without_replaying_verified_steps(self):
        rows = [self.verified(n) for n in range(101, 109)]
        other = self.create(202, conclusion="核查中")
        result = self.submit(self.preview(*(row["id"] for row in rows)))
        self.assertEqual((result["workers"], result["target"]), (6, 8))
        runner = pipeline.TaskRunner(*self.start.call_args.args)
        barrier, refilled = threading.Barrier(6), threading.Event()
        lock, seen = threading.Lock(), []
        active = peak = 0

        def check(address, **kwargs):
            nonlocal active, peak
            with lock:
                seen.append(address)
                index = len(seen)
                active += 1
                peak = max(peak, active)
            try:
                if index <= 6:
                    barrier.wait(timeout=5)
                    if index > 1 and not refilled.wait(timeout=5):
                        raise AssertionError("有空闲工人却未处理第七条记录")
                else:
                    refilled.set()
                return dict(status="pass", message="Found 0 companies", screenshot="")
            finally:
                with lock:
                    active -= 1

        pipeline.opencorporates.check_duplicates.side_effect = check
        with patch.object(runner, "_source_detail") as detail, patch.object(pipeline.recovery, "due") as due, \
                patch.object(runner._source_recovery, "failure", return_value="403"), \
                patch.object(pipeline.cityfeet, "search_candidates") as search:
            runner.run()
        self.assertEqual(peak, 6)
        self.assertCountEqual(seen, [row["address"] for row in rows])
        self.assertEqual((runner.processed, runner.approved), (8, 8), str(runner.history)[-1800:])
        for mock in (detail, due, search, pipeline.smarty.verify_address, pipeline.streetview.check_street_view):
            mock.assert_not_called()
        self.assertEqual(store.get_record(other["id"]), other)
        for row in rows:
            current = store.get_record(row["id"])
            self.assertEqual(current["conclusion"], "通过")
            self.assertEqual(current["step2"], row["step2"])
            self.assertEqual(len(current["price_history"]), 1)

    def test_listing_city_source_and_price_limits_are_per_record(self):
        first = self.create(budget=(100, 999.75))
        rid = store.insert_record(dict(address="500 Elm St, Austin, TX 78701", source="crexi",
                                       listing_url="https://www.crexi.com/lease/properties/500"), budget=(2001, 3200))
        store.update_record(rid, conclusion="待重试")
        second = store.get_record(rid)
        self.submit(self.preview(first["id"], rid))
        runner = pipeline.TaskRunner(*self.start.call_args.args)
        self.assertEqual(runner.params["source"], "cityfeet,crexi")
        by_source = {row["source"]: row for row in (first, second)}

        def detail(source, url, **kwargs):
            row = by_source[source]
            self.assertEqual(url, row["listing_url"])
            return dict(address=row["address"], spaces=[suite(101, 800, 2500)], use_type="Office")

        with patch.object(runner, "_source_detail", side_effect=detail) as fetch, \
                patch.object(pipeline, "matches_location", wraps=pipeline.matches_location) as matches:
            runner.run()
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual({call.args[1:] for call in matches.call_args_list}, {("Austin", "TX"), ("Caldwell", "ID")})
        after = store.get_record(first["id"])
        self.assertEqual(after["conclusion"], "不通过")
        self.assertEqual(json.loads(after["price_check"])["budget"], [100, 999.75])
        self.assertEqual(store.get_record(rid)["conclusion"], "通过", str(runner.history)[-1800:])
        pipeline.smarty.verify_address.assert_called_once()

    def test_edit_after_start_is_preserved_by_transactional_claim(self):
        first, second = self.verified(), self.verified(202)
        self.submit(self.preview(first["id"], second["id"]))
        store.update_record(first["id"], notes="排队期间已修改")
        changed = store.get_record(first["id"])
        runner = pipeline.TaskRunner(*self.start.call_args.args)
        runner.run()
        self.assertEqual(runner._attempted_ids, {second["id"]})
        self.assertEqual(store.get_record(first["id"]), changed)
        self.assertEqual(runner.approved, 1)

    def test_stop_while_claim_waits_for_sqlite_does_not_rewrite_row(self):
        row = self.verified()
        self.submit(self.preview(row["id"]))
        runner = pipeline.TaskRunner(*self.start.call_args.args)
        waiting = threading.Event()
        connect = store._con

        def traced_connection():
            con = connect()
            con.set_trace_callback(lambda sql: waiting.set() if sql == "BEGIN IMMEDIATE" else None)
            return con

        blocker = connect()
        blocker.execute("BEGIN IMMEDIATE")
        with patch.object(store, "_con", traced_connection):
            thread = threading.Thread(target=runner.run)
            thread.start()
            try:
                self.assertTrue(waiting.wait(5))
                runner.stop()
            finally:
                blocker.rollback()
                blocker.close()
                thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(runner._attempted_ids, set())
        self.assertEqual(store.get_record(row["id"]), row)

    def test_stop_preserves_unclaimed_and_unrelated_records(self):
        rows = [self.verified(n) for n in range(101, 109)]
        other = self.create(202, conclusion="核查中")
        self.submit(self.preview(*(row["id"] for row in rows)))
        runner = pipeline.TaskRunner(*self.start.call_args.args)
        barrier = threading.Barrier(6, action=runner.stop)

        def stop_after_six(*args, **kwargs):
            barrier.wait(timeout=5)
            return dict(status="suspect", message="中止", screenshot="")

        pipeline.opencorporates.check_duplicates.side_effect = stop_after_six
        with patch.object(pipeline.task_evidence, "save") as save:
            runner.run()
        save.assert_not_called()
        self.assertTrue(runner.stopped)
        self.assertEqual(len(runner._attempted_ids), 6)
        for row in rows:
            current = store.get_record(row["id"])
            if row["id"] in runner._attempted_ids:
                self.assertNotEqual(current["conclusion"], "核查中")
            else:
                self.assertEqual(current, row)
        self.assertEqual(store.get_record(other["id"]), other)
