import unittest
from tests import test_source_outcomes as fixtures
from tests.test_denied_pipeline import _success
from server import store, config, pipeline
from server.candidate_cache import CandidateCache


class ResumeTests(unittest.TestCase):
    setUp = fixtures.SourceOutcomeTests.setUp
    run_sources = fixtures.SourceOutcomeTests.run_sources

    def test_finished_page_drains_cache_without_search(self):
        key = fixtures._key("cbre")
        cache = CandidateCache(config.DATA_DIR)
        self.assertTrue(cache.put(key, 1, dict(_success("cbre", 123), last_page=True)))
        messages, calls = self.run_sources(cbre=[])
        self.assertEqual(calls["cbre"], [])
        self.assertTrue(any("从本地恢复" in m for m in messages))
        self.assertEqual(len(store.list_records()), 1)
        self.assertIsNone(cache.get(key, 1))
        self.assertEqual(store.page_seen_set(key), {1})

    def test_missing_render_replays_once_without_page_mark(self):
        key = fixtures._key("cbre")
        cache = CandidateCache(config.DATA_DIR)
        self.assertTrue(cache.put(key, 1, dict(_success("cbre", 123), status="warn",
                                                missing_cards=2, page_ids=[123], total_pages=0)))
        _, calls = self.run_sources(cbre=[dict(_success("cbre", 234), last_page=True)])
        self.assertEqual(calls["cbre"], [2])
        self.assertEqual(len(store.list_records()), 2)
        self.assertNotIn(1, store.page_seen_set(key))
        self.assertIsNone(cache.get(key, 1))

    def test_hold_survives_ordinary_restart(self):
        runner = pipeline.TaskRunner("offline", dict(source="loopnet,cbre", verification_holds=["loopnet"]))
        self.assertTrue(runner._source_recovery.failure("loopnet")["requires_verification"])
        self.assertIsNone(runner._source_recovery.failure("cbre"))

    def test_legacy_missing_suite_reopens_only_once(self):
        card = dict(source="cbre", listing_url="https://www.cbre.com/properties/details/US-SMPL-1/mesa",
                    address="123 Main St, Mesa, AZ 85201")
        rid = store.insert_record(card)
        fields = dict(conclusion="不通过", notes="无法验证挂牌套间，不能用同楼其他房号代替，本轮跳过",
                      step2="warn：楼栋验证不能确认挂牌套间，本轮不通过",
                      quality=dict(unit="101", smarty_checks=[dict(kind="missing_suite")],
                                   retry_context=dict(search_scope=card),
                                   spaces=[dict(name="Suite 102", office_status="office", monthly=1500)]))
        store.update_record(rid, **fields)
        checked = dict(fields["quality"], smarty_checks=[dict(kind="missing_suite", unit="102")])
        store.update_record(rid, quality=checked)
        self.assertEqual(store.insert_record(card, budget=(0, 2000), increment=card), 0)
        store.update_record(rid, **fields)
        for changes in (dict(blocked=True), dict(listing_url=card["listing_url"]+"2")):
            self.assertEqual(store.insert_record(card, budget=(0, 2000), increment=dict(card, **changes)), 0)
        self.assertEqual(store.insert_record(card, budget=(0, 1000), increment=card), 0)
        self.assertEqual(store.insert_record(card, budget=(0, 2000), increment=card), rid)
        store.update_record(rid, **fields)
        self.assertEqual(store.insert_record(card, budget=(0, 2000), increment=card), 0)
