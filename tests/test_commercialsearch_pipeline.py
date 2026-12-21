"""Offline CommercialSearch pagination through real parsing, TaskRunner and SQLite."""
import queue
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import tests
from tests import test_backup_pipeline as backup
from tests import test_listing_pipeline as fixtures
from server import pipeline, store
from server.steps import commercialcafe as cafe
from server.steps import commercialsearch as search


_ROOT = "https://www.commercialsearch.com"
_LIST = cafe._list_url("Birmingham", "AL", 1, base=search._BASE, price_max=2000)
_REDIRECTED = _ROOT + "/office/us/al/birmingham/"
_DETAIL = _ROOT + "/commercial-property/us/al/"
_A = _DETAIL + "birmingham/123-example-st/"
_B = _DETAIL + "birmingham/456-sample-st/"
_C = _DETAIL + "birmingham/789-third-st/"
_OTHER = _DETAIL + "homewood/100-valley-rd/"
_ADDRESSES = {
    _A: "123 Example St, Birmingham, AL 35203",
    _B: "456 Sample St, Birmingham, AL 35203",
    _C: "789 Third St, Birmingham, AL 35203",
    _OTHER: "100 Valley Rd, Homewood, AL 35209",
}


class CommercialSearchPipelineTests(unittest.TestCase):
    def setUp(self):
        fixtures.ListingPipelineTests.setUp(self)
        self.enterContext(patch.object(pipeline, "queue", SimpleNamespace(
            Queue=backup._OfflineQueue, Empty=queue.Empty, Full=queue.Full,
        )))
        self.enterContext(patch.object(cafe, "browser", pipeline.browser))
        self.enterContext(patch.object(search, "browser", pipeline.browser, create=True))
        self.enterContext(patch.object(cafe, "_wait_challenge"))
        pipeline.browser.stop_requested.return_value = False
        pipeline.browser.new_page_in.side_effect = lambda *args, **kwargs: Mock()
        pipeline.browser.goto_retry.side_effect = self.goto
        pipeline.browser.shot.return_value = ""
        self.screens = [[_A]]
        self.blank_first_card = False
        self.card_price = ""
        self.missing_cards = set()
        self.detail_addresses = _ADDRESSES.copy()
        self.mode = "next"
        self.silent_fallback = False
        self.list_visits = []
        self.details = []
        self.clicks = []

    def goto(self, page, url, **kwargs):
        page.url = url
        if url in _ADDRESSES:
            self.details.append(url)
        else:
            self.list_visits.append((page, url))
            page.url = _REDIRECTED
        index = 0

        def evaluate(script, *args):
            nonlocal index
            if script == cafe._CARDS_JS:
                if self.blank_first_card:
                    self.blank_first_card = False
                    return [{"url": _A, "text": "Office\nFor Lease\n800 SF"}]
                return [{"url": link, "text": ("Office Space" if link in self.missing_cards or (index, link) in self.missing_cards else
                        f"{_ADDRESSES[link]}\nOffice\nFor Lease\n{self.card_price}\n800 SF")}
                        for link in self.screens[index]]
            if script == cafe._PAGES_JS:
                return {"current": 1 if self.silent_fallback or self.mode == "more" else index + 1,
                        "totalListings": 30 * len(self.screens), "maxPage": len(self.screens)}
            if script == getattr(search, "_NEXT_JS", None):
                if index + 1 >= len(self.screens):
                    return ""
                self.clicks.append((page, args[0]))
                index += 1
                return self.mode
            if script == "() => document.body.innerText":
                return "Office Space for Rent in Birmingham, AL"
            if script == cafe._DETAIL_JS:
                body = (f"{self.detail_addresses[url]}\nFor Lease\nSpaces Available\nSuite 101\n"
                        "Lease Rate\n$1,250/MO\nTotal Space\n800 SF\nContacts\nAvery Reed")
                return {"body": body, "contacts": [{
                    "name": "Avery Reed", "links": ["tel:205-555-0189", "mailto:avery@example.org"],
                }]}
            return []

        page.evaluate.side_effect = evaluate

    def run_city(self, manual=""):
        previous = {r["id"]: store.get_record(r["id"]) for r in store.list_records()}
        runner = pipeline.TaskRunner("offline-search", {
            "city": "Birmingham", "state": "AL", "source": "commercialsearch",
            "price_min": 500, "price_max": 2000, "workers": 1, "target": 5,
            "listing_urls": manual,
        })
        runner.run()
        logs = "\n".join(event.get("message", "") for event in runner.history)
        self.assertNotIn("Traceback", logs)
        self.last_runner = runner
        self.assertEqual(runner.approved, store.count_known(), logs)
        for record_id, original in previous.items():
            self.assertEqual(store.get_record(record_id), original)
        rows = [row for row in store.list_records() if row["id"] not in previous]
        self.assertTrue(all(row["source"] == "commercialsearch" for row in rows))
        self.assertEqual(len(rows), len({row["listing_url"] for row in rows}), logs)
        return {row["listing_url"]: row for row in rows}

    def assert_pagination_in_same_tab(self, *numbers):
        self.assertEqual([url for page, url in self.list_visits], [_LIST])
        page = self.list_visits[0][0]
        self.assertEqual(self.clicks, [(page, number) for number in numbers])
        pipeline.browser.safe_close.assert_any_call(page)

    def assert_valid(self, row):
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual(row["area"], "800")
        self.assertIn("1250", row["price"].replace(",", ""))
        self.assertEqual((row["agent"], row["phone"], row["email"]),
                         ("Avery Reed", "205-555-0189", "avery@example.org"))

    def test_missing_address_skips_one_listing_and_continues_next_page(self):
        self.screens = [[_A, _B], [_C]]
        self.missing_cards = {_B}
        rows = self.run_city()
        self.assertEqual(set(rows), {_A, _C})
        self.assertCountEqual(self.details, [_A, _C])
        key = store.page_key("Birmingham", "AL", 500, 2000, source="commercialsearch")
        self.assertEqual(store.page_seen_set(key), {2})
        self.assert_pagination_in_same_tab(2)

    def test_all_missing_page_does_not_prevent_next_page(self):
        self.screens = [[_A, _B], [_C]]
        self.missing_cards = {_A, _B}
        rows = self.run_city()
        self.assertEqual(set(rows), {_C})
        self.assertEqual(self.details, [_C])
        key = store.page_key("Birmingham", "AL", 500, 2000, source="commercialsearch")
        self.assertEqual(store.page_seen_set(key), {2})
        self.assert_pagination_in_same_tab(2)
        status = self.last_runner.source_progress.snapshot()["rows"]["commercialsearch"]
        self.assertEqual(status["listing"], "未完成")
        self.assertIn("待补查", status["issue"])

    def test_missing_address_filled_on_later_page_is_collected(self):
        self.screens = [[_A, _B], [_A, _B]]
        self.missing_cards = {(0, _B)}
        rows = self.run_city()
        self.assertEqual(set(rows), {_A, _B})
        self.assertCountEqual(self.details, [_A, _B])
        self.assert_pagination_in_same_tab(2)

    def test_all_historical_first_page_still_reaches_new_second_page(self):
        store.insert_record({"source": "commercialsearch", "address": _ADDRESSES[_A],
                             "listing_url": _A, "price": "$990/MO", "conclusion": "不通过"})
        self.screens = [[_A], [_B]]
        rows = self.run_city()
        self.assertEqual(set(rows), {_B})
        self.assertEqual(self.details, [_B])
        self.assert_valid(rows[_B])
        self.assert_pagination_in_same_tab(2)

    def test_commercialcafe_history_with_neighborhood_skips_duplicate_before_detail(self):
        store.insert_record({
            "source": "commercialcafe", "address": "123 Example St, Downtown, Birmingham, AL 35203",
            "listing_url": _A.replace("commercialsearch.com", "commercialcafe.com"),
            "price": "$990/MO", "conclusion": "不通过",
        })
        self.screens = [[_A, _B]]
        rows = self.run_city()
        self.assertEqual(set(rows), {_B})
        self.assertEqual(self.details, [_B])
        self.assert_valid(rows[_B])

    def test_first_render_missing_street_is_retried_until_card_has_address(self):
        self.blank_first_card = True
        rows = self.run_city()
        self.assertEqual(self.details, [_A])
        self.assertEqual(rows[_A]["address"], _ADDRESSES[_A])
        self.assert_valid(rows[_A])

    def test_two_line_wrong_city_detail_cannot_fall_back_to_priced_card(self):
        self.card_price = "$1,100/MO"
        self.detail_addresses[_A] = "123 Example St\nHomewood, AL"
        rows = self.run_city()
        self.assertEqual(self.details, [_A])
        self.assertEqual(rows[_A]["conclusion"], "不通过")
        self.assertEqual((rows[_A]["price"], rows[_A]["phone"], rows[_A]["email"]), ("", "", ""))
        self.assertEqual(store.count_known(), 0)
        pipeline.smarty.verify_address.assert_not_called()

    def test_repeated_first_page_stops_without_processing_duplicates(self):
        self.screens = [[_A], [_A], [_A], [_A]]
        self.silent_fallback = True
        rows = self.run_city()
        self.assertEqual(set(rows), {_A})
        self.assertEqual(self.details, [_A])
        self.assert_pagination_in_same_tab(2)

    def test_confirmed_page_two_with_same_cards_still_reaches_page_three(self):
        self.screens = [[_A], [_A], [_B]]
        rows = self.run_city()
        self.assertEqual(set(rows), {_A, _B})
        self.assertCountEqual(self.details, [_A, _B])
        self.assert_pagination_in_same_tab(2, 3)

    def test_partial_overlap_only_fetches_new_listing_once(self):
        self.screens = [[_A, _B], [_B, _C]]
        rows = self.run_city()
        self.assertEqual(set(rows), {_A, _B, _C})
        self.assertCountEqual(self.details, [_A, _B, _C])
        self.assert_pagination_in_same_tab(2)

    def test_load_more_appends_new_card_without_rechecking_old_card(self):
        self.screens = [[_A], [_A, _B]]
        self.mode = "more"
        rows = self.run_city()
        self.assertEqual(set(rows), {_A, _B})
        self.assertCountEqual(self.details, [_A, _B])
        self.assert_pagination_in_same_tab(2)

    def test_homewood_is_not_birmingham(self):
        self.screens = [[_OTHER, _A]]
        rows = self.run_city()
        self.assertEqual(set(rows), {_A})
        self.assertEqual(self.details, [_A])
        self.assert_valid(rows[_A])

    def test_manual_url_preserves_source_contact_and_rent_without_list_navigation(self):
        rows = self.run_city(_A)
        self.assertEqual(self.list_visits, [])
        self.assertEqual(set(rows), {_A})
        self.assert_valid(rows[_A])

    def test_manual_url_outside_city_is_not_stored(self):
        rows = self.run_city(_OTHER)
        self.assertEqual(rows, {})
        pipeline.smarty.verify_address.assert_not_called()
