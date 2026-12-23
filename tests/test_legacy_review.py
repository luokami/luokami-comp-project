"""历史专项复核：真实临时SQLite与工人队列，禁用真实网络/浏览器/付费调用。"""
import time
import unittest
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import tests
from server import legacy_review, pipeline, record_retry, recovery, store
from tests import test_listing_pipeline as fixtures


BUDGET = [0, 5000]


class LegacyReviewTests(unittest.TestCase):
    setUp = fixtures.ListingPipelineTests.setUp

    def create(self, n=101, conclusion="待核查", **fields):
        rid = store.insert_record(dict(source="loopnet", address=f"{n} Main St, Caldwell, ID 83605",
                                      listing_url=f"https://www.loopnet.com/Listing/offline/{n}/",
                                      conclusion="核查中"), budget=(0, 6000))
        store.update_record(rid, conclusion=conclusion, price_check={"budget": [0, 6000]}, **fields)
        return store.get_record(rid)

    def prepare(self, *rows):
        items = legacy_review.plan([r["id"] for r in rows], BUDGET)["items"]
        return legacy_review.prepare(items, BUDGET)

    def claim(self, row, **kwargs):
        args = dict(explicit=True, mode=legacy_review.MODE, attempt_id="offline-attempt", decision={})
        args.update(kwargs)
        return store.claim_recovery(row, set(), BUDGET, **args)

    def run_rows(self, *rows, detail=None, real_after_pass=False):
        params, accepted, skipped = self.prepare(*rows)
        self.assertEqual(accepted, [r["id"] for r in rows])
        self.assertEqual(skipped, [])
        runner = pipeline.TaskRunner("offline-legacy", params)
        result = detail or dict(use_type="Office", price="$1,500/MO", area="800")
        def fresh_detail(source, url, **kwargs):
            row = next(row for row in rows if row["listing_url"] == url)
            return dict(result, address=row["address"])
        with patch.object(runner, "_source_detail", side_effect=fresh_detail) as fetch, \
                patch.object(pipeline.loopnet, "search_candidates") as search, \
                (nullcontext() if real_after_pass else patch.object(pipeline.email_enrich, "after_pass")):
            runner.run()
        search.assert_not_called()
        logs = "\n".join(event.get("message", "") for event in runner.history)
        self.assertNotIn("候选处理异常", logs)
        self.assertNotIn("Traceback", logs)
        return runner, fetch, logs

    def test_ordinary_defaults_still_reject_both_legacy_states(self):
        for n, state in enumerate(("待人工", "待核查"), 100):
            row = self.create(n, state)
            self.assertFalse(record_retry.plan(row)["eligible"])
            self.assertFalse(store.claim_recovery(row, set(), BUDGET, explicit=True))
            self.assertFalse(store.claim_recovery(row, set(), BUDGET))
            self.assertEqual(recovery.Ticket(row, None).mode, "retry")
            self.assertEqual(store.get_record(row["id"]), row)

    def test_boundary_manual_review_and_all_other_statuses(self):
        for n, state in enumerate(("通过", "不通过", "待重试", "已收录", "核查中", "无法重试"), 200):
            row = self.create(n, state)
            self.assertFalse(legacy_review.plan_row(row, BUDGET)["eligible"])
            self.assertFalse(self.claim(row))
        for n, fields in ((300, dict(reviewed=1)), (301, {})):
            row = self.create(n, **fields)
            if n == 301:
                store.update_record(row["id"], price_check={"manual": True})
                row = store.get_record(row["id"])
            self.assertFalse(legacy_review.plan_row(row, BUDGET)["eligible"])
            self.assertFalse(self.claim(row))

    def test_zero_writes_full_listing_and_uniform_budget_even_with_old_fails(self):
        row = self.create(step2="pass：old", step3="fail：old business", step4="fail：Found 9 companies",
                          quality={"terms": {"availability": "unavailable"}, "conflicts": ["old conflict"]})
        items = legacy_review.plan([row["id"], row["id"], 999], BUDGET)["items"]
        self.assertEqual([i["id"] for i in items], [row["id"], 999])
        self.assertTrue(items[0]["eligible"])
        params, accepted, skipped = legacy_review.prepare([items[0], items[0], items[1]], BUDGET)
        self.assertEqual(accepted, [row["id"]])
        self.assertEqual(len(skipped), 2)
        job, = params["_retry_items"]
        self.assertEqual((job["price_min"], job["price_max"], job["_retry_phase"]), (0, 5000, "listing"))
        self.assertEqual((params["price_min"], params["price_max"]), (0, 5000))
        ticket = job["_retry_ticket"]
        self.assertIsNone(ticket.resume)
        self.assertEqual(ticket.mode, legacy_review.MODE)
        self.assertTrue(ticket.attempt_id)
        self.assertEqual(store.get_record(row["id"]), row)

    def test_invalid_budget_ids_missing_identity_and_unsafe_urls(self):
        row = self.create()
        for budget in (None, [], [False, 5000], [0, float("nan")], [0, float("inf")],
                       [-1, 5000], [5000, 0], [0, 0], ["0", 5000]):
            with self.assertRaises(ValueError):
                legacy_review.plan([row["id"]], budget)
        for rid in (True, 1.0, "1", 0, -1, 2**63):
            with self.assertRaises(ValueError):
                legacy_review.plan([rid], BUDGET)
        for key, value in (("address", "Unknown"), ("listing_url", "http://www.loopnet.com/x"),
                           ("listing_url", "https://user@www.loopnet.com/x"),
                           ("listing_url", "https://www.loopnet.com:444/x"),
                           ("source", "unknown")):
            altered = dict(row, **{key: value})
            self.assertFalse(legacy_review.plan_row(altered, BUDGET)["eligible"])
        self.assertEqual(store.get_record(row["id"]), row)

    def test_smarty_uncertain_and_cooldown_hold_even_with_old_pass(self):
        for n, quality in enumerate((
                {"smarty_checks": [{"kind": "uncertain_delivery"}]},
                {"retry_context": {"smarty_delivery_uncertain": True}},
                {"retry_context": {"smarty_retry_after": time.time() + 3600}}), 400):
            row = self.create(n, step2="pass：old", quality=quality)
            self.assertFalse(legacy_review.plan_row(row, BUDGET)["eligible"])
            self.assertFalse(self.claim(row))
            self.assertEqual(store.get_record(row["id"]), row)

    def test_snapshot_cas_before_prepare_and_claim(self):
        for n, fields in enumerate((dict(notes="changed"), dict(address="999 Main St, Caldwell, ID 83605"),
                                    dict(listing_url="https://www.loopnet.com/other"),
                                    dict(conclusion="通过"), dict(reviewed=1)), 500):
            row = self.create(n)
            items = legacy_review.plan([row["id"]], BUDGET)["items"]
            store.update_record(row["id"], **fields)
            changed = store.get_record(row["id"])
            params, accepted, skipped = legacy_review.prepare(items, BUDGET)
            self.assertEqual(accepted, [])
            self.assertEqual(len(skipped), 1)
            self.assertFalse(self.claim(row))
            self.assertEqual(store.get_record(row["id"]), changed)

    def test_atomic_claim_archives_original_and_claims_only_once(self):
        row = self.create(notes="original", quality={"conflicts": ["old"]})
        decision = {}
        self.assertTrue(self.claim(row, decision=decision))
        current = store.get_record(row["id"])
        self.assertEqual(current["id"], row["id"])
        self.assertEqual(current["conclusion"], "核查中")
        self.assertEqual(current["price_history"][-1]["quality"], row["quality"])
        self.assertEqual(current["price_history"][-1]["notes"], "original")
        self.assertEqual(current["quality"]["retry_context"]["budget"], BUDGET)
        self.assertEqual(decision["mode"], legacy_review.MODE)
        self.assertFalse(self.claim(row))
        self.assertEqual(store.get_record(row["id"]), current)

    def test_cancelled_or_nonexplicit_or_resume_claim_has_zero_effect(self):
        row = self.create()
        for fields in (dict(cancelled=lambda: True), dict(explicit=False), dict(resume={}),
                       dict(attempt_id=""), dict(decision=None), dict(mode="unknown")):
            self.assertFalse(self.claim(row, **fields))
            self.assertEqual(store.get_record(row["id"]), row)

    def test_same_snapshot_concurrent_claims_only_one_succeeds(self):
        row = self.create()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.claim(row), range(2)))
        self.assertCountEqual(results, [True, False])
        self.assertEqual(len(store.get_record(row["id"])["price_history"]), 1)

    def test_manual_display_renumber_does_not_invalidate_other_queued_ticket(self):
        first, second = self.create(111, "待人工"), self.create(112, "待人工")
        params, _, _ = self.prepare(first, second)
        for job in params["_retry_items"]:
            ticket = job["_retry_ticket"]
            self.assertTrue(self.claim(ticket.row, attempt_id=ticket.attempt_id))
            if ticket.row["id"] == first["id"]:
                self.assertEqual(store.get_record(second["id"]), second)

    def test_no_cross_id_merge_for_passed_failed_or_pending_duplicate(self):
        for n, state in enumerate(("通过", "不通过", "待人工"), 600):
            row = self.create(n)
            duplicate_id = self.create(n + 1000)["id"]
            store.update_record(duplicate_id, address=row["address"], conclusion=state, price_check={}, quality={"unit": "100"})
            store.update_record(row["id"], quality={"unit": "100"}, price_check={})
            row = store.get_record(row["id"])
            duplicate = store.get_record(duplicate_id)
            self.assertTrue(store.retry_skip_reason(row, mode=legacy_review.MODE))
            self.assertFalse(self.claim(row))
            self.assertEqual(store.get_record(row["id"]), row)
            self.assertEqual(store.get_record(duplicate_id), duplicate)

    def test_final_owner_or_source_manual_change_cannot_pass(self):
        for n, change in enumerate(("owner", "link", "manual"), 700):
            row = self.create(n)
            decision = {}
            self.assertTrue(self.claim(row, decision=decision))
            if change == "owner":
                # 直接替换内部decision也不能越过数据库中的owner。
                decision["attempt_id"] = "another-owner"
            elif change == "link":
                store.update_record(row["id"], listing_url="https://www.loopnet.com/changed")
            else:
                store.update_record(row["id"], price_check={"manual": True})
            latest = store.get_record(row["id"])
            self.assertIsNone(store.finalize_automatic_pass(row["id"], row["address"], retry=decision))
            self.assertEqual(store.get_record(row["id"]), latest)
            self.assertFalse(store.is_known_address(row["address"]))

    def test_full_batch_reloads_all_old_passes_and_preserves_audit(self):
        rows = [self.create(n, state, step2="pass：old", step3="pass：old", step4="pass：Found 0 companies",
                            quality={"conflicts": ["old conflict"], "business": {"status": "fail"}})
                for n, state in ((801, "待人工"), (802, "待核查"))]
        runner, fetch, logs = self.run_rows(*rows)
        self.assertEqual(fetch.call_count, 2, logs)
        self.assertEqual(runner.approved, 2, logs)
        self.assertEqual(runner._attempted_ids, {r["id"] for r in rows})
        self.assertEqual(pipeline.smarty.verify_address.call_count, 2)
        self.assertTrue(all(call.kwargs.get("refresh_negative_cache") is True
                            for call in pipeline.smarty.verify_address.call_args_list))
        self.assertEqual(pipeline.streetview.check_street_view.call_count, 2)
        self.assertEqual(pipeline.opencorporates.check_duplicates.call_count, 2)
        self.assertTrue(all(call.kwargs.get("force") is True for call in pipeline.opencorporates.check_duplicates.call_args_list))
        for row in rows:
            current = store.get_record(row["id"])
            self.assertEqual(current["conclusion"], "通过", logs)
            self.assertEqual(current["price_history"][-1]["quality"], row["quality"])
            self.assertEqual(current["price_history"][-1]["conclusion"], row["conclusion"])
        self.assertEqual(len(store.list_records()), 2)

    def test_full_review_obeys_new_budget_and_current_company_gate(self):
        row = self.create()
        runner, fetch, logs = self.run_rows(row, detail=dict(use_type="Office", price="$5,500/MO", area="800"))
        self.assertEqual(store.get_record(row["id"])["conclusion"], "不通过", logs)
        pipeline.smarty.verify_address.assert_not_called()
        row2 = self.create(902)
        pipeline.opencorporates.check_duplicates.return_value = dict(status="fail", message="Found 6 companies", screenshot="")
        runner, _, logs = self.run_rows(row2)
        self.assertEqual(store.get_record(row2["id"])["conclusion"], "不通过", logs)

    def test_legacy_zero_one_or_two_photos_never_use_confidence_exception(self):
        for count in (0, 1, 2):
            with self.subTest(count=count):
                row = self.create(1200 + count)
                with patch.object(pipeline, "_approval_photo_count", return_value=count), \
                        patch.object(pipeline, "high_confidence_photo", return_value="high-confidence.png") as shortcut:
                    runner, _, logs = self.run_rows(row)
                    current = store.get_record(row["id"])
                    self.assertEqual(current["conclusion"], "待重试", logs)
                    self.assertTrue(current["quality"]["photo_incomplete"])
                    self.assertIn(f"现有{count}张", current["notes"])
                    self.assertEqual(runner.approved, 0, logs)
                    call = pipeline.streetview.check_street_view.call_args
                    self.assertFalse(call.kwargs["photo_complete"]({"status": "pass"}))
                    shortcut.assert_not_called()

    def test_legacy_three_qualified_photos_complete_and_pass_without_shortcut(self):
        row = self.create(1203)
        with patch.object(pipeline, "_approval_photo_count", return_value=3), \
                patch.object(pipeline, "high_confidence_photo", side_effect=AssertionError("legacy shortcut forbidden")):
            runner, _, logs = self.run_rows(row)
            self.assertEqual(store.get_record(row["id"])["conclusion"], "通过", logs)
            self.assertEqual(runner.approved, 1, logs)
            call = pipeline.streetview.check_street_view.call_args
            self.assertTrue(call.kwargs["photo_complete"]({"status": "pass"}))

    def test_old_failed_archive_does_not_prevent_fresh_review(self):
        row = self.create(step2="fail：old", step3="fail：old", step4="fail：Found 9 companies")
        store.add_failed_address(row["address"], "step4", "old Found 9 companies", row["id"])
        runner, fetch, logs = self.run_rows(row)
        self.assertEqual(runner.approved, 1, logs)
        self.assertEqual(fetch.call_count, 1)
        pipeline.smarty.verify_address.assert_called_once()
        pipeline.streetview.check_street_view.assert_called_once()
        pipeline.opencorporates.check_duplicates.assert_called_once()

    def test_automatic_writes_preserve_manual_override_after_claim(self):
        row = self.create()
        self.assertTrue(self.claim(row))
        store.update_record(row["id"], price_check={"manual": True}, notes="manual override")
        latest = store.get_record(row["id"])
        with store.automatic_record_updates():
            with self.assertRaises(store.ManualReviewPreserved):
                store.update_record(row["id"], notes="must not replace", price_check={})
        self.assertEqual(store.get_record(row["id"]), latest)

    def test_smarty_negative_cache_requests_controlled_fresh_verification(self):
        for n, status in enumerate(("fail", "missing"), 1101):
            row = self.create(n)
            key = store.smarty_cache_key(row["address"])
            store.smarty_cache_put(key, status)
            runner, _, logs = self.run_rows(row)
            current = store.get_record(row["id"])
            self.assertEqual(current["conclusion"], "通过", logs)
            self.assertEqual(runner.approved, 1, logs)
            pipeline.smarty.verify_address.assert_called_with(
                row["address"], tag=f"r{row['id']}", refresh_negative_cache=True)
            self.assertFalse(store.is_failed_address(row["address"])[0])

    def test_fresh_smarty_incomplete_or_quota_never_archives_property_failure(self):
        for n, result in enumerate(("suspect", "quota"), 1110):
            row = self.create(n)
            key = store.smarty_cache_key(row["address"])
            store.smarty_cache_put(key, "fail")
            cached = store.smarty_cache_get(key)
            pipeline.smarty.verify_address.return_value = dict(
                status=result, message="offline fresh incomplete", screenshot="")
            runner, _, logs = self.run_rows(row)
            current = store.get_record(row["id"])
            self.assertEqual(current["conclusion"], "待重试", logs)
            self.assertEqual(runner.approved, 0, logs)
            self.assertEqual(store.smarty_cache_get(key), cached)
            self.assertFalse(store.is_failed_address(row["address"])[0])
            pipeline.smarty.verify_address.assert_called_with(
                row["address"], tag=f"r{row['id']}", refresh_negative_cache=True)
        pipeline.streetview.check_street_view.assert_not_called()
        pipeline.opencorporates.check_duplicates.assert_not_called()

    def test_fresh_smarty_flag_also_reaches_only_the_listed_suite(self):
        row = self.create(1120)
        pipeline.smarty.verify_address.side_effect = [
            dict(status="fail", message="Missing suite", screenshot=""),
            dict(status="pass", message="offline suite verified", screenshot="")]
        runner, _, logs = self.run_rows(row, detail=dict(
            use_type="Office", spaces=[fixtures.suite(200, 800, 1500)]))
        self.assertEqual(runner.approved, 1, logs)
        calls = pipeline.smarty.verify_address.call_args_list
        self.assertEqual(len(calls), 2, logs)
        self.assertEqual(calls[0].args[0], row["address"])
        self.assertEqual(calls[1].args[0], "1120 Main St Ste 200, Caldwell, ID 83605")
        self.assertTrue(all(call.kwargs.get("refresh_negative_cache") is True for call in calls))
        pipeline.smarty.api_mine_suites.assert_not_called()
        pipeline.smarty.web_mine_suites.assert_not_called()

    def test_ordinary_pipeline_keeps_original_smarty_call_shape(self):
        with patch.object(pipeline.email_enrich, "after_pass"):
            row = fixtures.ListingPipelineTests.run_listing(self, "loopnet", dict(
                use_type="Office", price="$1,500/MO", area="800"))
        self.assertEqual(row["conclusion"], "通过")
        pipeline.smarty.verify_address.assert_called_once_with(
            "123 Example St, Birmingham, AL 35203", tag=f"r{row['id']}")

    def test_real_after_pass_saves_verified_email_without_blocking_approved_count(self):
        row = self.create()
        verified = dict(status="hit", email="avery.reed@example.com", score=95,
                        source="offline-verified", kind="verified work email", url="https://example.com/avery")
        with patch.object(pipeline.Evidence, "supplement_public"), \
                patch.object(pipeline.Evidence, "supplement"), \
                patch.object(pipeline.Evidence, "collect_phone"), \
                patch.object(pipeline.email_enrich, "resolve", return_value=verified) as resolve:
            runner, _, logs = self.run_rows(row, real_after_pass=True,
                detail=dict(use_type="Office", price="$1,500/MO", area="800",
                            agent="Avery Reed（Example Realty）", email="", phone="208-555-0189"))
        resolve.assert_called_once()
        self.assertEqual(runner.approved, 1, logs)
        current = store.get_record(row["id"])
        self.assertEqual(current["conclusion"], "通过")
        self.assertEqual(current["email"], verified["email"])
        self.assertIn("邮箱已补全", logs)

    def test_late_worker_update_screenshot_and_flush_cannot_touch_new_owner(self):
        row = self.create()
        params_a, _, _ = self.prepare(row)
        ticket_a = params_a["_retry_items"][0]["_retry_ticket"]
        self.assertTrue(self.claim(row, attempt_id=ticket_a.attempt_id))
        with store.automatic_record_updates(ticket_a):
            store.update_record(row["id"], conclusion="待核查", price_check={})
        row_b = store.get_record(row["id"])
        params_b, _, _ = self.prepare(row_b)
        ticket_b = params_b["_retry_items"][0]["_retry_ticket"]
        self.assertTrue(self.claim(row_b, attempt_id=ticket_b.attempt_id))
        owned_b = store.get_record(row["id"])
        with store.automatic_record_updates(ticket_a):
            with self.assertRaises(store.ManualReviewPreserved):
                store.update_record(row["id"], step3="pass：late A", quality={"late_A": True})
            with self.assertRaises(store.ManualReviewPreserved):
                store.update_record(row["id"], screenshots=["late-A.png"])
            with self.assertRaises(store.ManualReviewPreserved):
                store.set_record_display_address(row["id"], "late-A address")
        self.assertEqual(store.flush_running_records(row["id"], expected_owner=store.recovery_owner(ticket_a)), 0)
        runner_a = pipeline.TaskRunner("old-A", params_a)
        self.assertEqual(runner_a._flush_record(row["id"]), 0)
        self.assertEqual(store.get_record(row["id"]), owned_b)
        with store.automatic_record_updates(ticket_b):
            store.update_record(row["id"], step3="pass：new B")
        self.assertEqual(store.get_record(row["id"])["step3"], "pass：new B")

    def test_legacy_pass_does_not_archive_unrelated_retry_records(self):
        row, outside = self.create(), self.create(1002, "待重试", reviewed=1)
        con = store._con()
        try:
            con.execute("INSERT INTO known_addresses(address_norm,raw,from_review) VALUES (?,?,1)",
                        (store.normalize(outside["address"]), outside["address"]))
            con.execute("INSERT INTO known_excluded(address_norm,raw,reason,record_id,created_at) VALUES (?,?,?,?,?)",
                        (store.normalize(row["address"]), row["address"], "outside preserved evidence", outside["id"], "offline"))
            con.commit()
            excluded = [dict(item) for item in con.execute("SELECT * FROM known_excluded")]
        finally:
            con.close()
        runner, _, logs = self.run_rows(row)
        self.assertEqual(runner.approved, 1, logs)
        self.assertEqual(store.get_record(outside["id"]), outside)
        con = store._con()
        try:
            self.assertEqual([dict(item) for item in con.execute("SELECT * FROM known_excluded")], excluded)
        finally:
            con.close()

    def test_queued_snapshot_change_never_claims_and_keeps_legacy_state(self):
        row = self.create()
        params, _, _ = self.prepare(row)
        store.update_record(row["id"], notes="changed in queue")
        latest = store.get_record(row["id"])
        runner = pipeline.TaskRunner("stale-legacy", params)
        with patch.object(runner, "_source_detail", return_value=dict(use_type="Office", price="$1500/MO", area="800")):
            runner.run()
        self.assertEqual(runner._attempted_ids, set())
        self.assertEqual(store.get_record(row["id"]), latest)
        pipeline.smarty.verify_address.assert_not_called()


if __name__ == "__main__":
    unittest.main()
