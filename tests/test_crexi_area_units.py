"""Offline checks for Crexi building area evidence and suite comparisons."""
import unittest

import tests
from server.steps import crexi
from server.terms_quality import assess_terms


class CrexiBuildingAreaTests(unittest.TestCase):
    def detail(self, summary="", **dom):
        text = f"Building Details\n{summary}\nSpaces\n"
        return crexi.parse_detail_text(text, "", dom={
            "spaces": ["Suite A\n$12/SF/YR\n1,150 SqFt"], **dom})

    def test_counts_and_non_sf_units_are_not_building_area(self):
        for label, value in (("Total Building Units", "7"), ("Total Buildings", "7"),
                             ("Total Building Stories", "7"), ("Total Building Acres", "7"),
                             ("Building Area", "7"), ("Total Building SqFt", "7 acres"),
                             ("Building Size", "7 ha"), ("Building SqFt", "$7"),
                             ("Building SqFt", "7 - 8 SF")):
            with self.subTest(label=label, value=value):
                for data in (self.detail(f"{label}\n{value}"),
                             self.detail(building_rows=[[label, value]])):
                    self.assertIsNone(data["building_sf"])
                    self.assertFalse(data["term_conflicts"])
                    terms = assess_terms(data, data["spaces"][0])
                    self.assertEqual((terms["area_sf"], terms["base_monthly"]), (1150, 1150))

    def test_dom_rejects_unpaired_values_and_legacy_unlabeled_numbers(self):
        self.assertIsNone(self.detail(building="7")["building_sf"])
        self.assertEqual(self.detail(building="34,000 SF")["building_sf"], 34000)
        self.assertIsNone(self.detail("Total Building SqFt\n7", building_rows=[["Total Building SqFt", None]])["building_sf"])
        self.assertEqual(self.detail("Total Building SqFt\n7,600", building="7")["building_sf"], 7600)
        rows = [["Total Building SqFt", "7,600"], ["Total Building Units", "7"]]
        self.assertEqual(self.detail(building_rows=rows)["building_sf"], 7600)
        self.assertIsNone(self.detail(building_rows=rows + [["Building SF", "8000"]])["building_sf"])

    def test_unrelated_fields_do_not_hide_real_area_and_conflicts(self):
        for rows in ([], [["Total Building Units", "7"]], [["Total Building SqFt", "5000"]]):
            data = self.detail("Total Building SqFt\n900", building_rows=rows)
            self.assertTrue(data["term_conflicts"])
            self.assertIsNone(assess_terms(data, data["spaces"][0])["base_monthly"])
        data = self.detail(building_rows=[["Building SF", "5000"], ["Total Building SqFt", "900"]])
        self.assertTrue(data["term_conflicts"])
        self.assertIsNone(assess_terms(data, data["spaces"][0])["base_monthly"])

    def test_valid_sf_labels_preserve_real_conflicts(self):
        for label, raw in (("Total Building SqFt", "900"), ("Building SF", "900 SF"),
                           ("Building Size", "900 Sq. Ft."), ("Building Area (SF)", "900")):
            with self.subTest(label=label):
                for data in (self.detail(f"{label}: {raw}"), self.detail(building_rows=[[label, raw]])):
                    self.assertEqual(data["building_sf"], 900)
                    self.assertTrue(data["term_conflicts"])
                    self.assertIsNone(assess_terms(data, data["spaces"][0])["base_monthly"])

    def test_api_sf_and_explicit_incompatible_units(self):
        for field in ("totalBuildingSqft", "buildingSqft"):
            self.assertEqual(crexi._api_metadata({field: "7,600 SqFt"})[0], 7600)
            self.assertIsNone(crexi._api_metadata({field: "7 acres"})[0])
            for unit in ("buildingAreaUnit", "buildingSizeUnit"):
                self.assertIsNone(crexi._api_metadata({field: 7, unit: "Acres"})[0])
        self.assertIsNone(crexi._api_metadata({"totalBuildingUnits": 7})[0])
        self.assertIsNone(crexi._api_metadata({"totalBuildingSqft": 7, "buildingAreaUnit": "SF",
                                              "buildingSizeUnit": "AC"})[0])

    def test_api_non_sf_suite_must_not_use_the_sf_field_as_area(self):
        lease = {"rentableSqft": 1150, "leaseRate": {"perSqftAnnual": 12}}
        for units in ({"sizeUnit": "sqm"}, {"areaUnit": "m²"}, {"sizeUnit": "Hectare"},
                      {"areaUnit": "SF", "sizeUnit": "Acres"}):
            data = crexi._candidate_from_item({"leaseDetails": [{**lease, **units}]})
            space, = data["spaces"]
            self.assertFalse(data["area"] or space["size"])
            self.assertTrue(data["price_uncertain"])
            self.assertIsNone(assess_terms(data, space)["base_monthly"])

    def test_api_contradictory_building_sizes_cannot_approve_rent(self):
        data = crexi._candidate_from_item({
            "totalBuildingSqft": 2000, "buildingSqft": 900,
            "leaseDetails": [{"rentableSqft": 1150, "leaseRate": {"perSqftAnnual": 12}}]})
        self.assertTrue(data["price_uncertain"])
        self.assertTrue(data["term_conflicts"])
        self.assertIsNone(assess_terms(data, data["spaces"][0])["base_monthly"])
