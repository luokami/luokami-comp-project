"""Offline search outcomes through TaskRunner, including the final user-facing event."""
import queue
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import tests
from tests import test_listing_pipeline as fixtures
from tests import test_listing_access as access
from tests.test_backup_pipeline import _OfflineQueue
from tests.test_denied_pipeline import _result, _success
from server import pipeline, store
from server.shared_pacing import SharedPacing
from server.steps import cbre, cityfeet, commercialcafe, crexi, loopnet, officespace


SOURCES = ("loopnet", "cityfeet", "crexi", "commercialcafe", "commercialsearch", "officespace", "cbre")


def _key(source):
    return store.page_key("Birmingham", "AL", 500, 2000, source=source)


class SourceOutcomeTests(unittest.TestCase):
    def setUp(self):
        fixtures.ListingPipelineTests.setUp(self)
        self.enterContext(patch.object(pipeline, "queue", SimpleNamespace(
            Queue=_OfflineQueue, Empty=queue.Empty, Full=queue.Full,
        )))

    def run_sources(self, **results):
        calls = {}
        with ExitStack() as stack:
            # 每组模拟响应对应独立任务，不继承上一组 403 的跨进程冷却或生产 5s 抖动等待。
            real_reads = pipeline.SourceReads
            stack.enter_context(patch.object(
                pipeline, "SourceReads",
                side_effect=lambda **kw: real_reads(
                    SharedPacing(False), gaps={}, vendor_gaps={}, jitter=0.0, window_limits={},
                ),
            ))
            for source, pages in results.items():
                feed = pipeline.feed_of(source)[0]
                stack.enter_context(patch.object(feed, "fetch_broker_info", return_value={}))
                if hasattr(feed, "search_pages"):
                    # The real reader is a closeable generator and owns its own retries.
                    reader = (page for page in pages)
                    stack.enter_context(patch.object(feed, "search_pages", return_value=reader))
                else:
                    calls[source] = stack.enter_context(patch.object(
                        feed, "search_candidates",
                        side_effect=[*pages, _result("fail", "unexpected extra request 拦截", blocked=True)],
                    ))
            runner = pipeline.TaskRunner("offline-outcome", {
                "city": "Birmingham", "state": "AL", "price_min": 500, "price_max": 2000,
                "source": ",".join(results), "workers": 1, "target": 5,
            })
            runner.run()
        messages = [e["message"] for e in runner.history if e.get("message")]
        self.assertNotIn("Traceback", "\n".join(messages))
        self.assertNotIn("unexpected extra request", "\n".join(messages))
        return messages, {s: [c.kwargs["page"] for c in fn.call_args_list] for s, fn in calls.items()}

    def test_failure_is_not_exhaustion_on_any_source(self):
        for source in SOURCES:
            for failure in (_result("fail", "Navigation timeout"),
                            _result("fail", "HTTP 403", blocked=True),
                            _result("warn", "No readable cards")):
                with self.subTest(source=source, response=failure["message"]):
                    messages, calls = self.run_sources(**{source: [failure]})
                    self.assertEqual(store.page_seen_set(_key(source)), set())
                    self.assertEqual(store.page_limit_get(_key(source)), 0)
                    self.assertNotIn("候选已用尽", "\n".join(messages))
                    if source in calls:
                        self.assertEqual(calls[source], [1])
        self.assertEqual(store.list_records(), [])

    def test_confirmed_empty_result_can_finish_normally(self):
        for source in SOURCES:
            with self.subTest(source=source):
                end = _result("warn", "No matching results", not_found=True)
                messages, _ = self.run_sources(**{source: [end]})
                self.assertRegex(messages[-1], "候选已用尽|无匹配|无结果|已遍历|无候选")
                self.assertEqual(store.page_seen_set(_key(source)), set())

    def test_retry_same_page_then_preserve_progress_when_next_page_fails(self):
        for i, source in enumerate(SOURCES):
            if hasattr(pipeline.feed_of(source)[0], "search_pages"):
                continue
            with self.subTest(source=source):
                first = dict(_success(source, 200 + i), total_pages=0)
                messages, calls = self.run_sources(**{source: [
                    _result("fail", "Still loading", retryable=True), first,
                    _result("fail", "HTTP 429", blocked=True),
                ]})
                self.assertEqual(calls[source], [1, 1, 2])
                self.assertEqual(store.page_seen_set(_key(source)), {1})
                self.assertNotIn("候选已用尽", messages[-1])
                self.assertEqual(sum(r["source"] == source for r in store.list_records()), 1)

    def test_repeated_loading_stops_at_same_page_without_marking_it(self):
        failed = _result("fail", "Still loading", retryable=True)
        first = dict(_success("cbre", 123), total_pages=0)
        messages, calls = self.run_sources(cbre=[first, failed, failed])
        self.assertEqual(calls["cbre"], [1, 2, 2])
        self.assertEqual(store.page_seen_set(_key("cbre")), {1})
        self.assertNotIn("候选已用尽", messages[-1])

    def test_other_sources_still_produce_after_a_failure(self):
        messages, _ = self.run_sources(
            commercialcafe=[_result("fail", "HTTP 403", blocked=True)],
            cbre=[dict(_success("cbre", 321), last_page=True)],
        )
        self.assertEqual([r["source"] for r in store.list_records()], ["cbre"])
        self.assertEqual(store.page_seen_set(_key("commercialcafe")), set())
        self.assertEqual(store.page_seen_set(_key("cbre")), {1})
        self.assertNotIn("候选已用尽", messages[-1])

    def test_failed_cafe_probe_preserves_first_batch_without_caching_a_limit(self):
        first = dict(_success("commercialcafe", 345), total_pages=9)
        failed = _result("fail", "Still loading", retryable=True)
        messages, calls = self.run_sources(commercialcafe=[first, failed, failed])
        self.assertEqual(calls["commercialcafe"], [1, 5, 5])
        self.assertEqual(store.page_limit_get(_key("commercialcafe")), 0)
        self.assertEqual(store.page_seen_set(_key("commercialcafe")), {1})
        rows = store.list_records()
        self.assertEqual(len(rows), 1)
        self.assertIn("345 Example St", rows[0]["address"])
        self.assertNotEqual(rows[0]["conclusion"], "核查中")
        self.assertIn("未完成", messages[-1])

    def test_interrupted_probe_does_not_cache_lower_bound_or_consume_first_page(self):
        runner = pipeline.TaskRunner("offline-probe", {
            "city": "Birmingham", "state": "AL", "price_min": 500, "price_max": 2000,
            "source": "commercialcafe", "workers": 1, "target": 5,
        })

        def read(*args, page, **kwargs):
            if page > 1:
                runner.stopped = True
            return dict(_success("commercialcafe", 222), total_pages=9)

        with patch.object(commercialcafe, "search_candidates", side_effect=read) as search:
            runner.run()
        self.assertEqual([call.kwargs["page"] for call in search.call_args_list], [1, 5])
        self.assertEqual(store.page_limit_get(_key("commercialcafe")), 0)
        self.assertEqual(store.page_seen_set(_key("commercialcafe")), set())

    def test_worker_error_cannot_report_exhaustion(self):
        runner = pipeline.TaskRunner("offline-detail", {
            "city": "Birmingham", "state": "AL", "source": "cbre", "workers": 1, "target": 5,
        })
        page = dict(_success("cbre", 555), last_page=True)
        page["candidates"][0].update(price="", phone="", spaces=[])
        with patch.object(cbre, "search_candidates", return_value=page), \
                patch.object(cbre, "fetch_broker_info", side_effect=RuntimeError("offline detail")):
            runner.run()
        final = [e["message"] for e in runner.history if e.get("message")][-1]
        self.assertIn("处理异常", final)
        self.assertNotIn("候选已用尽", final)

    def test_stop_while_fetching_does_not_consume_the_page(self):
        runner = pipeline.TaskRunner("offline-stop", {
            "city": "Birmingham", "state": "AL", "price_min": 500, "price_max": 2000,
            "source": "officespace", "workers": 1, "target": 5,
        })

        def finish_after_stop(*args, **kwargs):
            runner.stopped = True
            return _success("officespace", 345)

        with patch.object(officespace, "search_candidates", side_effect=finish_after_stop) as search:
            runner.run()
        search.assert_called_once()
        self.assertEqual(store.page_seen_set(_key("officespace")), set())
        self.assertEqual(store.list_records(), [])
        messages = [e["message"] for e in runner.history if e.get("message")]
        self.assertIn("手动终止", messages[-1])
        self.assertNotIn("候选已用尽", "\n".join(messages))

    def test_state_run_preserves_an_earlier_city_failure(self):
        runner = pipeline.TaskRunner("offline-state", {
            "scope": "state", "cities": ["Birmingham", "Mobile"], "state": "AL",
            "source": "cbre", "workers": 1, "target": 5,
        })
        with patch.object(cbre, "search_candidates", side_effect=[
            _result("fail", "Navigation timeout"),
            _result("warn", "No matching results", not_found=True),
        ]) as search:
            runner.run()
        self.assertEqual([c.args[0] for c in search.call_args_list], ["Birmingham", "Mobile"])
        final = [e["message"] for e in runner.history if e.get("message")][-1]
        self.assertIn("未完成", final)
        self.assertIn("Birmingham", final)
        self.assertNotIn("已遍历", final)

    def test_state_run_keeps_terminal_denial_across_cities(self):
        runner = pipeline.TaskRunner("offline-state-denied", {
            "scope": "state", "cities": ["Birmingham", "Mobile"], "state": "AL",
            "source": "cbre", "workers": 1, "target": 5,
        })
        with patch.object(cbre, "search_candidates",
                          return_value=_result("fail", "HTTP 403", blocked=True)) as search:
            runner.run()
        self.assertEqual([c.args[0] for c in search.call_args_list], ["Birmingham"])
        final = [e["message"] for e in runner.history if e.get("message")][-1]
        self.assertIn("未完成", final)
        for city in ("Birmingham", "Mobile"):
            self.assertIn(city, final)
        self.assertNotIn("已遍历", final)

    def test_loading_with_zero_results_is_not_a_confirmed_end(self):
        case = access.ListingAccessTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.page.evaluate.side_effect = lambda js: "Loading…\n0 results found" if "body?" in js else []
        for feed in (loopnet, cityfeet):
            with self.subTest(source=feed.__name__):
                result = case.search(feed, 2)
                self.assertEqual(result["status"], "fail")
                self.assertTrue(result.get("retryable"))
                self.assertFalse(result.get("not_found") or result.get("empty"))

    def test_numeric_quote_without_a_single_monthly_value_is_not_undisclosed(self):
        address = "123 Example St, Birmingham, AL 35203"
        text = address + "\n1,250 SF\n$25/sqft"
        cards = {
            "loopnet": {"price": loopnet._parse_price(text), "raw_price": "$25/sqft", "area": "1250"},
            "cityfeet": cityfeet._parse_card(text),
            "commercialcafe": commercialcafe._parse_card(text),
            "commercialsearch": commercialcafe._parse_card(text),
            "officespace": officespace._parse_card(text),
            "cbre": cbre._parse_card("Office For Lease\n" + text, "Birmingham", "AL"),
            "crexi": crexi._candidate_from_item({
                "leaseRateRange": {"perSqftAnnualMin": 25, "perSqftAnnualMax": 30},
            }),
        }
        for source, card in cards.items():
            with self.subTest(source=source), ExitStack() as stack:
                # Each run uses the same fixture address, so isolate the deduplication database.
                case = fixtures.ListingPipelineTests()
                stack.callback(case.doCleanups)
                case.setUp()
                detail = {"address": address, "price_uncertain": True, "spaces": [],
                          "raw_price": "" if source == "crexi" else "$25/sqft"}
                fields = {k: v for k, v in card.items() if k in (
                    "area", "raw_price", "price", "price_uncertain", "undisclosed", "spaces",
                )}
                row = case.run_listing(source, detail, **fields)
                self.assertEqual(row["conclusion"], "不通过")
                self.assertNotRegex(row["notes"], "未披露|面议|未抓到")
                self.assertRegex(row["notes"], "周期|计价|范围|区间|单位")
                pipeline.smarty.verify_address.assert_not_called()
