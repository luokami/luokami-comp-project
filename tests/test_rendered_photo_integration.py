"""Loaded-image captures are labelled, counted and deduplicated with originals."""
import io
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from PIL import Image, ImageDraw
from openpyxl import load_workbook

import tests
from server import config, excel_export, task_evidence
from server.photo_policy import approval_photos
from server.steps import listing_photo_capture, streetview as sv
from tests import test_listing_pipeline as fixtures


class RenderedPhotoIntegrationTests(unittest.TestCase):
    setUp = fixtures.ListingPipelineTests.setUp

    def images(self):
        paths = []
        config.SHOTS_DIR.mkdir(exist_ok=True)
        for n in range(3):
            image = Image.new("RGB", (640, 480), (35 + n * 65, 90, 150))
            ImageDraw.Draw(image).rectangle((20 + n * 80, 40, 200 + n * 80, 400), fill=(230, 90, 30))
            path = config.SHOTS_DIR / f"r7_photo_rendered{n}.png"
            image.save(path)
            paths.append(str(path))
        return paths

    def row(self, paths):
        return dict(id=7, address="1451 River Park Dr, Sacramento CA 95815", source="cbre",
                    listing_url="https://www.cbre.com/properties/details/US-SMPL-80951/river",
                    conclusion="通过", screenshots=paths, quality={})

    def test_three_rendered_images_count_and_are_visible_as_source_images(self):
        paths = self.images()
        row = self.row(paths)
        self.assertEqual(approval_photos(row), paths)
        self.assertEqual(task_evidence.record_view(row)["photos"], [str(Path(p).resolve()) for p in paths])
        Path(paths[2]).unlink()
        self.assertEqual(len(approval_photos(row)), 2)

    def test_failed_download_uses_capture_once_and_preserves_http_failure_counts(self):
        paths = self.images()
        page = Mock()
        page.context.request.get.return_value.status = 404
        capture = Mock(return_value=paths)
        events = []
        with patch.multiple(sv, new_page=lambda: page, safe_close=Mock(), stop_requested=lambda: False), \
                patch.object(listing_photo_capture, "capture_listing_photos", capture), \
                sv.request_log.context("offline", "cbre", 7, events.append):
            result = sv.download_photo_urls([f"https://cdn.example/{i}" for i in range(3)], "r7", referer=self.row([])["listing_url"])
        self.assertEqual(result, paths)
        capture.assert_called_once()
        self.assertEqual(page.context.request.get.call_count, 3)
        self.assertEqual(events[-1]["valid_count"], 3)
        self.assertEqual(events[-1]["request_count"], 3)
        self.assertEqual(sum(e.get("stage") == "photo_request" and e.get("error_kind") == "not_found404"
                             for e in events), 3)

    def test_native_and_rendered_same_pixels_do_not_count_twice(self):
        paths = self.images()
        copy = config.SHOTS_DIR / "r7_photo1.png"
        copy.write_bytes(Path(paths[0]).read_bytes())
        self.assertEqual(len(approval_photos(self.row([*paths, str(copy)]))), 3)

    def test_only_failed_assets_with_no_downloaded_variant_are_captured(self):
        page = Mock()
        paths = self.images()
        urls = ["https://cdn.example/a?w=1200", "https://cdn.example/a?w=600", "https://cdn.example/b"]
        page.context.request.get.side_effect = lambda url, **kw: SimpleNamespace(
            status=200 if url == urls[0] else 404, body=lambda: b"x" * 9000)
        listing = self.row([])["listing_url"]
        with patch.multiple(sv, new_page=lambda: page, safe_close=Mock(), stop_requested=lambda: False,
                            _save_photo=Mock(return_value=paths[0])), \
                patch.object(listing_photo_capture, "capture_listing_photos", return_value=paths[1:2]) as capture:
            for subset in (urls[:1], urls[:2]):
                self.assertEqual(sv.download_photo_urls(subset, "r7", listing), paths[:1])
            self.assertEqual(sv.download_photo_urls(urls, "r7", listing, allow_rendered=False), paths[:1])
            capture.assert_not_called()
            self.assertEqual(sv.download_photo_urls(urls, "r7", listing), paths[:2])
            capture.assert_called_once_with(listing, [urls[2]], "r7", limit=2, paced=True)

    def test_export_labels_the_image_capture(self):
        output = excel_export.export_records([self.row(self.images())], out_path=str(config.DATA_DIR / "captured.xlsx"),
                                             allow_backfill=False)
        book = load_workbook(output)
        self.addCleanup(book.close)
        labelled = [cell for row in book.active for cell in row if cell.value == "网页图片截图"]
        self.assertEqual(len(labelled), 3)
        self.assertTrue(all("非整页截图" in cell.comment.text for cell in labelled))

    def test_save_marks_rendered_origin_without_touching_global_hash_database(self):
        buffer = io.BytesIO()
        image = Image.new("RGB", (640, 480), "navy")
        ImageDraw.Draw(image).rectangle((40, 40, 400, 400), fill="white")
        image.save(buffer, format="PNG")
        config.SHOTS_DIR.mkdir(exist_ok=True)
        with patch.object(sv, "_is_shared_photo", return_value=False):
            path = sv._save_photo(buffer.getvalue(), "r7", 0, rendered=True)
        self.assertIn("_photo_rendered", Path(path).name)

    def test_blank_or_transparent_capture_is_rejected_before_shared_hash(self):
        with patch.object(sv, "_is_shared_photo") as shared:
            for color in ("navy", "white", "black", (40, 90, 0, 0)):
                buffer = io.BytesIO()
                Image.new("RGBA", (640, 480), color).save(buffer, format="PNG")
                self.assertIsNone(sv._save_photo(buffer.getvalue(), "r7", 0, rendered=True))
            shared.assert_not_called()


if __name__ == "__main__":
    unittest.main()
