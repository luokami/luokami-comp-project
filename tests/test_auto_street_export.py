import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image

import tests
from server import excel_export as excel


class AutoStreetExportTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.shots = []
        for index in range(3):
            path = self.root / f"r2648_maps_review_34_-118_{10 + index}_abc_100.png"
            Image.effect_noise((400, 300), 25 + index * 10).convert("RGB").save(path)
            self.shots.append(str(path))
        self.row = dict(id=2648, conclusion="通过", address="1425 W 7th St", screenshots=self.shots,
            listing_url="https://example.org/listing/2648",
            quality={"verification": {"address": "1425 W 7th St",
                "listing_url": "https://example.org/listing/2648",
                "street": {"status": "pass", "detail": {
                "conclusion": "pass", "valid_views": [1, 2, 3],
                "source_exteriors": [], "view_files": {str(i+1): p for i,p in enumerate(self.shots)},
                "view_checks": [{"view":i+1,"scene":"facade"} for i in range(3)]}}}})
        self.enterContext(patch("server.steps.streetview._usable_street_image", return_value=True))

    def test_all_confirmed_clear_angles_export_without_manual_choices_or_record_mutation(self):
        before = copy.deepcopy(self.row)
        report = excel._ImageReport()
        photos = excel._display_images(self.row, report)[1]
        self.assertCountEqual(photos, self.shots)
        self.assertEqual(report.shown_pending, [])
        self.assertEqual(report.pending, [])
        self.assertEqual(self.row, before)
        self.assertCountEqual(excel.qualifying_photos(self.row), self.shots)
        self.assertTrue(all(excel.street_view_choices(self.row).values()))

    def test_explicit_exclusion_wins_and_unusable_views_do_not_export(self):
        self.row["quality"]["street_export"] = {Path(self.shots[1]).name: False}
        self.assertNotIn(Path(self.shots[1]).name, excel.automatic_street_views(self.row))
        self.assertNotIn(self.shots[1], excel.display_photos(self.row))
        for path in (self.shots[0], self.shots[2]):
            Path(path).write_bytes(b"unreadable image")
        self.assertEqual(excel.display_photos(self.row), [])

    def test_non_facade_conflict_and_unpassed_record_are_not_automatic(self):
        detail = self.row["quality"]["verification"]["street"]["detail"]
        detail["view_checks"][1]["scene"] = "road"
        self.assertNotIn(Path(self.shots[1]).name, excel.automatic_street_views(self.row))
        detail["visible_number"] = "1427"
        self.assertFalse(excel.automatic_street_views(self.row))

        self.assertEqual(excel.display_photos(self.row), [])
        detail.pop("visible_number")
        detail["view_checks"][0]["number"] = "1427"
        self.assertNotIn(self.shots[0], excel.display_photos(self.row))
        self.row["conclusion"] = "待重试"
        self.assertFalse(excel.automatic_street_views(self.row))

    def test_collection_checks_the_future_passed_display_without_changing_record(self):
        from server import pipeline
        self.row["conclusion"] = "核查中"
        self.assertEqual(pipeline._approval_photo_count(self.row), 3)
        self.assertEqual(self.row["conclusion"], "核查中")

    def test_uncertain_facades_and_legacy_pixels_are_not_automatically_selected(self):
        street = self.row["quality"]["verification"]["street"]
        street["status"] = "suspect"
        street["detail"]["conclusion"] = "suspect"
        self.assertEqual(excel.display_photos(self.row), [])
        self.assertFalse(any(excel.street_view_choices(self.row).values()))
        self.row["quality"] = {}
        self.assertEqual(excel.display_photos(self.row), [])
        self.assertFalse(any(excel.street_view_choices(self.row).values()))

    def test_only_picked_view_is_checked_and_exported(self):
        detail = self.row["quality"]["verification"]["street"]["detail"]
        detail["valid_views"] = [2]
        self.assertEqual(excel.display_photos(self.row), [self.shots[1]])
        self.assertEqual(list(excel.street_view_choices(self.row).values()), [False, True, False])

    def test_old_explicit_choices_are_preserved_when_automatic_evidence_is_missing(self):
        self.row["quality"] = {"street_export": {Path(self.shots[1]).name: True}}
        self.assertEqual(excel.display_photos(self.row), [self.shots[1]])
        self.assertEqual(list(excel.street_view_choices(self.row).values()), [False, True, False])

    def test_matched_evidence_and_approved_names_cannot_bypass_bound_counterevidence(self):
        detail = self.row["quality"]["verification"]["street"]["detail"]
        detail["matched_views"] = [1, 2, 3]
        detail["view_checks"][1]["scene"] = "blocked"
        detail["view_checks"][2]["number"] = "999"
        approved = Path(self.shots[1]).with_name(Path(self.shots[1]).name.replace(
            "_maps_review_", "_photo_sv_ok_"))
        Path(self.shots[1]).rename(approved)
        self.row["screenshots"][1] = str(approved)
        self.assertEqual(excel.display_photos(self.row), self.shots[:1])
        self.assertEqual(list(excel.street_view_choices(self.row).values()), [True, False, False])

    def test_old_confirmed_angles_survive_without_per_view_checks(self):
        detail = self.row["quality"]["verification"]["street"]["detail"]
        detail["matched_views"] = [1, 3]
        detail.pop("view_checks")
        self.assertEqual(excel.display_photos(self.row), [self.shots[0], self.shots[2]])

    def test_unbound_new_obstructions_do_not_delete_old_approved_angles(self):
        approved = Path(self.shots[0]).with_name(Path(self.shots[0]).name.replace(
            "_maps_review_", "_photo_sv_ok_"))
        Path(self.shots[0]).rename(approved)
        self.row["screenshots"][0] = str(approved)
        street = self.row["quality"]["verification"]["street"]
        street["status"] = "suspect"
        street["detail"] = {"conclusion": "suspect", "view_checks": [
            {"view": 1, "scene": "blocked"}]}
        self.assertEqual(excel.display_photos(self.row), [str(approved)])
