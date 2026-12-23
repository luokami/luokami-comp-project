from unittest import TestCase
from unittest.mock import patch
from server import pipeline as p, store, config
from tests import test_listing_pipeline as fx
from tests.test_parallel_dispatch import _page
from tests.test_card_screen import card


class PriorityTests(TestCase):
    setUp = fx.ListingPipelineTests.setUp

    def run_page(self, page, detail=None):
        runner = p.TaskRunner("offline", dict(city="Birmingham", state="AL", workers=1,
            target=8, source="cityfeet", price_min=500, price_max=2000))
        with (patch.object(p.cityfeet, "search_candidates", return_value=page),
              patch.object(p.cityfeet, "fetch_broker_info", return_value=detail or {"gone": True}) as fetch):
            runner.run()
        self.assertNotRegex(str(runner.history), "Traceback|候选处理异常|读取异常")
        return [call.args[0] for call in fetch.call_args_list]

    def test_detail_cannot_replace_listed_suite_with_larger_suite(self):
        page = _page("cityfeet", 101)
        first, = page["candidates"]
        first["spaces"] = [fx.suite(101, 800, 1250)]
        detail = dict(address=first["address"], spaces=[fx.suite(101, 800, 1250), fx.suite(202, 950, 1600)])
        self.assertEqual(self.run_page(page, detail), [first["listing_url"]])
        self.assertEqual(store.list_records()[0]["quality"]["unit"], "101")

    def test_distinct_units_both_reach_database(self):
        page = _page("cityfeet", 101, 102)
        a, b = page["candidates"]
        b["address"] = a["address"]
        for item, unit in [(a, 101), (b, 202)]:
            item.update(spaces=[fx.suite(unit, 800, 1250)], phone="205-555-0189", detail_loaded=True)
        # 已收录地址仍然按楼栋跳过。首条待补图时应能继续核查另一套间。
        p._approval_photo_count.return_value = 0
        self.run_page(page)
        self.assertEqual(len(store.list_records()), 2)

    def test_already_approved_building_is_not_counted_twice(self):
        page = _page("cityfeet", 101, 102)
        a, b = page["candidates"]
        b["address"] = a["address"]
        for item, unit in [(a, 101), (b, 202)]:
            item.update(spaces=[fx.suite(unit, 800, 1250)], phone="205-555-0189", detail_loaded=True)
        self.run_page(page)
        self.assertEqual(len(store.list_records()), 1)
        self.assertEqual(store.list_records()[0]["conclusion"], "通过")

    def test_same_unit_prefers_richer_original(self):
        a = _page("cityfeet", 101)["candidates"][0]
        a.update(source="cityfeet", spaces=[fx.suite(202, 900, 1200)])
        b = dict(a, source="cbre", address="101 Example Street Ste 202, Birmingham, AL 35203",
                 listing_url="https://www.cbre.com/listing/101", use_type="Office")
        for item in (a, b):
            item["_priority"] = p._candidate_score(item, "unknown", (500, 2000))
        self.assertEqual(list(p._prefer_complete_cards([[a], [b]])), [b])
        for fields in (dict(is_campus=True), dict(spaces_total=2), dict(spaces_incomplete=True)):
            self.assertEqual(p._dispatch_address(dict(a, **fields)), a["address"])

    def test_non_string_price_and_priority_order(self):
        page = _page("cityfeet", 101, 102)
        a, b = page["candidates"]
        a["price"] = 1000
        b.update(price="$1200/MO", use_type="Office")
        self.assertEqual(self.run_page(page), [b["listing_url"], a["listing_url"]])

    def test_cached_non_office_skips_model_and_detail(self):
        page = _page("cityfeet", 101)
        first, = page["candidates"]
        shot = card(101)["_screen_card"]
        shot.update(url=first["listing_url"], text="101 Example St\nBirmingham, AL 35203\nRetail For Lease")
        first["_screen_card"] = shot
        cache = p.SourceSync(config.DATA_DIR / "source_sync.sqlite3")
        cache.track("cityfeet", [first])
        self.assertTrue(cache.remember_rejection("cityfeet", first))
        with patch.object(config, "DEEPSEEK_API_KEY", "offline"), patch.object(p.card_screen, "screen_batches") as ai:
            self.assertEqual(self.run_page(page), [])
            ai.assert_not_called()
        self.assertNotIn("_screen_card", first)
