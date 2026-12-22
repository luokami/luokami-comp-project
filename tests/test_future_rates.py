"""Offline checks for LoopNet and CityFeet quote extraction."""
import unittest
from unittest.mock import Mock, patch

import tests  # isolate local configuration and the live database
from server.steps import cityfeet, loopnet


class FutureRatesTests(unittest.TestCase):
    def test_range_crossing_budget_is_not_an_exact_rent(self):
        raw = "$54.00 - $63.00 USD/SF/YR"
        card = cityfeet._parse_card("123 Main St\nBirmingham, AL 35203\n" + raw + "\n1,055 SF")
        self.assertEqual((card["price"], card["area"]), (raw, "1055"))
        self.assertEqual(loopnet._parse_price("Rental Rate: " + raw), raw)
        self.assertIsNone(loopnet.monthly_price(raw, "1055"))
        self.assertEqual(loopnet.monthly_price("$54.00 USD/SF/YR", "1055"), 4747.50)
        self.assertEqual(loopnet.monthly_price("$63.00 USD/SF/YR", "1055"), 5538.75)

    def test_qualified_quotes_never_collapse_to_an_endpoint(self):
        for raw in ("$54–63 USD/SF/YR", "$54/SF/YR to $63/SF/YR",
                    "$1,500/MO - 2,000", "$1,500/MO\n-\n$2,000/MO",
                    "From:\n$1,500/MO", "$500/MO\nper desk", "CAM\n$5/SF/YR",
                    "From $1,500/MO", "Starting at\n$1,500/MO", "$1,500/MO+",
                    "$500/MO per desk", "$500/person/MO", "$24/SF", "$1,500",
                    "$1,500/MO\n$2,000/MO", "$54/SF/YR\nand up",
                    "$1,500/MO\n(per seat)", "$1,000/MO\nAnd above", "$54 USD/SF/YR\nStarting at",
                    "-$54/SF/YR", "$1,00/MO", "$0/MO", "$54/SF/YR – 63"):
            with self.subTest(raw=raw):
                self.assertIsNone(loopnet.monthly_price(raw, "1055"))
                self.assertIsNone(loopnet.monthly_price(loopnet._parse_price(raw), "1055"))
                card = cityfeet._parse_card(raw + "\n1,055 SF")
                self.assertIsNone(loopnet.monthly_price(card["price"], card["area"]))

    def test_explicit_prices_and_yearly_totals(self):
        for raw, expected in (("$1,250.50 USD/MO", 1250.5), ("$18,000/YR", 1500),
                              ("$2.50/sqft/mo", 2500), ("$24 per square foot per year", 2000),
                              ("$24.00 SF/YR", 2000), ("$24/SF/YR（Ste 301 1000 SF）", 2000)):
            with self.subTest(raw=raw):
                self.assertEqual(loopnet.monthly_price(raw, "1,000 SF"), expected)

    def test_area_has_to_be_unique_and_available(self):
        for area in ("1,055–2,000 SF", "500 SF to 1,055 SF", "500 - 1,055 SF",
                     "500 SF\n1,055 SF", "500 SF\n-\n1,055 SF", "From 500 SF",
                     "Total Building Size\n120,000 SF", "Total Building Size: 120,000 SF",
                     "10 PPL", "1,055+ SF", "$54 SF/YR"):
            with self.subTest(area=area):
                self.assertEqual(loopnet._parse_area(area), "")
                card = cityfeet._parse_card("$54 USD/SF/YR\n" + area)
                self.assertEqual(card["area"], "")
        self.assertEqual(loopnet._parse_area("Available Space: 1,055 SF\nBuilding Size 120,000 SF"), "1055")

    def test_suite_rows_remain_independent(self):
        rows = [("A", "1,055 SF", "$54 - $63 USD/SF/YR"),
                ("B", "800–1,055 SF", "$54 USD/SF/YR"),
                ("C", "800 SF", "From $1,250 USD/MO"),
                ("D", "1,500 SF", "$12 USD/SF/YR"),
                ("E", "1,500 SF", "$1,375 USD/MO")]
        page = Mock()
        page.evaluate.return_value = [dict(name=n, size=s, rate=r) for n, s, r in rows]
        for parsed in (loopnet._parse_spaces(page), cityfeet._spaces_from_rows(rows)):
            self.assertEqual([r["monthly"] for r in parsed], [None, None, None, 1500, 1375])
        pair = cityfeet._spaces_from_rows([["Ste 701", "Office", "500 SF", "$500/MO", "$800/MO"]])
        self.assertIsNone(pair[0]["monthly"])

    def test_placeholder_and_split_area_in_suite_table(self):
        rows = [["Ste 1", "Office", "200 SF", "--", "$1,750 /MO"],
                ["Ste 2", "Office", "500", "–", "1,055 SF", "$54.00 USD/SF/YR"]]
        self.assertEqual([r["monthly"] for r in cityfeet._spaces_from_rows(rows)], [1750, None])
        self.assertEqual(loopnet._parse_area("1,055 SF of Office Space Available"), "1055")

    def test_cityfeet_detail_does_not_substitute_building_size(self):
        page = Mock()
        page.title.return_value = "123 Main St"
        with (patch.object(cityfeet.browser, "new_listing_page", return_value=page),
              patch.object(cityfeet.browser, "goto_retry", return_value=Mock(status=200)),
              patch.object(cityfeet.browser, "stop_requested", return_value=False),
              patch.object(cityfeet.browser, "safe_close")):
            for quote in ("$938 - $1,500 USD/MO", "$938/MO to $1,500/MO", "From $938 USD/MO",
                          "$54 - $63 USD/SF/YR", "$54 USD/SF/YR"):
                with self.subTest(quote=quote):
                    body = quote + "\nTotal Building Size\n100,000 SF"
                    page.evaluate.return_value = {"body": body}
                    detail = cityfeet.fetch_broker_info("https://www.cityfeet.com/cont/listing/example/")
                    self.assertEqual((detail["price"], detail["area"]), (quote, ""))
                    self.assertEqual(cityfeet._monthly_from_text(body), (None, quote))
            page.evaluate.return_value = {"body": "$54 USD/SF/YR\nAvailable Space\n1,055 SF"}
            self.assertEqual(cityfeet.fetch_broker_info("https://www.cityfeet.com/cont/listing/example/")["area"], "1055")
            self.assertEqual(cityfeet._monthly_from_text("$938 USD/MO"), (938, "$938 USD/MO"))
