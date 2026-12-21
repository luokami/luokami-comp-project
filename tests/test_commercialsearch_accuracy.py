"""Offline regressions for the shared listing parser and CommercialSearch pages."""
import unittest
from unittest.mock import Mock, patch

import tests
from server import pipeline, store
from server.steps import commercialcafe as cafe, commercialsearch as search


ADDRESS = "123 Example Street, Downtown, Birmingham, AL 35203"
OTHER = "200 Main Rd, Birmingham, AL"
URL = "https://www.commercialsearch.com/commercial-property/us/al/birmingham/123-example/"
LIST = "https://www.commercialsearch.com/office/us/al/birmingham/"
CARD = {"url": URL, "text": ADDRESS}


class CampusAddressTests(unittest.TestCase):
    def test_suite_suffix_does_not_hide_other_building(self):
        for suffix in (" #200", ", Suite 200", " Ste. 200", " Unit 200", " #200–202", " NE #200"):
            road = "West Capitol Drive" + (" NE" if suffix.startswith(" NE") else "")
            body = (f"19265 {road}, Brookfield, WI 53045\n1 Office Space\n"
                    f"19275 West Capitol Drive{suffix}\nSpace Type\nGeneral Office\n"
                    "Lease Rate\n$17.95/SF/YR\nTotal Space\n2,343 SF\nSee Details\nContacts")
            info = search._detail_fields({"body": body})
            self.assertTrue(info["shared_gallery"])
            self.assertTrue(info["spaces"][0]["building_unverified"])
            self.assertIsNone(info["spaces"][0]["monthly"])
            same = search._detail_fields({"body": body.replace("19275", "19265")})
            self.assertEqual(same["spaces"][0]["monthly"], 3504.74)

    def test_suite_with_separate_street_number_cannot_price_the_title_building(self):
        body = ("400 Airpark Center Drive, Nashville, TN 37217\n1 Office Space\n"
                "412 Airpark Center Drive\nSpace Type\nFlex - Office\nLease Rate\n"
                "$17.50/SF/YR\nTotal Space\n6,419 SF\nSee Details\nContacts")
        for feed in (cafe, search):
            row, = feed._detail_fields({"body": body})["spaces"]
            self.assertTrue(row["building_unverified"])
            self.assertIsNone(row["monthly"])
            row, = feed._detail_fields({"body": body.replace("412 Airpark", "400 Airpark")})["spaces"]
            self.assertEqual(row["monthly"], 9361.04)


