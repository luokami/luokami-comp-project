"""离线回放列表卡片、查询结果和页码标记不同步的情况。"""
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import cbre, paginate
from tests import test_officespace_paging as fixtures


class CbreRenderTests(unittest.TestCase):
    def setUp(self):
        self.pg = Mock()
        self.enterContext(patch.object(cbre.browser, "new_page_in", return_value=self.pg))
        self.enterContext(patch.object(cbre.browser, "safe_close"))
        self.enterContext(patch.object(cbre.browser, "stop_requested", return_value=False))
        self.enterContext(patch.object(cbre, "_open"))
        self.enterContext(patch.object(cbre.card_capture, "shot", return_value=""))
        self.enterContext(patch.object(cbre, "_apply_office_filter", side_effect=self.validate))
        self.queries = 0
        self.old, self.new = [dict(url=f"https://www.cbre.com/properties/details/US-SMPL-{i}/mesa",
                                   text=f"Office For Lease\n{i} Example St\nMesa, AZ 85201\n1,250 sqft")
                              for i in (101, 102)]
        self.pg.evaluate.side_effect = self.evaluate
        self.frames = []
        self.body = "Office for lease"

    def validate(self, pg, city, state, page, query, **kwargs):
        self.query = query
        self.queries += 1
        query.update(office_ids={"us-smpl-102"}, office_empty=False,
                     validated_office_response=query.get("office_response"))

    def evaluate(self, js):
        if js == cbre._CARDS_JS:
            return self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]
        return self.body

    def search(self):
        return cbre.search_candidates("Mesa", "AZ", 0, 5000, page=2)

    def test_stable_old_city_cards_do_not_cut_short_new_render(self):
        self.frames = [[self.old]] * 12 + [[self.old, self.new]] * 2
        result = self.search()
        self.assertEqual(result["page_ids"], ["us-smpl-102"])
        self.assertEqual([c["listing_url"] for c in result["candidates"]], [self.new["url"]])
        self.assertEqual(self.queries, 1)
        self.pg.reload.assert_not_called()

    def test_stale_page_never_counts_as_empty(self):
        self.frames = [[self.old]]
        result = self.search()
        self.assertEqual(result["status"], "fail")
        self.assertIn("0/1", result["message"])
        self.assertFalse(result.get("not_found"))
        self.assertFalse(result["candidates"])

    def test_new_filter_response_requires_revalidation(self):
        self.frames = [[self.old], [self.new]]
        def refresh(ms):
            if self.queries == 1:
                self.query["office_response"] = object()
        self.pg.wait_for_timeout.side_effect = refresh
        self.assertEqual(self.search()["status"], "pass")
        self.assertEqual(self.queries, 2)

    def test_denial_during_render_takes_precedence(self):
        self.frames = [[self.old]]
        error = cbre.listing_access.failure("denied", blocked=True, http_status=403)
        self.pg.wait_for_timeout.side_effect = lambda ms: self.query.update(error=error)
        result = self.search()
        self.assertEqual(result["http_status"], 403)
        self.assertTrue(result["blocked"])
        self.pg.wait_for_timeout.assert_called_once()


class OfficeRenderTests(unittest.TestCase):
    setUp = fixtures.OfficePagingTests.setUp
    evaluate = fixtures.OfficePagingTests.evaluate

    def test_waits_for_late_marker_without_clicking_twice(self):
        self.marker = 1
        next(self.reader)
        self.pending = [fixtures.cards(201)]
        def tick(ms):
            if self.pg.wait_for_timeout.call_count >= 15:
                self.marker = 2
        self.pg.wait_for_timeout.reset_mock()
        self.pg.wait_for_timeout.side_effect = tick
        self.assertEqual(next(self.reader)["page_ids"], ["201"])
        self.assertEqual(len(self.clicks), 1)
        self.navigate.assert_called_once()

    def test_automatic_append_does_not_skip_real_second_page(self):
        self.marker = 1
        next(self.reader)
        self.current = fixtures.cards(101, 102, 103)
        self.assertIsNone(next(self.reader)["page_ok"])
        self.pending = [fixtures.cards(201)]
        self.marker = 2
        result = next(self.reader)
        self.assertEqual(result["page_ids"], ["201"])
        self.assertTrue(self.clicks[0].endswith("(2)"))
        self.assertEqual(len(self.clicks), 1)

    def test_disappearing_conflicting_marker_is_not_confirmation(self):
        self.marker = 1
        next(self.reader)
        self.pending = [fixtures.cards(201)]
        def read(js):
            if js == paginate._MARKER_JS:
                value, self.marker = self.marker, 0
                return value
            return self.evaluate(js)
        self.pg.evaluate.side_effect = read
        result = next(self.reader)
        self.assertEqual(result["status"], "fail")
        self.assertFalse(result["candidates"])
        self.assertFalse(result.get("not_found"))

    def test_old_marker_and_empty_banner_do_not_confirm_end(self):
        self.marker = 1
        next(self.reader)
        self.pending = [[]]
        self.body = "No matching results"
        result = next(self.reader)
        self.assertEqual(result["status"], "fail")
        self.assertFalse(result.get("not_found"))
        self.assertEqual(len(self.clicks), 1)

    def test_challenge_during_transition_stops_immediately(self):
        next(self.reader)
        self.pg.wait_for_timeout.reset_mock()
        self.body = "Verify you are human"
        self.assertTrue(next(self.reader)["blocked"])
        self.pg.wait_for_timeout.assert_called_once()

    def test_late_navigation_denial_wins_over_successful_render(self):
        self.marker = 1
        next(self.reader)
        self.pending = [fixtures.cards(201)]
        self.marker = 2
        response = Mock(status=403, frame=self.pg.main_frame, headers={})
        response.request.is_navigation_request.return_value = True
        self.browser.shot.side_effect = lambda *a, **kw: self.pg.on.call_args.args[1](response)
        result = next(self.reader)
        self.assertEqual(result["http_status"], 403)
        self.assertFalse(result["candidates"])

    def test_navigation_denial_wins_over_end_control(self):
        from server.steps import officespace
        next(self.reader)
        self.mode = "end"
        def read(js):
            if officespace._ADVANCE_JS in js:
                response = Mock(status=403, frame=self.pg.main_frame, headers={})
                response.request.is_navigation_request.return_value = True
                self.pg.on.call_args.args[1](response)
            return self.evaluate(js)
        self.pg.evaluate.side_effect = read
        result = next(self.reader)
        self.assertEqual(result["http_status"], 403)
        self.assertFalse(result.get("not_found"))

    def test_append_does_not_jump_over_unconfirmed_page(self):
        for value in (0, 4):
            with self.subTest(marker=value):
                from server.steps import officespace
                self.marker = 1
                self.current = fixtures.cards(101, 102)
                reader = officespace.search_pages("Los Angeles", "CA", 0, 5000)
                self.addCleanup(reader.close)
                next(reader)
                self.marker = value
                self.current = fixtures.cards(101, 102, 103)
                self.assertEqual(next(reader)["status"], "fail")
                self.assertFalse(self.clicks)
