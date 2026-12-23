"""单记录重试。所有 FastAPI 请求经内存 ASGI，记录只进入临时 SQLite。"""
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import tests  # 导入服务模块前先隔离配置和自动初始化的数据库。
from fastapi.testclient import TestClient

import run
from server import pipeline, record_retry, recovery, store
from tests import test_listing_pipeline as fixtures


BUDGET = (300, 4800)


class RecordRetryTests(unittest.TestCase):
    def setUp(self):
        # Windows 事件循环启动时需本地 socketpair，启动后再禁用连接。此时应用数据库为 :memory:。
        self.client = self.enterContext(TestClient(run.app))
        fixtures.ListingPipelineTests.setUp(self)
        self.start = self.enterContext(patch.object(run, "start_task"))
        self.enterContext(patch.object(run, "task_running", return_value=False))
        self.enterContext(patch.object(run.address_evidence, "running", return_value=False))
        self.enterContext(patch.object(run, "_email_record_lock", threading.Lock()))

    def create(self, n=101, *, budget=BUDGET, conclusion="待重试", quality=None, **fields):
        rid = store.insert_record({
            "source": "cityfeet", "address": f"{n} Main St, Caldwell, ID 83605",
            # 缺预算旧记录直接模拟历史状态，不走当前任务收尾的自动归档。
            "conclusion": "待重试" if budget is None and conclusion == "待重试" else "核查中",
            "listing_url": f"https://www.cityfeet.com/cont/listing/space-{n}",
            "step1": "warn：CityFeet 详情页 HTTP 403，待重试", "quality": quality or {},
        }, budget=budget)
        self.assertGreater(rid, 0)
        store.update_record(rid, conclusion=conclusion, **fields)
        return store.get_record(rid)

    @staticmethod
    def endpoint(row):
        return f"/api/records/{row['id']}/retry"

    def version(self, row):
        resp = self.client.get(self.endpoint(row))
        self.assertEqual(resp.status_code, 200, resp.text)
        info = resp.json()
        return {k: info[k] for k in ("expected_created_at", "expected_revision")}

    def verified(self, n=101, **fields):
        row = self.create(n)
        quality = {
            "terms": {"base_monthly": 1300, "known_monthly": 1400, "area_sf": 780,
                      "office_status": "office", "use_type": "Office"},
            "listing": {"source": row["source"], "url": row["listing_url"]},
            "address_status": "楼栋已核验", "unit": "", "conflicts": [],
        }
        steps = dict(step1="pass：月租 $1,300，780 SF", step2="pass：Smarty 双绿",
                     step3="pass：同楼办公", step4="suspect：查重连接超时")
        store.update_record(row["id"], quality=quality, price_check={}, **{**steps, **fields})
        return store.get_record(row["id"])

    def test_retry_preview_and_post_use_only_selected_403_listing(self):
        row, other = self.create(), self.create(202)
        url = self.endpoint(row)
        preview = self.client.get(url).json()
        self.assertEqual(preview["address"], row["address"])
        self.assertEqual(preview["budget"], list(BUDGET))
        self.assertTrue(preview["eligible"])
        self.assertFalse(preview["requires_budget"])
        self.assertEqual(preview["phase"], "listing")
        self.assertEqual(store.get_record(row["id"]), row)
        result = self.client.post(url, json={**self.version(row), "source": "crexi",
                                             "listing_url": other["listing_url"], "workers": 6})
        self.assertEqual(result.status_code, 200, result.text)
        self.start.assert_called_once()
        tid, params = self.start.call_args.args
        self.assertEqual(tid, result.json()["task_id"])
        self.assertEqual((params["city"], params["state"], params["source"]), ("Caldwell", "ID", "cityfeet"))
        self.assertEqual((params["workers"], params["target"]), (1, 1))
        self.assertEqual(params["_retry_ticket"].row, row)
        self.assertTrue(params["_retry_ticket"].explicit)
        self.assertIsNone(params["_retry_ticket"].resume)
        self.assertEqual(store.get_record(other["id"]), other)

    def duplicate_pair(self, n=101, other_unit="100"):
        old = self.create(n, conclusion="不通过")
        pending = self.create(n + 1)
        address = f"{n} Main St, Caldwell, ID 83605"
        store.update_record(old["id"], address=address, quality={"unit": other_unit}, price_check={})
        store.update_record(pending["id"], address=address, quality={"unit": "100"}, price_check={})
        return store.get_record(old["id"]), store.get_record(pending["id"])

    def test_merge_only_after_pass(self):
        old, row = self.duplicate_pair()
        decision = {}
        self.assertTrue(store.claim_recovery(row, set(), BUDGET, explicit=True, decision=decision))
        self.assertEqual(store.get_record(old["id"]), old)
        store.update_record(row["id"], step3="pass：核验通过", step4="pass：查重通过",
                            screenshots=[str(store.config.SHOTS_DIR / f"r{row['id']}_photo1.png")])
        self.assertEqual(store.finalize_automatic_pass(row["id"], row["address"], retry=decision), old["id"])
        passed = store.get_record(old["id"])
        self.assertEqual(passed["conclusion"], "通过")
        self.assertEqual(passed["price_history"][-1]["conclusion"], "不通过")
        self.assertEqual(passed["listing_url"], row["listing_url"])
        self.assertEqual(len(passed["screenshots"]), 1)
        self.assertEqual(passed["step3"], "pass：核验通过")
        self.assertEqual(store.get_record(row["id"])["conclusion"], "已收录")

    def test_retry_stops_for_manual_and_passed(self):
        old, row = self.duplicate_pair()
        for fields in (dict(price_check={"manual": True}), dict(conclusion="通过"),
                       dict(conclusion="核查中"), dict(conclusion="待人工")):
            store.update_record(old["id"], **fields)
            self.assertIn(f"#{old['id']}", store.retry_skip_reason(row))
            self.assertFalse(store.claim_recovery(row, set(), BUDGET, explicit=True, decision={}))

    def test_merge_rechecks_edit(self):
        old, row = self.duplicate_pair()
        decision = {}
        self.assertTrue(store.claim_recovery(row, set(), BUDGET, explicit=True, decision=decision))
        store.update_record(old["id"], notes="人工保留")
        self.assertIsNone(store.finalize_automatic_pass(row["id"], row["address"], retry=decision))
        self.assertEqual(store.get_record(old["id"])["notes"], "人工保留")

    def test_distinct_suite_not_archived(self):
        old, row = self.duplicate_pair(other_unit="200")
        store.finalize_automatic_pass(old["id"], old["address"])
        self.assertEqual(store.get_record(row["id"])["conclusion"], "待重试")
        self.assertFalse(store.retry_skip_reason(row))
        self.assertFalse(store.is_known_address(store.retry_address(row)))

    def test_concurrent_pass_reorders_failed_list(self):
        pairs = [self.duplicate_pair(n) for n in (101, 201)]
        decisions = [{}, {}]
        for (_, row), decision in zip(pairs, decisions):
            self.assertTrue(store.claim_recovery(row, set(), BUDGET, explicit=True, decision=decision))
        for (old, row), decision in zip(pairs, decisions):
            self.assertEqual(store.finalize_automatic_pass(row["id"], row["address"], retry=decision), old["id"])

    def test_legacy_budget_is_required_and_never_guessed(self):
        row = self.create(budget=None)
        url, version = self.endpoint(row), self.version(row)
        view = self.client.get(url).json()
        self.assertTrue(view["requires_budget"])
        self.assertIsNone(view["budget"])
        for invalid in ({}, {"price_min": 0}, {"price_max": 5000}, {"price_min": "0", "price_max": 5000},
                        {"price_min": True, "price_max": 5000}, {"price_min": -1, "price_max": 1},
                        {"price_min": 20, "price_max": 20}, {"price_min": 1000, "price_max": 999},
                        {"price_min": 0, "price_max": 10**400}):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.client.post(url, json={**version, **invalid}).status_code, 400)
        self.start.assert_not_called()
        response = self.client.post(url, json={**version, "price_min": 0, "price_max": 3650})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["budget"], [0, 3650])
        self.assertEqual(store.get_record(row["id"]), row)

    def test_same_second_edit_invalidates_confirmation_before_launch_and_before_claim(self):
        row = self.create()
        url, version = self.endpoint(row), self.version(row)
        self.assertEqual(self.client.post(url, json={"expected_created_at": row["created_at"]}).status_code, 400)
        self.assertEqual(self.client.post(url, json=dict(version, expected_created_at="other")).status_code, 409)
        store.update_record(row["id"], notes="改过资料")
        current = store.get_record(row["id"])
        self.assertEqual(current["created_at"], row["created_at"])
        self.assertEqual(self.client.post(url, json=version).status_code, 409)
        self.start.assert_not_called()
        self.assertFalse(store.claim_recovery(row, set(), BUDGET, explicit=True))
        self.assertEqual(store.get_record(row["id"]), current)
        self.assertEqual(self.client.get("/api/records/999999/retry").status_code, 404)
        self.assertEqual(self.client.post("/api/records/999999/retry", json=version).status_code, 404)

    def test_each_busy_operation_blocks_without_modifying_retry(self):
        row = self.create()
        url, version = self.endpoint(row), self.version(row)
        for busy in (patch.object(run, "task_running", return_value=True),
                     patch.object(run.address_evidence, "running", return_value=True),
                     run._email_record_lock):
            with busy:
                self.assertEqual(self.client.post(url, json=version).status_code, 409)
        self.start.assert_not_called()
        self.assertEqual(store.get_record(row["id"]), row)
        active = pipeline.TaskRunner("retry-busy", record_retry.prepare(row)["params"])
        with patch.object(run, "active_task", return_value=("retry-busy", active)):
            self.assertIn("单条重试", run._claim_email())
        self.assertFalse(run._email_record_lock.locked())

    def test_two_workers_claim_the_same_snapshot_only_once(self):
        row = self.create(notes="详情页 HTTP 403")
        other = self.create(202)
        barrier = threading.Barrier(2)

        def claim():
            barrier.wait(timeout=3)
            return store.claim_recovery(row, set(), BUDGET, explicit=True)

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(claim) for _ in range(2)]
            self.assertCountEqual([job.result(timeout=5) for job in jobs], [True, False])
        current = store.get_record(row["id"])
        self.assertEqual(current["conclusion"], "核查中")
        old, = current["price_history"]
        for key in ("id", "source", "address", "listing_url", "notes", "conclusion", "step1"):
            self.assertEqual(old[key], row[key])
        self.assertEqual(current["quality"]["retry_context"]["budget"], list(BUDGET))
        self.assertEqual(store.get_record(other["id"]), other)
        self.assertEqual(len(store.list_records()), 2)

    def test_legacy_rows_survive_initialization_and_cannot_be_claimed(self):
        manual = self.create(conclusion="待人工", budget=None, step1="")
        check = self.create(202, conclusion="待核查", budget=None,
                            price_check={"budget": list(BUDGET), "monthly": [], "review_after": 1})
        reviewed = self.create(303, reviewed=1, price_check={"manual": True, "retry34": True})
        self.assertTrue(reviewed["retry34"])
        store.init_db()
        for row in (manual, check, reviewed):
            self.assertEqual(store.get_record(row["id"]), row)
            self.assertFalse(record_retry.plan(row)["eligible"])
            self.assertEqual(self.client.post(self.endpoint(row), json=self.version(row)).status_code, 409)
            for explicit in (True, False):
                self.assertFalse(store.claim_recovery(row, set(), BUDGET, explicit=explicit))
            self.assertTrue(store.has_record_for_address(row["address"], row["listing_url"], budget=(0, 9000)))
        self.assertEqual(list(recovery.due("Caldwell", "ID", BUDGET, ["cityfeet"], record_retry.DOMAINS)), [])
        self.start.assert_not_called()
        self.assertEqual(store.count_known(), 0)

    def test_removed_manual_endpoints_cannot_change_status_or_create_known_address(self):
        row = self.create()
        url = f"/api/records/{row['id']}"
        self.assertEqual(self.client.post("/api/records", json={"address": "ignored"}).status_code, 410)
        for fields in ({"manual_review": True}, {"reviewed": 1}, {"conclusion": "通过"}):
            self.assertEqual(self.client.put(url, json=fields).status_code, 410)
        self.assertEqual(self.client.post(url + "/recheck34").status_code, 410)
        self.start.assert_not_called()
        status = self.client.get("/api/status").json()
        self.assertIs(status["recheck_running"], False)
        self.assertIsNone(status["recheck_record_id"])
        self.assertEqual(store.get_record(row["id"]), row)
        self.assertEqual(store.count_known(), 0)
        self.assertEqual(self.client.put(url, json={"notes": "普通编辑"}).status_code, 200)
        self.assertEqual(store.get_record(row["id"])["conclusion"], "待重试")
        working = self.create(202, conclusion="核查中")
        self.assertEqual(self.client.put(f"/api/records/{working['id']}", json={"notes": "X"}).status_code, 409)

    def test_verified_price_and_address_resume_only_missing_steps(self):
        for n, missing in ((101, "step4"), (202, "step3")):
            with self.subTest(missing=missing):
                row = self.verified(n, step3="suspect：连接超时" if missing == "step3" else "pass：同楼办公",
                                    step4="suspect：连接超时" if missing == "step4" else "pass：找到 5 家公司")
                result = self.client.post(self.endpoint(row), json=self.version(row))
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.json()["phase"], "verify34")
                self.assertEqual(result.json()["budget"], list(BUDGET))
                params = self.start.call_args.args[1]
                runner = pipeline.TaskRunner("retry-offline", params)
                pipeline.streetview.check_street_view.reset_mock()
                pipeline.opencorporates.check_duplicates.reset_mock()
                with patch.object(pipeline.cityfeet, "search_candidates") as search, \
                        patch.object(pipeline.cityfeet, "fetch_broker_info") as detail, \
                        patch.object(pipeline.email_enrich, "after_pass") as paid, \
                        patch.object(pipeline.recovery, "due") as due:
                    runner.run()
                self.assertEqual(runner.approved, 1, str(runner.history)[-1800:])
                search.assert_not_called()
                detail.assert_not_called()
                due.assert_not_called()
                paid.assert_not_called()
                pipeline.smarty.verify_address.assert_not_called()
                self.assertEqual(pipeline.streetview.check_street_view.call_count, int(missing == "step3"))
                self.assertEqual(pipeline.opencorporates.check_duplicates.call_count, int(missing == "step4"))
                after = store.get_record(row["id"])
                self.assertEqual(after["conclusion"], "通过")
                self.assertEqual(after["step2"], row["step2"])
                self.assertEqual(after["price_history"][-1]["conclusion"], "待重试")

    def test_stop_after_last_check_still_finishes_only_completed_records(self):
        for n, count, photos, expected in ((310, 0, 3, "通过"), (311, None, 3, "待重试"),
                                            (312, 1, 2, "待重试"), (313, 6, 3, "不通过")):
            row = self.verified(n)
            runner = pipeline.TaskRunner("stop-finish", record_retry.prepare(row)["params"])
            def finish(*args, **kwargs):
                runner.stopped = True
                if count is None:
                    return dict(status="suspect", message="查重超时", screenshot="")
                return dict(status="pass" if count <= 5 else "fail",
                            message=f"Found {count} companies", screenshot="")
            with patch.object(pipeline.opencorporates, "check_duplicates", side_effect=finish) as oc, \
                    patch.object(pipeline, "_approval_photo_count", return_value=photos), \
                    patch.object(pipeline.email_enrich, "after_pass") as email:
                runner.run()
            oc.assert_called_once()
            email.assert_not_called()
            pipeline.streetview.check_street_view.assert_not_called()
            pipeline.smarty.verify_address.assert_not_called()
            self.assertEqual(store.get_record(row["id"])["conclusion"], expected, str(runner.history)[-900:])
            self.assertEqual(store.is_known_address(row["address"]), expected == "通过")
            self.assertEqual(runner.approved, int(expected == "通过"))

    def test_bound_results_reuse_only_matching_steps(self):
        row = self.verified(321, step4="pass：Found 0 companies")
        evidence = dict(address=row["address"], listing_url=row["listing_url"],
                        street=dict(status="pass", message="同楼办公"),
                        duplicates=dict(status="pass", message="Found 0 companies"))
        row["quality"]["verification"] = evidence
        for key, value in (("address", "different"), ("listing_url", "different"),
                           ("duplicates", None), ("street", None)):
            row["quality"]["verification"] = dict(evidence, **{key: value})
            resume = record_retry.prepare(row)["ticket"].resume
            self.assertEqual(bool(resume["reuse_r3"]), key == "duplicates")
            self.assertEqual(bool(resume["reuse_r4"]), key == "street")
        for malformed in ({}, None, "invalid"):
            row["quality"]["verification"] = malformed
            resume = record_retry.prepare(row)["ticket"].resume
            self.assertIsNone(resume["reuse_r3"])
            self.assertIsNone(resume["reuse_r4"])
        row["quality"]["verification"] = evidence
        for key in ("step3", "step4"):
            resume = record_retry.prepare(dict(row, **{key:row[key] + "（已修改）"}))["ticket"].resume
            self.assertIsNone(resume["reuse_r" + key[-1]])

    def test_invalid_or_conflicting_checkpoint_never_skips_verification(self):
        row = self.verified()
        for update in ({"terms": ["invalid"]}, {"listing": False}, {"listing": {}},
                       {"terms": {"base_monthly": 8200, "area_sf": 100}}, {"evidence_address": "Other"}):
            bad = dict(row, quality={**row["quality"], **update})
            self.assertEqual(record_retry.plan(bad)["phase"], "listing")
        for bad in (dict(row, listing_url="https://www.cityfeet.com.example.invalid/listing"),
                    dict(row, listing_url="https://example.invalid@cityfeet.com/listing"),
                    dict(row, step4="fail：公司数量超标"), dict(row, step3="fail：地址不符"),
                    dict(row, quality={**row["quality"], "conflicts": ["套间冲突"]})):
            self.assertFalse(record_retry.plan(bad)["eligible"])
        self.assertFalse(record_retry.valid_budget([0, float("inf")]))
        self.assertFalse(record_retry.valid_budget([float("nan"), 5000]))

    def test_bad_evidence_and_explicit_conflicts_block_before_starting(self):
        row = self.verified()
        quality = row["quality"]
        bad = [{"business": ["invalid"]}, {"business": {"status": "fail"}},
               {"terms": '{"base_monthly":1300,"area_sf":750,"office_status":"office"}'},
               {"listing": ["invalid"]}]
        for field in ({"office_status": "bad_status"}, {"office_status": "exclude"},
                      {"availability": "unavailable"}, {"conflicts": ["报价冲突"]}):
            bad.append({"terms": {**quality["terms"], **field}})
        for update in bad:
            with self.subTest(update=update):
                store.update_record(row["id"], quality={**quality, **update})
                url = self.endpoint(row)
                self.assertFalse(self.client.get(url).json()["eligible"])
                self.assertEqual(self.client.post(url, json=self.version(row)).status_code, 409)
        self.start.assert_not_called()
        for step4 in ("pass：找到 6 家公司", "pass：Found 1,250 companies"):
            self.assertFalse(record_retry.plan(dict(row, step4=step4))["eligible"])
        mismatched = dict(row, address="101 Main St Ste 102, Caldwell, ID 83605",
                          quality={**quality, "unit": "101"})
        self.assertFalse(record_retry.plan(mismatched)["eligible"])
        for unknown in ("pass：未保存公司数", "pass：Found , companies"):
            old = record_retry.prepare(dict(row, step4=unknown))
            self.assertIsNone(old["ticket"].resume["reuse_r4"])

    def test_editing_agent_cannot_clear_uncertain_smarty_delivery(self):
        row = self.create(quality={"smarty_checks": [{"kind": "uncertain_delivery"}]})
        url = self.endpoint(row)
        self.assertFalse(self.client.get(url).json()["eligible"])
        resp = self.client.put(f"/api/records/{row['id']}", json={"agent": "Alex Example"})
        self.assertEqual(resp.status_code, 200, resp.text)
        after = store.get_record(row["id"])
        self.assertEqual(after["agent"], "Alex Example")
        self.assertTrue(after["quality"]["retry_context"]["smarty_delivery_uncertain"])
        self.assertEqual(self.client.post(url, json=self.version(after)).status_code, 409)
        self.start.assert_not_called()

    def test_edits_respect_smarty_cooldown_until_deadline(self):
        deadline = time.time() + 300
        for n, edit in enumerate(({"agent": "Alex Example"}, {"notes": "补充备注"}), 101):
            with self.subTest(edit=edit):
                row = self.create(n, quality={"smarty_checks": [{"kind": "rate_limit"}]},
                                  price_check={"smarty_resume": {"after": deadline,
                                      "budget": list(BUDGET), "expires": deadline + 3600}})
                url = self.endpoint(row)
                self.assertFalse(self.client.get(url).json()["eligible"])
                response = self.client.put(f"/api/records/{row['id']}", json=edit)
                self.assertEqual(response.status_code, 200, response.text)
                latest = store.get_record(row["id"])
                self.assertEqual(self.client.post(url, json=self.version(latest)).status_code, 409)
                with patch.object(record_retry.time, "time", return_value=deadline + 1):
                    self.assertTrue(record_retry.plan(latest)["eligible"])
        self.start.assert_not_called()

    def test_smarty_resume_protects_delivery_rate_limit_and_selected_suite(self):
        row = self.verified(step2="warn：套间连接失败", step3="", step4="")
        checkpoint = dict(budget=list(BUDGET), suite=True, photo_listing=False,
                          after=time.time() + 300, expires=time.time() + 3600)
        def request(kind):
            return dict(row, price_check={"smarty_resume": checkpoint},
                        quality={**row["quality"], "unit": "101", "smarty_checks": [{"kind": kind}]})
        for kind in ("uncertain_delivery", "rate_limit"):
            self.assertFalse(record_retry.plan(request(kind))["eligible"])
        checkpoint["after"] = 1
        prepared = record_retry.prepare(request("network"))
        self.assertEqual(prepared["plan"]["phase"], "smarty")
        resume = prepared["ticket"].resume
        self.assertFalse(resume["skip_smarty"])
        self.assertTrue(resume["suite"])
        self.assertFalse(resume["photo_listing"])
