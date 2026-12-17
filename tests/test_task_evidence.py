"""六工人图片依据与进程隔离。只在临时目录运行。"""
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tests
from server import browser, config, store, task_evidence
from tests import test_listing_pipeline as fixtures
from server import pipeline


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=self.root, SHOTS_DIR=self.root / "shots",
                                         DB_PATH=self.root / "test.db"))
        store.init_db()
        config.SHOTS_DIR.mkdir()

    def shot(self, name):
        file = config.SHOTS_DIR / name
        file.write_bytes(b"test")
        return str(file.resolve())

    def test_only_same_record_listing_photos_and_separate_diagnostics(self):
        rid = store.insert_record(dict(address="123 Main St", source="crexi", listing_url="https://example.org/1"))
        photo = self.shot(f"r{rid}_photo1.jpg")
        page = self.shot("task9_cbre_123.png")
        store.update_record(rid, screenshots=[page, photo, photo, self.shot(f"r{rid}_photo_sv1.jpg"),
                                             self.shot(f"r{rid+1}_photo0.jpg"), self.shot(f"r{rid}_smarty.png")])
        row = store.get_record(rid)
        self.assertEqual(task_evidence.record_view(row)["photos"], [photo])
        task_evidence.save("9", [row, row], [{"step": "step1", "path": page}])
        snap = task_evidence.last_task()
        self.assertEqual(len(snap["records"]), 1)
        self.assertEqual(len(snap["screenshots"]), 1)
        self.assertEqual(snap["records"][0]["photos"], [photo])
        Path(photo).unlink()
        self.assertIn("缺失", task_evidence.last_task()["records"][0]["reason"])
        store.delete_record(rid)
        self.assertFalse(task_evidence.last_task()["records"])

    def test_element_screenshot_is_not_an_original_photo(self):
        row = dict(id=9, screenshots=[self.shot("r9_photo_capture1.png")], conclusion="通过")
        self.assertEqual(task_evidence.record_view(row)["photos"], [])
        self.assertIn("网页元素截图", task_evidence.record_view(row)["reason"])

    def test_no_picture_reason(self):
        row = dict(id=9, screenshots=[], conclusion="不通过", notes="价格超区间")
        self.assertIn("价格超区间", task_evidence.record_view(row)["reason"])

    def test_profile_regex_does_not_claim_a_parallel_browser(self):
        path = str(self.root / "project test" / "chrome_profile")
        match = re.compile(browser._profile_pattern(path), re.I).search
        for fmt in ('"--user-data-dir={}"', '--user-data-dir="{}"', '--user-data-dir={}'):
            self.assertTrue(match("chrome.exe " + fmt.format(path) + " --remote-debugging-pipe"))
            for suffix in ("_p_cityfeet", "_w2", "_aux"):
                self.assertFalse(match("chrome.exe " + fmt.format(path + suffix)))

    def test_original_photo_saved_even_if_next_step_fails(self):
        fixtures.ListingPipelineTests.setUp(self)
        def photo(urls, tag, referer):
            config.SHOTS_DIR.mkdir(exist_ok=True)
            return [self.shot(tag + "_photo0.jpg")]
        pipeline.streetview.download_photo_urls.side_effect = photo
        pipeline.deepseek_client.check_office_photos.return_value = {"conclusion": "not_office"}
        row = fixtures.ListingPipelineTests.run_listing(self, "crexi", dict(
            spaces=[fixtures.suite(100, 800, 1250)], photo_urls=["https://example.org/a.jpg"]))
        self.assertEqual(row["conclusion"], "不通过")
        self.assertEqual(len(task_evidence.record_view(row)["photos"]), 1)
