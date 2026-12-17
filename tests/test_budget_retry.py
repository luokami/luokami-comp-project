"""Budget changes must reopen only price rejections, preserving one current listing."""
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import tests
from tests import test_backup_pipeline as office
from server import pipeline, store


ADDRESS = "3075 John Hawkins Pkwy, Birmingham, AL 35244"
URL = "https://www.officespace.com/al/birmingham/1234567-3075-john-hawkins-pkwy"
LEGACY = "所有套间均超预算：最小 Suite N 2250 SF ≈ $3,375/月（要求 ≤$2000/月）"
TERMS = "1 Space Available\nSuite N\nSize\n2,250 SF\nCan fit*\n1 - 18 PPL\nPrice\n$3,375 /MO"


class BudgetRetryTests(unittest.TestCase):
    def setUp(self):
        office.OfficeSpacePipelineTests.setUp(self)

    def initial(self, terms=TERMS, budget=2000):
        return office.OfficeSpacePipelineTests.run_office(
            self, terms, street="3075 John Hawkins Pkwy", budget=budget)

    def rerun(self, low=500, high=5000):
        self.pages.clear()
        self.details.clear()
        runner = pipeline.TaskRunner("new-budget", dict(city="Birmingham", state="AL",
            source="officespace", price_min=low, price_max=high, workers=1, target=1))
        runner.run()
        logs = "\n".join(str(e.get("message", "")) for e in runner.history)
        self.assertNotIn("Traceback", logs)
        rows = store.list_records()
        self.assertEqual(len(rows), 1, logs)
        return rows[0]

    def legacy(self, **overrides):
        fields = dict(source="officespace", address=ADDRESS, listing_url=URL,
                      conclusion="不通过", notes=LEGACY)
        fields.update(overrides)
        rid = store.insert_record(fields)
        self.assertTrue(rid)
        store.update_record(rid, notes=fields["notes"])
        return rid

    def test_raising_budget_rechecks_once_and_keeps_original_snapshot(self):
        old = self.initial()
        self.assertEqual(old["conclusion"], "不通过")
        for cap in (2000, 2500):
            self.assertEqual(self.rerun(high=cap), old)
            self.assertFalse(self.details)
        new = self.rerun(high=3375)
        self.assertEqual(new["id"], old["id"])
        self.assertEqual(new["conclusion"], "通过")
        self.assertEqual(len(self.details), 1)
        snapshot, = new["price_history"]
        self.assertEqual(snapshot["notes"], old["notes"])
        self.assertEqual(snapshot["conclusion"], "不通过")
        self.assertEqual(json.loads(snapshot["price_check"])["budget"], [500, 2000])
        self.assertEqual(self.rerun(high=6000), new)
        self.assertFalse(self.details)
        pipeline.smarty.verify_address.assert_called_once()

    def test_lowering_floor_rechecks_and_increasing_ceiling_alone_does_not(self):
        old = self.initial(TERMS.replace("$3,375", "$450"))
        self.assertEqual(self.rerun(500, 5000), old)
        self.assertFalse(self.details)
        self.assertEqual(self.rerun(450, 2000)["conclusion"], "通过")
        self.assertEqual(len(self.details), 1)

    def test_multi_suite_recheck_uses_all_known_prices(self):
        self.initial("Suite A\n800 SF\n$300/MO\nSuite B\n900 SF\n$3,000/MO")
        self.assertEqual(self.rerun()["area"], "900")

    def test_unclear_price_rechecks_only_once_per_unchanged_budget(self):
        old = self.initial("Size\n800 SF\nPrice\nContact for pricing")
        self.assertEqual(self.rerun(high=2000), old)
        retry = self.rerun()
        self.assertEqual(len(self.details), 1)
        self.assertEqual(retry["conclusion"], "待核查")
        self.assertEqual(len(retry["price_history"]), 1)
        self.assertEqual(self.rerun(), retry)
        self.assertFalse(self.details)
        pipeline.smarty.verify_address.assert_not_called()

    def test_original_database_notes_and_competing_workers(self):
        rid = self.legacy()
        other = self.legacy(address="3 Main St, Birmingham, AL", listing_url=URL + "/other")
        fields = dict(address=ADDRESS, source="officespace", listing_url=URL + "?ref=a")
        self.assertEqual(store.insert_record(fields), 0)
        self.assertEqual(store.insert_record(fields, budget=(0, 2000)), 0)
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(lambda _: store.insert_record(fields, budget=(0, 5000)), range(8)))
        self.assertEqual(sorted(ids), [0] * 7 + [rid])
        self.assertEqual(store.get_record(other)["seq_fail"], 1)
        self.assertEqual(store.get_record(rid)["price_history"][0]["notes"], LEGACY)

    def test_legacy_lower_bound_unknown_and_protected_reasons(self):
        for i, (note, retry) in enumerate([
            ("价格超区间：$300/月 ≈ $300/月，要求 $500-$2000/月", True),
            ("已报价套间均不在预算内：最低月租为 A 约 $300.00/月（要求 $500–$2000/月）", True),
            ("全部 2 个套间均未报价（500–1000 SF），无报价，直接淘汰", True),
            ("价格面议/未披露（未开详情页），无法判定是否 ≤$2000/月，直接淘汰", True),
            ("单价栏数据异常（疑似总价），按总价也已超 $2000/月，淘汰", True),
            ("套间报价单位、范围或面积无法核实，本轮跳过", True),
            ("AI 预筛：非办公房源", False), ("本条核查异常中断", False),
            ("Smarty 额度耗尽，未完成验证", False), ("未能核对挂牌房号，本轮跳过", False),
        ]):
            addr = f"{i + 1} Example St, Birmingham, AL"
            self.legacy(address=addr, listing_url="", notes=note)
            self.assertEqual(store.has_record_for_address(addr, budget=(0, 5000)), not retry, note)

    def test_protected_records_do_not_reopen(self):
        for i, fields in enumerate([{"reviewed": 1}, {"step2": "fail"}, {"step3": "fail"},
                                    {"step4": "fail"}, {"conclusion": "通过"}, {"conclusion": "待人工"},
                                    {"conclusion": "核查中"}]):
            addr = f"{i + 1} Example St, Birmingham, AL"
            rid = self.legacy(address=addr, listing_url="")
            store.update_record(rid, **fields)
            self.assertTrue(store.has_record_for_address(addr, budget=(0, 5000)))
            self.assertFalse(store.insert_record({"address": addr}, budget=(0, 5000)))

    def test_known_and_failed_archives_still_win(self):
        self.legacy()
        store.add_failed_address(ADDRESS, "街景", "不通过")
        self.assertFalse(store.insert_record({"address": ADDRESS}, budget=(0, 5000)))
        addr = "2 Main St, Birmingham, AL"
        self.legacy(address=addr, listing_url="")
        store.import_known_addresses([addr])
        self.assertFalse(store.insert_record({"address": addr}, budget=(0, 5000)))

    def test_conflicting_identities_cannot_merge(self):
        self.legacy()
        other = "2 Other Street, Birmingham, AL"
        self.legacy(address=other, listing_url=URL + "/other")
        self.assertFalse(store.insert_record({"address": other, "listing_url": URL}, budget=(0, 5000)))
        self.assertFalse(store.insert_record({"address": "3 Main St", "listing_url": URL}, budget=(0, 5000)))

    def test_commercialsearch_neighborhood_alias_reuses_one_record(self):
        rid = self.legacy()
        addr = "3075 John Hawkins Parkway, Southside, Birmingham, AL"
        candidate = dict(address=addr, source="commercialsearch", listing_url="https://www.commercialsearch.com/new")
        stream = pipeline._filter_search_duplicates([candidate, dict(candidate)], "Birmingham",
                                                     "commercialsearch", (0, 5000))
        item, = stream
        self.assertEqual(store.insert_record(item, budget=(0, 5000),
                                              previous_address=item["_previous_address"]), rid)
        self.assertEqual(len(store.list_records()), 1)


    def test_manual_change_disables_old_price_reason(self):
        row = self.initial()
        store.update_record(row["id"], notes="人工确认并非办公房源")
        self.assertTrue(store.has_record_for_address(ADDRESS, budget=(0, 5000)))
        self.assertFalse(self.rerun()["price_history"])
        self.assertFalse(self.details)

    def test_interrupted_retry_can_resume_before_address_verification(self):
        rid = self.legacy()
        fields = dict(address=ADDRESS, source="officespace", listing_url=URL)
        self.assertEqual(store.insert_record(fields, budget=(0, 5000)), rid)
        store.flush_running_records()
        self.assertFalse(store.has_record_for_address(ADDRESS, budget=(0, 5000)))
        self.assertEqual(store.insert_record(fields, budget=(0, 5000)), rid)
        self.assertEqual(len(store.get_record(rid)["price_history"]), 2)

    def test_stop_between_suite_choice_and_address_check(self):
        rid = self.legacy()
        fields = dict(address=ADDRESS, source="officespace", listing_url=URL)
        self.assertEqual(store.insert_record(fields, budget=(0, 5000)), rid)
        store.update_record(rid, notes="采用套间 Suite N：2250 SF，月租 $3,375")
        store.flush_running_records()
        self.assertFalse(store.has_record_for_address(ADDRESS, budget=(0, 5000)))
        store.update_record(rid, step2="fail")
        self.assertTrue(store.has_record_for_address(ADDRESS, budget=(0, 5000)))

    def test_zip_conflict_or_road_number_change_cannot_replace_original(self):
        self.legacy()
        for address in [ADDRESS.replace("35244", "35209"), ADDRESS.replace("3075", "3100")]:
            self.assertTrue(store.has_record_for_address(address, URL, budget=(0, 5000)))
        self.legacy(address="500 Highway 31, Birmingham, AL", listing_url="")
        self.assertFalse(store.insert_record({"address": "500 Highway 42, Birmingham, AL"}, budget=(0, 5000)))


class SearchBudgetTests(unittest.TestCase):
    def test_neighborhood_in_card_and_zip_in_detail_across_two_runs(self):
        from tests import test_commercialsearch_pipeline as cs
        cs.CommercialSearchPipelineTests.setUp(self)
        with patch.dict(cs._ADDRESSES, {cs._A: "123 Example St, Southside, Birmingham, AL"}):
            for cap, conclusion in ((1000, "不通过"), (1500, "通过")):
                self.details.clear()
                runner = pipeline.TaskRunner("budget-search", dict(city="Birmingham", state="AL",
                    source="commercialsearch", price_min=500, price_max=cap, workers=1, target=1))
                runner.run()
                logs = "\n".join(str(e.get("message", "")) for e in runner.history)
                self.assertEqual(self.details, [cs._A], logs)
                row, = store.list_records()
                self.assertEqual(row["address"], self.detail_addresses[cs._A])
                self.assertEqual(row["conclusion"], conclusion, logs)
            self.assertEqual(len(row["price_history"]), 1)
            pipeline.smarty.verify_address.assert_called_once()

    def goto(self, *args, **kwargs):
        from tests import test_commercialsearch_pipeline as cs
        return cs.CommercialSearchPipelineTests.goto(self, *args, **kwargs)
