"""Offline regression checks for unfinished checks and uncertain quotes on new listings."""
import unittest
from unittest.mock import patch

import tests
from tests import test_budget_retry as fx
from tests.test_listing_pipeline import suite
from server import pipeline, record_retry, store


def result(status="pass", message="offline"):
    return {"status": status, "message": message, "screenshot": ""}


class FutureChecks(unittest.TestCase):
    def setUp(self):
        self.case = fx.BudgetRetryTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()

    def retry_selected(self, row):
        ready = record_retry.prepare(store.get_record(row["id"]))
        pipeline.TaskRunner("retry-selected", ready["params"]).run()
        return store.list_records()[0]

    def retry_after(self, service, response):
        service.return_value = response
        row = self.case.initial(budget=4000)
        self.assertEqual(row["conclusion"], "待重试")
        self.assertFalse(store.is_failed_address(row["address"])[0])
        self.assertEqual(store.count_known(), 0)
        self.assertEqual(store.records_stats()["待重试"], 1)
        service.return_value = result()
        if service is pipeline.streetview.check_street_view:
            service.return_value["detail"] = {"listing_use": "office"}
        final = self.retry_selected(row)
        self.assertEqual(final["id"], row["id"])
        self.assertEqual(final["conclusion"], "通过")
        self.assertEqual(final["price_history"][0]["notes"], row["notes"])
        self.assertEqual(service.call_count, 2)
        self.assertEqual(self.case.rerun(high=4000), final)
        self.assertEqual(service.call_count, 2)

    def test_missing_key_retries_same_budget(self):
        self.retry_after(pipeline.smarty.verify_address, result("suspect", "未配置 Smarty 密钥"))

    def test_quota_retries_after_recovery(self):
        self.retry_after(pipeline.smarty.verify_address, result("quota", "额度耗尽"))

    def test_street_render_error_retries(self):
        self.retry_after(pipeline.streetview.check_street_view, result("suspect", "街景未完成渲染"))

    def test_company_timeout_retries(self):
        self.retry_after(pipeline.opencorporates.check_duplicates, result("suspect", "请求超时"))

    def test_suite_channel_error_does_not_reject_unit(self):
        verify = pipeline.smarty.verify_address
        verify.side_effect = [result("fail", "Missing suite"), result("suspect", "超时")]
        row = self.case.initial(budget=4000)
        self.assertEqual(row["conclusion"], "待重试")
        self.assertIn("套间验证未完成", row["step2"])
        verify.side_effect = None
        self.assertEqual(self.retry_selected(row)["conclusion"], "通过")

    def test_definite_company_excess_rejects_even_when_streetview_unfinished(self):
        pipeline.streetview.check_street_view.return_value = result("suspect", "未完成渲染")
        pipeline.opencorporates.check_duplicates.return_value = result("fail", "公司数超标")
        row = self.case.initial(budget=4000)
        self.assertEqual(row["conclusion"], "不通过")
        self.assertEqual(self.case.rerun(high=5000), row)
        pipeline.smarty.verify_address.assert_called_once()

    def test_completed_visual_uncertainty_rejects_without_manual_review(self):
        visual = result("suspect", "AI 判定=suspect 证据不足")
        visual["detail"] = {"listing_use": "office", "conclusion": "suspect"}
        pipeline.streetview.check_street_view.return_value = visual
        pipeline.opencorporates.check_duplicates.return_value = result("pass", "Found 5 companies")
        row = self.case.initial(budget=4000)
        self.assertEqual(row["conclusion"], "不通过")
        self.assertIn("suspect", row["step3"])
        self.assertIn("证据不足", row["notes"])
        self.assertNotIn("visual_acceptance", row["quality"])
        self.assertEqual(store.count_known(), 0)
        self.assertEqual(self.case.rerun(high=4000), row)

    def test_manual_override_prevents_reclaim(self):
        pipeline.smarty.verify_address.return_value = result("suspect", "超时")
        row = self.case.initial(budget=4000)
        store.update_record(row["id"], notes="人工保留")
        self.assertEqual(self.case.rerun(high=4000)["notes"], "人工保留")
        pipeline.smarty.verify_address.assert_called_once()

    def test_restart_releases_interrupted_job_but_not_old_rejections(self):
        rid = self.case.legacy(notes="Smarty 额度耗尽，未完成验证")
        old = store.get_record(rid)
        fields = dict(address="2 Test St, Birmingham, AL", source="crexi",
                      listing_url="https://www.crexi.com/lease/properties/2")
        fresh = store.insert_record(fields, budget=(0, 2000))
        store.update_record(fresh, step2="pass", notes="采用套间 A")
        store.init_db()
        self.assertEqual(store.get_record(rid), old)
        self.assertEqual(store.get_record(fresh)["conclusion"], "待重试")
        self.assertEqual(store.insert_record(fields, budget=(0, 2000)), fresh)

    def test_filtered_id_does_not_select_another_record(self):
        self.case.legacy(address="5 Other St, Birmingham, AL", listing_url="")
        rid = store.insert_record(dict(source="cityfeet", address=fx.ADDRESS, conclusion="待核查"))
        row = store.get_record(rid)
        self.assertEqual(row["conclusion"], "待核查")
        self.assertEqual(store.resolve_record_ids(str(row["id"]), "待核查"), [row["id"]])
        self.assertFalse(store.resolve_record_ids("1", "待核查"))

    def run_card(self, source, price, area, detail=None, copies=1, workers=1):
        feed, _, domain = pipeline.feed_of(source)
        url = "https://www." + domain + "/listing/offline"
        card = dict(address="123 Example St, Birmingham, AL 35203", source=source,
                    price=price, area=area, spaces=[], listing_url=url)
        runner = pipeline.TaskRunner("offline", dict(city="Birmingham", state="AL", source=source,
            price_min=0, price_max=5000, workers=workers, target=1, listing_urls=url))
        cards = [dict(card) for _ in range(copies)]
        with patch.object(feed, "candidates_from_urls", return_value=dict(candidates=cards)), \
             patch.object(feed, "fetch_broker_info", return_value=detail or {}):
            runner.run()
        rows = store.list_records()
        self.assertEqual(len(rows), 1)
        return rows[0]

    def check_range(self, source):
        self.case.lookup_suites.return_value = {"spaces": [suite(300, 1055, 1100)]}
        row = self.run_card(source, "$54.00 - $63.00 USD/SF/YR", "1055",
                            {"price": "$54.00 USD/SF/YR", "area": "1055"})
        self.assertEqual(row["conclusion"], "不通过")
        self.assertIn("$63.00", row["price"])
        self.case.lookup_suites.assert_not_called()
        pipeline.smarty.verify_address.assert_not_called()

    def test_loopnet_range(self):
        self.check_range("loopnet")

    def test_cityfeet_range(self):
        self.check_range("cityfeet")

    def test_cityfeet_may_use_confirmed_unit(self):
        row = self.run_card("cityfeet", "$54 - $63 USD/SF/YR", "1055",
                            {"spaces": [suite(301, 1055, 4747.50)]})
        self.assertEqual(row["conclusion"], "通过")
        self.assertIn("301", row["price"])

    def test_cityfeet_detail_cannot_borrow_card_area(self):
        row = self.run_card("cityfeet", "", "1055", {"price": "$54 USD/SF/YR"})
        self.assertEqual(row["conclusion"], "不通过")
        pipeline.smarty.verify_address.assert_not_called()

    def test_repeated_urls_one_attempt_per_task(self):
        pipeline.smarty.verify_address.return_value = result("suspect", "超时")
        for workers in (1, 3):
            row = self.run_card("cityfeet", "$1,500/MO", "1055", copies=8, workers=workers)
            self.assertEqual(row["conclusion"], "待重试")
            pipeline.smarty.verify_address.assert_called_once()
            pipeline.smarty.verify_address.reset_mock()


    def test_cityfeet_cannot_pass_with_unavailable_detail(self):
        from server.steps import listing_access
        for status in [403, 429, 503, None]:
            detail = (listing_access.check_access("CityFeet", status, "", "") if status else
                      listing_access.navigation_error("CityFeet", TimeoutError()))
            row = self.run_card("cityfeet", "$1,200/MO", "1055", detail)
            self.assertEqual(row["conclusion"], "待重试")
        pipeline.smarty.verify_address.assert_not_called()
        row = self.run_card("cityfeet", "$1,200/MO", "1055", {"not_found": True})
        self.assertEqual(row["conclusion"], "不通过")
        pipeline.smarty.verify_address.assert_not_called()

    def test_same_rate_with_area_confirmed_together_on_detail(self):
        row = self.run_card("cityfeet", "$12/SF/YR", "", {"price": "$12/SF/YR", "area": "1055"})
        self.assertEqual(row["conclusion"], "通过")

    def test_unverified_detail_address_is_retryable(self):
        for source in ("commercialsearch", "cbre"):
            row = self.run_card(source, "$1,200/MO", "1055", {"unverified_address": True})
            self.assertEqual(row["conclusion"], "待重试")
        pipeline.smarty.verify_address.assert_not_called()

    def test_confirmed_crexi_api_suite_kept_on_contact_timeout(self):
        row = fx.office.fixtures.ListingPipelineTests.run_listing(
            self, "crexi", {"status": "fail"}, spaces=[suite(101, 800, 1250)])
        self.assertEqual(row["conclusion"], "通过")

    def test_detail_navigation_exceptions_are_not_undisclosed_quotes(self):
        from unittest.mock import Mock
        from tests.test_cbre_pipeline import _LOCAL
        for src in ("crexi", "commercialcafe", "cbre", "officespace"):
            feed, _, domain = pipeline.feed_of(src)
            url = fx.URL if src == "officespace" else f"https://www.{domain}/listing/abc"
            if src == "cbre":
                with patch.object(feed, "browser"), patch.object(feed, "_open", side_effect=TimeoutError()):
                    self.assertEqual(feed.fetch_broker_info(_LOCAL).get("status"), "fail")
                continue
            with self.subTest(source=src), patch.object(feed, "browser") as browser:
                browser.new_page.return_value = browser.new_page_in.return_value = Mock(url=url)
                browser.goto_retry.side_effect = TimeoutError()
                self.assertEqual(feed.fetch_broker_info(url).get("status"), "fail")


    def test_crexi_redirect_does_not_override_expired_listing(self):
        row = fx.office.fixtures.ListingPipelineTests.run_listing(
            self, "crexi", {"gone": True}, spaces=[suite(101, 800, 1250)])
        self.assertEqual(row["conclusion"], "不通过")
        pipeline.smarty.verify_address.assert_not_called()

    def test_reviewed_flag_cannot_skip_smarty(self):
        pipeline.smarty.verify_address.return_value = result("suspect", "未配置密钥")
        row = self.case.initial(budget=4000)
        store.update_record(row["id"], reviewed=1)
        reviewed = store.get_record(row["id"])
        self.assertFalse(record_retry.plan(reviewed)["eligible"])
        self.assertFalse(reviewed["retry34"])
        self.assertEqual(store.count_known(), 0)

    def test_missing_street_response_retries_only_unfinished_step(self):
        street = pipeline.streetview.check_street_view
        success = street.return_value
        street.return_value = None
        row = fx.office.OfficeSpacePipelineTests.run_office(
            self.case, fx.TERMS, budget=4000, unit="N", detail_unit="N")
        self.assertEqual(row["conclusion"], "待重试")
        self.assertEqual(store.count_known(), 0)
        ready = record_retry.prepare(store.get_record(row["id"]))
        self.assertEqual(ready["plan"]["phase"], "verify34")
        self.assertEqual(ready["plan"]["budget"], [500, 4000])
        street.return_value = success
        pipeline.TaskRunner("retry-street", ready["params"]).run()
        final = store.get_record(row["id"])
        self.assertEqual(final["conclusion"], "通过", final["notes"])
        self.assertFalse(final["retry34"])
        self.assertEqual(street.call_count, 2)
        pipeline.smarty.verify_address.assert_called_once()
        pipeline.opencorporates.check_duplicates.assert_called_once()

    def test_startup_does_not_shuffle_existing_display_numbers(self):
        first = self.case.legacy()
        second = self.case.legacy(address="2 Other St, Birmingham, AL", listing_url="")
        store.update_record(first, conclusion="待人工", notes="人工核对")
        store.update_record(first, conclusion="不通过", notes="人工排除")
        before = store.list_records()
        self.assertEqual(store.get_record(second)["seq_fail"], 1)
        store.init_db()
        self.assertEqual(store.list_records(), before)
