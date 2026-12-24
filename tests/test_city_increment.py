"""临时库端到端测试。列表、详情和下游服务全部离线。"""
from datetime import datetime
import time
import unittest
from unittest.mock import patch

from server import pipeline, store
from tests import test_listing_pipeline as fixtures
from tests.test_denied_pipeline import _result


class CityIncrementTests(unittest.TestCase):
    setUp = fixtures.ListingPipelineTests.setUp

    def test_dry_source_yields_queued_slot_to_slow_peer(self):
        from concurrent.futures import wait
        from server import candidate_dispatch as cd

        def stream(key, sessions):
            for i in range(7):
                if key == "b" and i == 3:
                    time.sleep(.075)
                yield [] if key == "a" else [1]

        turns = 0
        def controlled_wait(futures, **kwargs):
            nonlocal turns
            turns += 1
            return wait(futures, **kwargs) if turns == 5 else wait(futures)

        with patch.object(cd, "wait", controlled_wait):
            batches = list(cd.parallel_batches(["a","b","c"], 2, stream, lambda: False,
                           lambda *_: None, lambda *err: self.fail(str(err)), lambda: None,
                           lambda: None, finish_idle=lambda: False))
        for key in "abc":
            self.assertEqual(sum(group.get(key) is not None for group, _ in batches), 7)

    def runner(self, sources="cbre", workers=1, following=True):
        runner = pipeline.TaskRunner("offline-city", dict(scope="state" if following else "city",
            city="Birmingham", state="AL", source=sources, price_min=500, price_max=2000,
            workers=workers, target=9))
        runner._next_city = "Mobile" if following else None
        runner._city_deadline = time.time() + 20
        return runner

    def run_empty(self, sources, workers, following):
        runner = self.runner(sources, workers, following)
        pages = []
        def listing(city, *args, page, **kwargs):
            pages.append(page)
            return _result("pass", "filtered", filtered=True, page_ok=True, page_ids=[str(page)],
                           total_pages=6, last_page=page == 6, skipped_count=int(page == 2))
        with patch.object(pipeline.cbre, "search_candidates", side_effect=listing), \
                patch.object(pipeline.crexi, "search_candidates", return_value=_result("warn","end",empty=True)):
            runner._run_city("Birmingham","AL",9)
        return runner, pages

    def test_serial_move_keeps_incomplete_page(self):
        runner, pages = self.run_empty("cbre", 1, True)
        self.assertEqual(pages, [1,2,3])
        key = store.page_key("Birmingham","AL",500,2000,source="cbre")
        self.assertEqual(store.page_seen_set(key), {1,3})
        self.assertIn("Birmingham",runner._incomplete_cities)
        self.assertFalse(runner.stopped)

    def test_parallel_move_after_other_source_finishes(self):
        runner, pages = self.run_empty("cbre,crexi", 2, True)
        self.assertEqual(pages,[1,2,3])
        self.assertTrue(any("转到 Mobile" in e.get("message","") for e in runner.history))

    def test_single_city_continues(self):
        _, pages = self.run_empty("cbre",1,False)
        self.assertEqual(pages, list(range(1,7)))

    def test_technical_missing_address_remains_pending(self):
        self.run_technical({"status":"warn", "price":"$900/MO"}, "待重试")

    def test_empty_technical_remains_pending(self):
        self.run_technical({}, "待重试")

    def test_warning_without_address_remains_pending(self):
        self.run_technical({"status":"warn", "message":"no address"}, "待重试")

    def test_technical_retry_without_listing_reuses_id(self):
        self.run_technical({"gone":True}, "不通过")

    def run_technical(self, result, expected):
        url = "https://www.crexi.com/lease/properties/1234/main"
        card = dict(address="123 Main St, Birmingham, AL 35203", source="crexi", listing_url=url)
        rid = store.insert_record(dict(card,quality=dict(listing=dict(source="crexi",url=url))),
                                  budget=(500,2000))
        store.update_record(rid, conclusion="待重试", notes="详情页正文或地址未就绪，待重试",
                            step1="warn：详情页正文或地址未就绪，待重试")
        con = store._con()
        try:
            con.execute("UPDATE records SET created_at=? WHERE id=?",
                        (datetime.fromtimestamp(time.time()-3600).isoformat(timespec="seconds"),rid))
            con.commit()
        finally:
            con.close()
        runner = self.runner("crexi",following=False)
        with patch.object(pipeline.crexi, "search_candidates",return_value=_result("warn","end",empty=True)), \
                patch.object(pipeline.crexi, "fetch_broker_info",return_value=result) as detail:
            runner._run_city("Birmingham","AL",9)
        self.assertEqual(store.get_record(rid)["conclusion"], expected)
        self.assertEqual(detail.call_count,1, [e.get("message") for e in runner.history])
        self.assertEqual(len(store.get_record(rid)["price_history"]),1)
        self.assertEqual(len(store.list_records()),1)
    def test_commercialsearch_duplicate_filter_allows_new_offer_once(self):
        old = dict(address="123 Main St, Birmingham, AL 35203", source="commercialsearch",
                   area="1000", price="$3/SF/MO", listing_url="https://www.commercialsearch.com/commercial-property/us/al/birmingham/main/")
        rid = store.insert_record(old,budget=(500,2000),increment=old)
        store.update_record(rid, conclusion="不通过", notes="价格超区间",
                            price_check={"budget":[500,2000],"monthly":[3000]})
        card = dict(old, price="$1.5/SF/MO", _priority=1)
        result = list(pipeline._filter_search_duplicates([card,dict(card)],"Birmingham","commercialsearch",(500,2000)))
        self.assertEqual(len(result),1)
        self.assertEqual(result[0]["_previous_address"],old["address"])

    def test_changed_card_crosses_every_duplicate_check(self):
        url = "https://www.crexi.com/lease/properties/1234/main"
        old = dict(address="123 Main St, Birmingham, AL 35203", source="crexi",
                   area="1000", price="$3/SF/MO",listing_url=url)
        rid = store.insert_record(old,budget=(500,2000),increment=old)
        store.update_record(rid, conclusion="不通过", notes="价格超区间",
                            price_check={"budget":[500,2000],"monthly":[3000]})
        runner = self.runner("crexi",following=False)
        page = _result("pass","new price",page_ok=True,total_pages=1,
                       candidates=[dict(old,price="$1.5/SF/MO")])
        with patch.object(pipeline.crexi,"search_candidates",return_value=page), \
                patch.object(pipeline.crexi,"fetch_broker_info",return_value={"gone":True}) as detail:
            runner._run_city("Birmingham","AL",9)
        self.assertEqual(detail.call_count,1,[e.get("message") for e in runner.history])
        self.assertEqual(len(store.get_record(rid)["price_history"]),1)
        self.assertEqual(len(store.list_records()),1)
