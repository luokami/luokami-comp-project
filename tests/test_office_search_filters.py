"""入口和筛选确认边界：合成网页请求，不联网、不调用真实API。"""
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import parse_qs, urlsplit
import tests
from server import store
from server.steps import crexi, cbre, loopnet


def selected():
    return {"mode": "Include", "values": ["Office"]}


class OfficeSearchTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(crexi, "_api_tls", threading.local()))
        self.enterContext(patch.object(crexi.browser, "stop_requested", return_value=False))

    def test_urls_keep_office_location_pagination_and_price_semantics(self):
        url = loopnet._search_url("Los Angeles", "CA", 500, 2000, 3)
        self.assertEqual(urlsplit(url).path, "/search/office-space/los-angeles-ca/for-lease/3/")
        self.assertEqual(parse_qs(urlsplit(url).query), {"pr": ["500-2000"]})
        url = crexi._search_url("Los Angeles", "CA", 4)
        self.assertEqual(urlsplit(url).path, "/lease/properties/CA/Los_Angeles/Office")
        self.assertEqual(parse_qs(urlsplit(url).query), {"page": ["4"]})

    def test_api_uses_verified_office_filter_without_extra_navigation(self):
        with patch.object(crexi, "_api_fetch") as fetch:
            crexi._api_search(Mock(), "Mesa", "AZ", 2, 60)
        payload = fetch.call_args.args[1]
        self.assertEqual(payload["filters"]["propertyAttributes.type"], {
            "mode": "Include", "structuredValues": ["Office"], "type": "Plain", "values": []})
        self.assertEqual(payload["filters"]["address"]["structuredValues"], ["Mesa, AZ"])
        self.assertEqual((payload["from"], payload["searchTypes"]), (60, ["Lease"]))

    def test_crexi_real_canonical_redirect_retains_office_without_legacy_all_types(self):
        self.assertTrue(crexi._office_search_context(
            "https://www.crexi.com/search/office-properties-for-lease/mesa-az", "Mesa", "AZ"))
        self.assertTrue(crexi._office_search_context(crexi._search_url("Mesa", "AZ", 1), "Mesa", "AZ"))
        self.assertFalse(crexi._office_search_context(
            "https://www.crexi.com/search/properties-for-lease/mesa-az?types%5B%5D=Office", "Mesa", "AZ"))
        self.assertFalse(crexi._office_search_context(
            "https://other.invalid/search/office-properties-for-lease/mesa-az", "Mesa", "AZ"))

    def test_cbre_map_error_does_not_block_the_listing_query(self):
        state = {}
        response = SimpleNamespace(status=403, headers={}, url=(
            "https://www.cbre.com/listings-api/propertylistings/query?PageSize=20000&Page=1"))
        cbre._observe_query(response, state)
        self.assertEqual(state, {})
        response.url = response.url.replace("20000", "24")
        cbre._observe_query(response, state)
        self.assertEqual(state["error"]["http_status"], 403)

    def test_exclude_office_all_types_and_false_selection_are_not_accepted(self):
        for condition in ({"mode": "Exclude", "values": ["Office"]},
                          {"mode": "Include", "values": ["Office", "Retail"]},
                          {"mode": "Include", "values": {"Office": False}},
                          {"mode": "Include", "values": {"Office": 0}},
                          {"mode": "Include", "values": {"Office": "false"}},
                          {"mode": "Include", "values": ["Retail"], "structuredValues": ["Office"]},
                          {"mode": "Include", "values": ["Retail"]}, {}):
            self.assertEqual(crexi._office_filters({"filters": {"propertyType": condition}}), {})
        self.assertEqual(crexi._office_filters({"filters": {"propertyType": selected()}}),
                         {"propertyType": selected()})

    def test_progress_keys_do_not_reuse_all_category_pages(self):
        for source in ("loopnet", "crexi", "cbre"):
            self.assertIn("office-v1", store.page_key("Mesa", "AZ", 500, 2000, source))
            self.assertNotEqual(store.page_key("Mesa", "AZ", 500, 2000, source), f"{source}|mesa|az|500-2000")
        self.assertEqual(store.page_key("Mesa", "AZ", 500, 2000, "cityfeet"), "cityfeet|mesa|az|500-2000")

    def cbre_page(self, status=200):
        page = MagicMock()
        page._fixture_payload = {"items": [{"id": "US-SMPL-12345"}], "totalCount": 1}
        page._finish_enabled = True
        page.url = "https://www.cbre.com/properties/properties-for-lease/commercial-space?location=Mesa%2C+AZ&transactiontype=isLetting&actualtype=Office"
        page.get_by_label.return_value.is_checked.return_value = True
        pending, predicates = [], []
        def on(event, callback):
            if event == "request":
                page._request_callback = callback
            if event == "requestfinished":
                page._finish_callback = callback
        page.on.side_effect = on
        def expect(predicate, **kwargs):
            number = len(pending) + 1
            request = SimpleNamespace(url="https://www.cbre.com/listings-api/propertylistings/query"
                f"?Common.UsageType=Office&Common.Aspects=isLetting&PageSize=24&Page={number}")
            response = SimpleNamespace(status=status, url=request.url, request=request,
                headers={"content-type": "application/json"},
                json=lambda: page._fixture_payload)
            page._current_request = request
            context = MagicMock()
            context.__enter__.return_value.value = response
            context.__exit__.side_effect = lambda *a: (page._finish_callback(request)
                                                       if page._finish_enabled else None) or False
            pending.append(response)
            predicates.append(predicate)
            return context
        page.expect_response.side_effect = expect
        page.get_by_role.return_value.last.click.side_effect = lambda **kw: page._request_callback(page._current_request)
        return page, pending, predicates

    def test_cbre_only_accepts_new_apply_response_and_keeps_real_filter_on_page_two(self):
        page, responses, predicates = self.cbre_page()
        query = {"received": True, "error": {"status": "old"}}
        with patch.object(cbre, "_open", side_effect=lambda *a, **kw: page._request_callback(page._current_request)) as opened:
            cbre._apply_office_filter(page, "Mesa", "AZ", 2, query)
        params = parse_qs(urlsplit(opened.call_args.args[1]).query)
        self.assertEqual(params["page"], ["2"])
        self.assertEqual(params["actualtype"], ["Office"])
        self.assertEqual(params["location"], ["Mesa, AZ"])
        self.assertTrue(predicates[-1](responses[-1]))
        old = SimpleNamespace(url=responses[-1].url, request=SimpleNamespace(url=responses[-1].url))
        self.assertFalse(predicates[-1](old))
        self.assertNotIn("error", query)
        self.assertTrue(query["received"])
        self.assertEqual(page.remove_listener.call_count, 2)

    def test_cbre_non_200_queries_are_never_empty_or_successful_pages(self):
        for status in (204, 302, 404, 503):
            with self.subTest(status=status):
                page, _, _ = self.cbre_page(status)
                with self.assertRaises(cbre._PageError) as caught:
                    cbre._apply_office_filter(page, "Mesa", "AZ", 1, {})
                self.assertEqual(caught.exception.result["status"], "fail")
                self.assertTrue(caught.exception.result["retryable"])
                self.assertFalse(caught.exception.result.get("not_found"))

    def test_cbre_uses_only_main_records_not_facets_or_recommendations(self):
        page, _, _ = self.cbre_page()
        page._fixture_payload = {"items": [{"id": "US-SMPL-3"}], "totalCount": 1,
                                 "facets": [{"total": 0}], "recommendations": [{"id": "US-SMPL-4"}]}
        query = {}
        cbre._apply_office_filter(page, "Mesa", "AZ", 1, query)
        self.assertEqual(query["office_ids"], {"us-smpl-3"})
        self.assertFalse(query["office_empty"])

    def test_partial_unknown_identifiers_or_error_payload_cannot_finish_a_page(self):
        for payload in ({"items": [{"id": "US-SMPL-3"}, {"id": "NEW-SCHEMA-1"}], "totalCount": 2},
                        {"items": [{"id": "US-SMPL-3"}], "totalCount": 0},
                        {"error": {"total": 0}}, {"items": [], "totalCount": 2}):
            with self.subTest(payload=payload):
                page, _, _ = self.cbre_page()
                page._fixture_payload = payload
                with self.assertRaises(cbre._PageError) as caught:
                    cbre._apply_office_filter(page, "Mesa", "AZ", 1, {})
                self.assertTrue(caught.exception.result["retryable"])
                self.assertFalse(caught.exception.result.get("not_found"))

    def test_cbre_requires_a_completed_response_and_always_removes_listeners(self):
        page, _, _ = self.cbre_page()
        page._finish_enabled = False
        with patch.object(cbre.time, "monotonic", side_effect=[0, 11]), self.assertRaises(TimeoutError):
            cbre._apply_office_filter(page, "Mesa", "AZ", 1, {})
        self.assertEqual(page.remove_listener.call_count, 2)

    def test_cbre_desktop_checkbox_submits_without_an_apply_button(self):
        page, _, _ = self.cbre_page()
        page.get_by_role.return_value.first.is_visible.return_value = False
        page.get_by_label.return_value.is_checked.side_effect = [False, True]
        page.get_by_label.return_value.check.side_effect = lambda **kw: page._request_callback(page._current_request)
        query = {}
        cbre._apply_office_filter(page, "Mesa", "AZ", 1, query)
        page.get_by_text.assert_called_with("All Property Types", exact=True)
        page.get_by_role.return_value.last.click.assert_not_called()
        self.assertEqual(query["office_ids"], {"us-smpl-12345"})

    def test_cbre_native_grouped_documents_use_only_primary_keys(self):
        page, _, _ = self.cbre_page()
        page._fixture_payload = {"Found": True, "DocumentCount": 59, "Documents": [[
            {"Common.PrimaryKey": "US-SMPL-3", "ParentReference": "US-SMPL-4"},
            {"Common.PrimaryKey": "US-SMPL-5"}]], "Aggregations": [[]]}
        query = {}
        cbre._apply_office_filter(page, "Mesa", "AZ", 1, query)
        self.assertEqual(query["office_ids"], {"us-smpl-3", "us-smpl-5"})
        self.assertFalse(query["office_empty"])

    def test_cbre_direct_office_page_reuses_its_response_without_extra_queries(self):
        page, _, _ = self.cbre_page()
        request = SimpleNamespace(url="https://www.cbre.com/listings-api/propertylistings/query"
                                  "?PageSize=24&Page=2&Common.UsageType=Office&Common.Aspects=isLetting")
        response = SimpleNamespace(status=200, url=request.url, request=request,
            headers={"content-type": "application/json"}, json=lambda: {"Found": True,
            "DocumentCount": 59, "Documents": [[{"Common.PrimaryKey": "US-SMPL-3"}]]})
        query = {"expected_page": 2, "finished_requests": [request]}
        cbre._observe_query(response, query)
        cbre._apply_office_filter(page, "Mesa", "AZ", 2, query)
        self.assertEqual(query["office_ids"], {"us-smpl-3"})
        page.get_by_role.assert_not_called()
        page.goto.assert_not_called()

    def test_cbre_rejected_apply_cannot_return_unfiltered_results(self):
        page, _, _ = self.cbre_page(status=403)
        with self.assertRaises(cbre._PageError):
            cbre._apply_office_filter(page, "Mesa", "AZ", 1, {})
        self.assertEqual(page.remove_listener.call_count, 2)
