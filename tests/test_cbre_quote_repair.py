import unittest

from server.steps import cbre


class CbreQuoteRepair(unittest.TestCase):
    def parse(self, text):
        lines = cbre._detail_lines(text)
        price = cbre._detail_rate(lines)
        spaces = cbre._detail_spaces(lines, price)
        return price, cbre._detail_area(lines, spaces), spaces

    def test_split_rate_and_area(self):
        for label in ("Available Area", "Available Size", "Total Available Space"):
            self.assertEqual(self.parse(f"Lease Rate\n$3.25/sqft\n/mo\n{label}\n1,435 SF")[:2],
                             ("$3.25/SF/MO", "1435"))

    def test_suite_period(self):
        for field in ("Lease Rate ($/SF/YR)\n24", "Asking Rate: $24/sqft\n/yr",
                      "Lease Rate\n$24/sqft\nper year"):
            rows = self.parse("Spaces Available\nSuite 210\n1,435 SF\n" + field)[2]
            self.assertEqual(rows[0]["monthly"], 2870, field)

    def test_ambiguous(self):
        for field in ("$2.25/sqft", "$5.75", "$3/sqft\n/mo\nand up",
                      "$3/sqft\n/mo\n- $5/sqft/mo", "$3/sqft\nStatus\n/mo",
                      "$3/sqft\n/mo\nper desk"):
            self.assertFalse(self.parse("Lease Rate\n" + field)[0], field)
        for area in ("Building Size", "Minimum Space Available", "Spaces Available\nAvailable Area"):
            self.assertFalse(self.parse(area + "\n1,435 SF")[1])

    def test_split_bounds(self):
        for tail in ("to 36", "- 36", "or more", "36", "+"):
            quote = "Lease Rate ($/SF/YR)\n24\n" + tail
            self.assertFalse(self.parse(quote)[0], tail)
            rows = self.parse("Spaces Available\nSuite 210\n1,435 SF\n" + quote)[2]
            self.assertIsNone(rows[0]["monthly"], tail)
        self.assertFalse(self.parse("Available Size\n1,435 SF\nto 3,500 SF")[1])

    def test_parking_is_not_rent(self):
        for value in ("Asking rate: $350/mo", "Asking Rate\n$350/mo", "Asking Rate ($/SF/YR)\n24"):
            text = "Parking\n" + value
            self.assertFalse(self.parse(text)[0])
            self.assertIsNone(self.parse("Spaces Available\nSuite 210\n1,435 SF\n" + text)[2][0]["monthly"])

    def test_reasons(self):
        for quote, summary, part in (("$3.65/sqft", "", "按月或按年"), ("", "", "需询价"),
                                     ("", "$2.70 - $3", "区间"), ("$1.95 FSG", "", "面积")):
            self.assertIn(part, cbre.suite_quote_issue([{"raw_price": quote}], summary))
