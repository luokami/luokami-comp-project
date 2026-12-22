"""四状态准入及单记录重试，使用隔离 SQLite 和离线步骤替身。"""
import unittest
from unittest.mock import patch

import tests
from tests import test_listing_pipeline as fixtures
from server import pipeline, record_retry, store


ADDRESS = "123 Example St Ste 101, Birmingham, AL 35203"
OC_PASS = dict(status="pass", message="Found 5 companies ≤ 5，查重通过")
SUSPECT = dict(status="suspect", message="AI 判定=suspect 树木遮挡",
               detail={"conclusion": "suspect"})
CLEAR = dict(status="pass", message="AI 判定=pass 一张清晰角度基本对应",
             detail={"conclusion": "pass", "valid_views": [2], "best_view": 2,
                     "listing_use": "unknown"})


class FourStatusPipelineTests(unittest.TestCase):
    run_listing = fixtures.ListingPipelineTests.run_listing

    def setUp(self):
        fixtures.ListingPipelineTests.setUp(self)
        self.enterContext(patch.object(pipeline.email_enrich, "after_pass"))
        pipeline.smarty.verify_address.return_value = dict(
            status="pass", message="双绿", standard_address=ADDRESS)
        pipeline.opencorporates.check_duplicates.return_value = OC_PASS

    def listing(self, street=SUSPECT, use="Office", monthly=1250):
        pipeline.streetview.check_street_view.return_value = street
        return self.run_listing("commercialcafe", dict(
            spaces=[fixtures.suite(101, 800, monthly, use_type=use)]),
            phone="205-555-0134", email="avery@example.org")

    def test_completed_uncertain_comparison_is_rejected_without_archiving(self):
        row = self.listing()
        self.assertEqual(row["conclusion"], "不通过", row["notes"])
        self.assertEqual(row["step3"], "suspect：" + SUSPECT["message"])
        self.assertIn("无法确认同楼", row["notes"])
        self.assertNotIn("visual_acceptance", row["quality"])
        self.assertIsNone(row["quality"]["verification"]["street"])
        self.assertEqual(store.count_known(), 0)

    def test_one_clear_matching_view_passes_despite_other_obstructed_angles(self):
        street = dict(CLEAR, detail={**CLEAR["detail"], "view_checks": [
            {"view": 1, "scene": "blocked"}, {"view": 2, "scene": "facade"},
            {"view": 3, "scene": "road"}]},
            business={"status": "pass", "coverage": "partial"})
        row = self.listing(street)
        self.assertEqual(row["conclusion"], "通过", row["notes"])
        self.assertEqual(store.count_known(), 1)

    def test_downgraded_conflicts_and_independent_failures_never_pass(self):
        for detail in ({"visible_number": "999"}, {"source_numbers": ["222", "999"]},
                       {"reason": "外观有差异，但街景未读到目标门牌，可能拍到邻楼，需人工复核"},
                       {"listing_use": "non_office"}, {"conclusion": "reject"}):
            with self.subTest(detail=detail):
                r3 = dict(SUSPECT, detail={**SUSPECT["detail"], **detail})
                self.assertEqual(pipeline._visual_decision(ADDRESS, r3, OC_PASS)[0], "不通过")
        for r3, r4 in ((dict(SUSPECT, status="fail"), OC_PASS),
                       (dict(SUSPECT, business={"status": "fail"}), OC_PASS),
                       (dict(SUSPECT, business={"status": "suspect", "reason": "经营疑点"}), OC_PASS),
                       (SUSPECT, dict(status="fail", message="Found 6 companies > 5")),
                       (SUSPECT, dict(status="pass", message="Found 7 companies ≤ 10"))):
            with self.subTest(street=r3, duplicates=r4):
                self.assertEqual(pipeline._visual_decision(ADDRESS, r3, r4, office_verified=True)[0], "不通过")

    def test_wrong_house_number_cannot_pass_finalization(self):
        row = self.listing(dict(SUSPECT, detail=dict(conclusion="suspect", visible_number="999")))
        self.assertEqual(row["conclusion"], "不通过")
        self.assertIn("门牌", row["notes"])
        self.assertEqual(store.count_known(), 0)

    def test_no_photo_business_warning_requires_office_and_completed_comparison(self):
        result = dict(SUSPECT, message="经营核查 缺少挂牌原图 | 街景未核实目标门牌",
                      business=dict(status="suspect", reason="缺少挂牌原图，不能确认同楼经营状态"))
        self.assertEqual(pipeline._visual_decision(ADDRESS, result, OC_PASS)[0], "不通过")
        failed = dict(result, message="经营核查 缺少挂牌原图 | DeepSeek 对比调用失败: timeout")
        self.assertEqual(pipeline._visual_decision(ADDRESS, failed, OC_PASS, office_verified=True)[0], "待重试")
        self.assertEqual(self.listing(result)["conclusion"], "不通过")

    def test_no_visual_office_evidence_does_not_skip_use_gate(self):
        row = self.listing(CLEAR, use="Office / Retail")
        self.assertEqual(row["conclusion"], "不通过")
        self.assertIn("用途证据", row["notes"])

    def test_over_budget_never_reaches_street_or_smarty(self):
        row = self.listing(monthly=2200)
        self.assertEqual(row["conclusion"], "不通过")
        pipeline.smarty.verify_address.assert_not_called()
        pipeline.streetview.check_street_view.assert_not_called()

    def test_final_same_suite_conflict_still_blocks_uncertain_visual(self):
        def late_conflict(evidence, peers):
            if pipeline.streetview.check_street_view.called:
                evidence.conflicts.append("同套间报价冲突")

        with patch.object(pipeline.Evidence, "compare", late_conflict):
            row = self.listing(CLEAR)
        self.assertEqual(row["conclusion"], "不通过")
        self.assertIn("同套间报价冲突", row["notes"])
        self.assertEqual(store.count_known(), 0)

    def retry(self, row, phase="verify34", listing_detail=None):
        self.assertEqual(row["conclusion"], "待重试", row["notes"])
        pipeline.streetview.check_street_view.return_value = CLEAR
        unrelated = store.insert_record(dict(address="95 Other St, Birmingham, AL 35203",
                                              source="crexi", conclusion="核查中"))
        old = store.get_record(unrelated)
        params = record_retry.prepare(store.get_record(row["id"]), (300.5, 1500.5))["params"]
        self.assertEqual(params["_retry_phase"], phase)
        runner = pipeline.TaskRunner("only-one", params)
        with patch.object(pipeline.commercialcafe, "search_candidates") as search, \
                patch.object(pipeline.commercialcafe, "candidates_from_urls") as urls, \
                patch.object(pipeline.commercialcafe, "fetch_broker_info", return_value=listing_detail) as detail, \
                patch.object(pipeline.recovery, "due") as due:
            runner.run()
        for method in (search, urls, due):
            method.assert_not_called()
        if listing_detail:
            detail.assert_called_once_with(row["listing_url"])
        else:
            detail.assert_not_called()
        self.assertEqual(store.get_record(unrelated), old)
        current = store.get_record(row["id"])
        self.assertEqual(current["conclusion"], "通过", runner.history)
        self.assertEqual(current["quality"]["retry_context"]["budget"], [300.5, 1500.5])
        self.assertEqual(current["price_history"][-1]["id"], row["id"])
        self.assertEqual(current["price_history"][-1]["conclusion"], "待重试")
        self.assertEqual(runner.processed, 1)
        self.assertEqual(runner.approved, 1)
        self.assertEqual(store.count_known(), 1)
        return current

    def test_retry_oc_only_keeps_ai_confirmed_office(self):
        pipeline.opencorporates.check_duplicates.side_effect = [TimeoutError(), OC_PASS]
        result = dict(status="pass", message="AI 判定=pass", detail=dict(listing_use="office"))
        row = self.listing(result, use="Flex")
        self.assertEqual(row["quality"]["verification"]["street"], result)
        current = self.retry(row)
        self.assertEqual(current["step2"], row["step2"])
        self.assertEqual(current["step3"], row["step3"])
        pipeline.smarty.verify_address.assert_called_once()
        pipeline.streetview.check_street_view.assert_called_once()
        self.assertEqual(pipeline.opencorporates.check_duplicates.call_count, 2)

    def test_retry_after_oc_failure_recaptures_uncertain_street(self):
        pipeline.opencorporates.check_duplicates.side_effect = [TimeoutError(), OC_PASS]
        row = self.listing()
        # 兼容以前把 suspect 存为可复用证据的历史断点。
        saved = dict(row["quality"]["verification"], street=SUSPECT)
        store.update_record(row["id"], quality=dict(row["quality"], verification=saved))
        current = self.retry(row)
        self.assertNotEqual(current["step3"], row["step3"])
        self.assertNotIn("visual_acceptance", current["quality"])
        pipeline.smarty.verify_address.assert_called_once()
        self.assertEqual(pipeline.streetview.check_street_view.call_count, 2)

    def test_retry_street_only_after_technical_failure(self):
        row = self.listing(dict(status="suspect", message="DeepSeek 对比调用失败: timeout"))
        self.assertIsNone(row["quality"]["verification"]["street"])
        pipeline.streetview.check_street_view.return_value = SUSPECT
        self.retry(row)
        pipeline.smarty.verify_address.assert_called_once()
        pipeline.opencorporates.check_duplicates.assert_called_once()
        self.assertEqual(pipeline.streetview.check_street_view.call_count, 2)

    def test_retry_smarty_reuses_listing_and_does_not_repeat_prescreen(self):
        pending = dict(status="suspect", message="连接中断",
                       smarty_retry=dict(kind="network", attempts=3, retryable=True))
        with patch.object(pipeline.smarty_retry, "verify_address", return_value=pending):
            row = self.listing()
        pipeline.streetview.check_street_view.assert_not_called()
        with patch.object(record_retry, "time") as clock:
            clock.time.return_value = pipeline.time.time() + 120
            self.retry(row, "smarty")
        pipeline.smarty.verify_address.assert_called_once()
        pipeline.deepseek_client.check_office_photos.assert_not_called()
        pipeline.streetview.check_street_view.assert_called_once()
        pipeline.opencorporates.check_duplicates.assert_called_once()

    def test_retry_listing_reads_only_original_url_and_reuses_id(self):
        address = "123 Example St, Birmingham, AL 35203"
        rid = store.insert_record(dict(address=address, source="commercialcafe",
            listing_url="https://www.commercialcafe.com/listing/offline",
            conclusion="待重试"))
        store.update_record(rid, notes="HTTP 403")
        detail = dict(address=address, spaces=[fixtures.suite(101, 800, 1500.25, use_type="Office")],
                      agent="Avery Reed", phone="205-555-0134", email="avery@example.org")
        current = self.retry(store.get_record(rid), "listing", detail)
        self.assertEqual(current["price_history"][-1]["notes"], "HTTP 403")
        pipeline.smarty.verify_address.assert_called_once()
        pipeline.streetview.check_street_view.assert_called_once()
        pipeline.opencorporates.check_duplicates.assert_called_once()

    def test_interrupted_retry_retains_successful_steps_for_next_attempt(self):
        row = self.listing(dict(status="suspect", message="DeepSeek 对比调用失败: timeout"))
        params = record_retry.prepare(store.get_record(row["id"]))["params"]
        runner = pipeline.TaskRunner("interrupted", params)
        with patch.object(pipeline.browser, "submit", side_effect=RuntimeError("interrupted")):
            runner.run()
        interrupted = store.get_record(row["id"])
        self.assertEqual(interrupted["conclusion"], "待重试")
        self.assertEqual(interrupted["step2"], row["step2"])
        self.assertEqual(interrupted["step4"], row["step4"])
        pipeline.streetview.check_street_view.return_value = SUSPECT
        self.retry(interrupted)
        pipeline.smarty.verify_address.assert_called_once()
        pipeline.opencorporates.check_duplicates.assert_called_once()
