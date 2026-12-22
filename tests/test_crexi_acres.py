"""Crexi acreage and mislabeled rentable square feet, replayed without network access."""
import unittest

import tests
from server.steps import crexi
from server.terms_quality import assess_terms


class CrexiAcreTests(unittest.TestCase):
    def test_land_header_overrides_truncated_rentable_sqft(self):
        row = "#1\nUndisclosed\n5.18 Acre\nSpace / Unit\n#1\nRentable SqFt\n5"
        text = "Building Details\nProperty Type\nLand\nSpaces\n" + row + "\nRequest Floorplan"
        for dom in ({}, {"spaces": [row]}):
            result = crexi.parse_detail_text(text, "", dom=dom)
            space, = result["spaces"]
            self.assertEqual(space["area_raw"], "5.18 Acre")
            self.assertFalse(assess_terms({}, space)["area_sf"])
            self.assertIn("5.18 Acre", result["term_conflicts"][0])
            self.assertIsNone(space["monthly"])

    def test_office_in_same_listing_keeps_its_own_square_feet(self):
        text = ("Building Details\nTotal Building SqFt\n5,000\nSpaces\n"
                "Lot A\n$24/SF/YR\n5 AC\nSpace / Unit\nLot A\nRentable SqFt\n5\n"
                "Suite B\n$24/SF/YR\n1,200 SqFt\nSpace / Unit\nSuite B\nRentable SqFt\n1,200\n"
                "Building description\nOn 5 acres")
        land, office = crexi.parse_detail_text(text, "")["spaces"]
        self.assertIsNone(land["monthly"])
        self.assertFalse(land["size"])
        self.assertEqual((office["size"], office["monthly"]), ("1200", 2400))

    def test_api_does_not_price_unverified_land_as_square_feet(self):
        lease = {"rentableSqft": 5, "leaseRate": {"perSqftAnnual": 24}}
        for extra in ({"areaUnit": "Acre"}, {"rentableAcres": 5.18}, {"spaceSubtype": "Land"},
                      {"rentableAcresMin": 5}, {"rentableAcresMax": 6},
                      {"rentableAcresMin": 5, "rentableAcresMax": 6}):
            data = crexi._candidate_from_item({"leaseDetails": [{**lease, **extra}]})
            self.assertFalse(data["area"])
            self.assertIsNone(data["spaces"][0]["monthly"])
            self.assertTrue(data["price_uncertain"])
        land, office = crexi._item_spaces({
            "propertyType": "Land", "acreage": 5.18,
            "leaseDetails": [lease, {**lease, "spaceSubtype": "Office", "rentableSqft": 1000}]})
        self.assertFalse(land["size"])
        self.assertEqual(office["monthly"], 2000)
