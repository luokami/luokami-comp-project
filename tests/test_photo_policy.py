"""用临时图片验证通过门槛，避免访问业务截图或调用补图服务。"""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

import tests
from server import excel_export
from server.photo_policy import MIN_APPROVAL_PHOTOS, approval_photos


class PhotoPolicyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(excel_export.config, "SHOTS_DIR", self.root))
        self.row = dict(id=7, conclusion="核查中", address="111 Main St",
                        listing_url="https://example.org/7", screenshots=[], quality={})

    def photo(self, filename, color, offset=0):
        path = self.root / filename
        image = Image.new("RGB", (240, 160), color)
        draw = ImageDraw.Draw(image)
        draw.rectangle((25 + offset, 30, 200 + offset, 140), fill="tan")
        draw.rectangle((85 + offset, 80, 120 + offset, 140), fill="navy")
        image.save(path)
        self.row["screenshots"].append(str(path))
        return str(path)

    def matched_views(self):
        views = [self.photo(f"r7_maps_review_34_-118_{heading}_{'a' * 22}_100.png",
                            "skyblue", offset)
                 for heading, offset in [(297, 0), (315, 10)]]
        self.row["quality"]["verification"] = {
            "address": self.row["address"], "listing_url": self.row["listing_url"],
            "street": {"status": "pass", "detail": {
                "conclusion": "pass", "matched_views": [1, 2],
                "view_files": {"1": views[0], "2": views[1]},
                "view_checks": [{"view": n, "scene": "facade"} for n in (1, 2)],
            }},
        }
        return views

    def test_three_different_originals_required_without_verified_views(self):
        self.assertEqual(MIN_APPROVAL_PHOTOS, 3)
        self.assertEqual(excel_export._MIN_PHOTOS, MIN_APPROVAL_PHOTOS)
        for n, color in enumerate(("red", "green", "blue"), 1):
            with self.subTest(count=n):
                self.photo(f"r7_photo{n}.png", color)
                photos = approval_photos(self.row)
                self.assertEqual(photos, self.row["screenshots"])
                self.assertEqual(len(photos) >= MIN_APPROVAL_PHOTOS, n == 3)

    def test_original_and_two_verified_headings_on_one_panorama_are_three(self):
        original = self.photo("r7_photo1.png", "red")
        views = self.matched_views()
        before = deepcopy(self.row)
        self.assertEqual(approval_photos(self.row), [original, *views])
        self.assertEqual(self.row, before)

    def test_shared_gallery_images_remain_context_not_admission(self):
        self.photo("r7_photo1.png", "red")
        self.photo("r7_photo_rendered2.png", "green")
        views = self.matched_views()
        for flag in ("shared_gallery", "is_campus", "building_source"):
            with self.subTest(flag=flag), patch.dict(self.row["quality"], {flag: True}):
                self.assertEqual(approval_photos(self.row), views)

    def test_duplicate_missing_corrupt_foreign_error_and_diagnostic_images_do_not_count(self):
        original = self.photo("r7_photo1.png", "red")
        self.photo("r7_photo2.png", "red")
        self.photo("r8_photo1.png", "green")
        self.photo("r7_maps_error_100.png", "blue")
        self.photo("r7_smarty_100.png", "orange")
        self.photo("r7_opencorp_100.png", "purple")
        missing = self.root / "r7_photo3.png"
        corrupt = self.root / "r7_photo4.png"
        corrupt.write_bytes(b"not an image")
        self.row["screenshots"].extend([original, str(missing), str(corrupt)])
        self.assertEqual(approval_photos(self.row), [original])

    def test_rejected_or_unbound_angles_do_not_satisfy_threshold(self):
        first, _ = self.matched_views()
        evidence = self.row["quality"]["verification"]
        evidence["street"]["detail"]["view_checks"][1]["number"] = "999"
        self.assertEqual(approval_photos(self.row), [first])
        evidence["listing_url"] = "https://example.org/8"
        self.assertEqual(approval_photos(self.row), [])

    def test_export_choices_do_not_override_verification_or_explicit_exclusion(self):
        first, second = self.matched_views()
        unverified = self.photo("r7_maps_review_34_-118_40_abc_100.png", "purple")
        quality = self.row["quality"]
        quality["street_export"] = {Path(first).name: False, Path(second).name: True,
                                    Path(unverified).name: True}
        self.assertEqual(approval_photos(self.row), [second])
        detail = quality["verification"]["street"]["detail"]
        for conflict in ({"visible_number": "999"}, {"listing_use": "non_office"}):
            with self.subTest(conflict=conflict), patch.dict(detail, conflict):
                before = deepcopy(self.row)
                self.assertEqual(approval_photos(self.row), [])
                self.assertEqual(self.row, before)
                historical = dict(self.row, conclusion="通过")
                self.assertEqual(excel_export.display_photos(historical), [second, unverified])
                self.assertEqual(excel_export.qualifying_photos(historical), [second, unverified])
