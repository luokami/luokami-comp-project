"""已认可街景保留不同方向，精确副本去重，编号映射可追溯。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tests
from PIL import Image, ImageChops
from server import photo_quality
from server.steps import streetview as sv


class StreetSelectionRetentionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def shots(self):
        original = Image.effect_noise((300, 180), 60).convert("RGB")
        images = [original, ImageChops.offset(original, 35, 0), original]
        paths = []
        for i, image in enumerate(images):
            path = self.root / f"r3_maps_review_35_-118_{100+i*18}_{'a'*22}_{1000000000000+i}.png"
            image.save(path)
            paths.append(str(path))
        return paths

    def test_different_approved_angles_are_kept_and_only_exact_pixel_copies_removed(self):
        paths = self.shots()
        self.assertEqual(photo_quality.dedupe_photos(paths, exact_only=True), paths[:2])
        selected, review = sv._select_views(paths, [1, 2, 3])
        self.assertEqual(selected, [path.replace("_maps_review_", "_photo_sv_ok_") for path in paths[:2]])
        self.assertEqual(review, paths[2:])
        self.assertTrue(all(Path(path).is_file() for path in selected + review))

    def test_original_ai_indices_and_file_mapping_are_preserved(self):
        paths = self.shots()[:2]
        response = {"conclusion": "pass", "best_view": 2, "valid_views": [2, 1]}
        with patch.object(sv, "read_with_recovery", return_value=paths), \
                patch.object(sv.deepseek_client, "compare_images", return_value=response):
            result = sv.check_street_view("3 Main St", photos=["listing.jpg"])
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["detail"]["matched_views"], [2, 1])
        mapping = result["detail"]["view_files"]
        self.assertEqual(mapping, {str(i+1): path.replace("_maps_review_", "_photo_sv_ok_")
                                   for i, path in enumerate(paths)})
        self.assertEqual(result["screenshot"], mapping["2"])

    def test_exact_only_keeps_unreadable_paths_for_callers_to_report(self):
        missing = str(self.root / "missing.png")
        bad = self.root / "bad.jpg"
        bad.write_text("invalid image")
        self.assertEqual(photo_quality.dedupe_photos([missing, str(bad)], exact_only=True), [missing, str(bad)])
