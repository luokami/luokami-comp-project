import tempfile
import unittest
from unittest.mock import Mock, patch
from server.steps import streetview
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageOps

from server.photo_quality import dedupe_photos


class PhotoQualityTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.im = Image.new("RGB", (900, 600), "#95caec")
        draw = ImageDraw.Draw(self.im)
        draw.rectangle((30, 150, 740, 541), fill="#a76851")
        draw.rectangle((100, 320, 180, 541), fill="#fafafa")
        for x in range(230, 695, 80):
            for y in range(210, 477, 90):
                draw.rectangle((x, y, x + 45, y + 40), fill="#112742")
        draw.rectangle((0, 542, 900, 600), fill="#727473")

    def save(self, name, image):
        p = self.folder / name
        image.save(p)
        return str(p)

    def test_order_and_cropped_thumbnails(self):
        thumbnail = self.save("r1_photo0.jpg", ImageOps.fit(self.im, (230, 150)))
        other = self.save("r1_photo1.jpg", ImageOps.mirror(self.im))
        best = self.save("r1_photo2.png", self.im)
        self.assertEqual(dedupe_photos([thumbnail, other, best]), [best, other])
        self.assertEqual(dedupe_photos([other, best, thumbnail, best]), [other, best])
        self.assertTrue(Path(thumbnail).is_file())

    def test_blurred_upscale_loses_to_sharp_source(self):
        source = self.save("sharp.png", self.im)
        blurry = self.save("large.png", self.im.resize((1800, 1200)).filter(ImageFilter.GaussianBlur(5)))
        self.assertEqual(dedupe_photos([blurry, source]), [source])

    def test_unreadable_files_and_unrelated_blank_views(self):
        broken = self.folder / "bad.jpg"
        broken.write_bytes(b"invalid image")
        paths = [str(broken), str(self.folder / "missing.png")]
        for n in (10, 11):
            paths.append(self.save(f"{n}.png", Image.new("RGB", (30, 20), (n, 45, 38))))
        self.assertEqual(dedupe_photos(paths), paths)
        self.assertEqual(dedupe_photos([]), [])

    def test_higher_resolution_after_three_distinct_photos(self):
        candidates = [self.save("small.jpg", ImageOps.fit(self.im, (230, 150))),
                      self.save("other.png", ImageOps.mirror(self.im)),
                      self.save("third.png", ImageOps.flip(self.im)),
                      self.save("best.png", self.im)]
        page = Mock()
        response = page.context.request.get.return_value
        response.status = 200
        response.body.return_value = b"x" * 9000
        with patch.multiple(streetview, new_page=lambda: page, safe_close=Mock(),
                            stop_requested=lambda: False, _save_photo=Mock(side_effect=candidates)):
            result = streetview.download_photo_urls(["a", "b", "c", "d"], "r2")
        self.assertEqual(result, [candidates[3], *candidates[1:3]])

    def test_exact_copy_and_separate_records(self):
        first = self.save("r20_photo0.png", self.im)
        copy = self.save("r20_photo1.png", self.im)
        other = self.save("r21_photo0.png", self.im)
        self.assertEqual(dedupe_photos([first, copy]), [first])
        self.assertEqual(dedupe_photos([other]), [other])