class CommercialSearchAccuracyTests(unittest.TestCase):
    def test_duplicate_link_variants_do_not_invalidate_a_complete_page(self):
        pg = Mock()
        pg.evaluate.return_value = [CARD, {**CARD, "url": URL.rstrip("/") + "#map"}]
        self.assertEqual(list(search._read_cards(pg, set()).values()), [CARD])
        pg.wait_for_timeout.assert_called_once_with(900)

    def test_conflicting_cards_keep_page_pending(self):
        for bad, reason in (({"url": URL.rstrip("/"), "text": OTHER}, "地址冲突"),):
            with self.subTest(reason=reason):
                pg = Mock(url=LIST)
                pg.evaluate.side_effect = lambda script: [CARD, bad] if script == cafe._CARDS_JS else "Office"
                with patch.object(search.browser, "new_page_in", return_value=pg), \
                        patch.object(search.browser, "goto_retry", return_value=None) as navigate, \
                        patch.object(cafe, "_wait_challenge"), patch.object(search.browser, "shot", return_value=""), \
                        patch.object(search.browser, "safe_close"):
                    result = search.search_candidates("Birmingham", "AL", 0, 2000)
                self.assertEqual(result["status"], "fail")
                self.assertFalse(result.get("not_found") or result.get("blocked") or result["candidates"])
                self.assertIn(reason, result["message"])
                self.assertNotIn(URL, result["message"])
                navigate.assert_called_once()

    def test_partial_frame_cannot_confirm_a_complete_frame(self):
        pg = Mock()
        partial = [CARD, {"url": URL + "second", "text": ""}]
        pg.evaluate.side_effect = [partial, [CARD], [CARD]]
        self.assertEqual(list(search._read_cards(pg, set()).values()), [CARD])
        self.assertEqual(pg.evaluate.call_count, 3)

    def test_waits_for_address_and_delayed_cards(self):
        pg = Mock()
        full = [CARD, {"url": URL.replace("123-example", "200-main"), "text": OTHER}]
        pg.evaluate.side_effect = [[{"url": URL, "text": ""}], [CARD], full, full]
        self.assertEqual(list(search._read_cards(pg, set()).values()), full)
        self.assertEqual(pg.evaluate.call_count, 4)

    def test_unloaded_cards_are_not_seen_and_tracking_is_not_fresh(self):
        pg = Mock()
        pg.evaluate.return_value = [{"url": URL, "text": "Loading..."}]
        diagnostics = {}
        self.assertTrue(search._read_cards(pg, set(), diagnostics))
        self.assertEqual(diagnostics["skipped"], [store.canonical_listing_url(URL)])
        pg.evaluate.return_value = [{**CARD, "url": URL + "?utm_source=map#results"}]
        keys = search._read_cards(pg, {store.canonical_listing_url(URL)})
        self.assertEqual(list(keys), [store.canonical_listing_url(URL)])

    def test_same_street_with_optional_neighborhood_only_enters_queue_once(self):
        plain = "123 Example St, Birmingham, AL"
        for first, second in (("commercialsearch", "commercialcafe"), ("commercialcafe", "commercialsearch")):
            with self.subTest(first=first), patch.object(store, "city_listing_addresses", return_value=[]):
                stream = [{"source": first, "address": ADDRESS}, {"source": second, "address": plain},
                          {"source": "commercialsearch", "address": OTHER}]
                actual = list(pipeline._filter_search_duplicates(stream, "Birmingham", first))
                self.assertEqual(actual, [stream[0], stream[2]])

    def test_historical_address_zip_and_numbered_roads(self):
        old = [("123 Example St, Birmingham, AL 35203", "crexi"),
               ("500 Highway 31, Birmingham, AL", "commercialsearch")]
        addresses = [ADDRESS, ADDRESS.replace("35203", "35209"), "500 Highway 42, Birmingham, AL"]
        with patch.object(store, "city_listing_addresses", return_value=old):
            actual = list(pipeline._filter_search_duplicates(
                [{"address": a} for a in addresses], "Birmingham", "commercialsearch"))
        self.assertEqual([c["address"] for c in actual], addresses[1:])

    def test_address_split_and_trailing_country(self):
        for address in ("123 Valley St\nHomewood, AL 35209", "123 Valley St, Homewood, AL 35209, USA"):
            data = cafe._detail_fields({"body": address + "\nFor Lease\n$1,200/MO\nAvailable Space\n800 SF"})
            self.assertEqual(data["address"], "123 Valley St, Homewood, AL 35209")
            self.assertTrue(pipeline._different_building(ADDRESS, data["address"]))
        with patch.object(cafe, "fetch_broker_info", return_value={"price": "$1,200/MO"}):
            self.assertTrue(search.fetch_broker_info(URL)["unverified_address"])

    def test_hidden_suite_boundaries_do_not_leak_prices(self):
        for name in ("Suite#202", "Suite202", "Floor 2", "Ground Floor", "Ste. 203", "Unit B"):
            with self.subTest(name=name):
                text = f"Suite 101\nTotal Space\n500 SF\n{name}\nLease Rate\n$24/SF/YR"
                result = cafe._detail_fields({"body": text})
                self.assertEqual(len(result["spaces"]), 2)
                self.assertFalse(any(s["monthly"] for s in result["spaces"]))

    def test_closed_units_non_base_rent_and_lower_bounds(self):
        for raw in ("$1,200/MO+", "$1,200/MO and up", "Additional Rent\n$24/SF/YR",
                    "Electricity\n$24/SF/YR", "$1,200/MO\nStatus: Leased"):
            with self.subTest(quote=raw):
                result = cafe._detail_fields({"body": "Suite A\n500 SF\n" + raw})
                self.assertFalse(any(s["monthly"] for s in result["spaces"]))
                self.assertTrue(result["price_uncertain"])

    def test_invalid_domain_and_state_level_redirect(self):
        with patch.object(cafe, "fetch_broker_info") as fetch:
            self.assertTrue(search.fetch_broker_info(URL.replace("commercialsearch.com", "example.org"))["gone"])
            fetch.assert_not_called()
        pg = Mock(url="https://www.commercialsearch.com/office/us/al/")
        pg.evaluate.side_effect = [[CARD], [CARD], ""]
        with patch.object(search.browser, "new_page_in", return_value=pg), \
                patch.object(search.browser, "goto_retry"), patch.object(cafe, "_wait_challenge"), \
                patch.object(search.browser, "shot", return_value=""), patch.object(search.browser, "safe_close") as close:
            result = search.search_candidates("Birmingham", "AL", 0, 2000)
        self.assertFalse(result["candidates"])
        self.assertFalse(result.get("bad_city"))
        close.assert_called_once_with(pg)

    def test_url_probe_requires_a_new_page_and_preserves_filters(self):
        page = Mock(url=LIST)
        requests = []
        other = {"url": URL.replace("123-example", "200-main"), "text": OTHER}

        def read(script, *args):
            if script == cafe._CARDS_JS:
                return [other if len(requests) > 1 else CARD]
            if script == cafe._PAGES_JS:
                return {"current": len(requests), "maxPage": 2, "totalListings": 55}
            return ""

        page.evaluate.side_effect = read
        with patch.object(search.browser, "new_page_in", return_value=page), \
                patch.object(search.browser, "goto_retry", side_effect=lambda pg, url, **kw: requests.append(url)), \
                patch.object(search.browser, "shot", return_value=""), patch.object(search.browser, "safe_close"), \
                patch.object(cafe, "_wait_challenge"):
            result = search.search_candidates("Birmingham", "AL", 100, 2000, page=2)
        self.assertEqual(requests[1], requests[0] + "&Page=2")
        self.assertIn("PriceMax=2000", requests[1])
        self.assertEqual([c["address"] for c in result["candidates"]], [OTHER])
