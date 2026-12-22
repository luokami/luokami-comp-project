"""本地截图复用回归。所有核查服务均禁用，数据和图片位于临时目录。"""
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import tests
import run
from server import address_evidence as evidence, address_evidence_cache as cache, config


class EvidenceReuseTests(unittest.TestCase):
    address = "2320 S Robertson Blvd Ste 103, Los Angeles CA 90034-2053"

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        shots = root / "screenshots"
        shots.mkdir()
        self.enterContext(patch.multiple(config, DATA_DIR=root, DB_PATH=root / "app.db", SHOTS_DIR=shots))
        self.enterContext(patch.object(evidence, "_job", evidence._new_job()))
        self.enterContext(patch.object(evidence.opencorporates, "_junk_mem", set()))
        self.db = sqlite3.connect(config.DB_PATH)
        self.addCleanup(self.db.close)
        self.db.execute("""CREATE TABLE records(id, created_at, address, step2, step3, step4,
                         screenshots, quality, notes, conclusion, seq_pass)""")
        self.files = [shots / name for name in ("r353_smarty_1.png", "r353_photo1.webp",
                      "r353_maps_review_34_-118_162_test_2.png", "r353_opencorp_3.png")]
        for p in self.files:
            p.write_bytes(b"local")
        self.db.execute("""INSERT INTO records VALUES(353,'2026-12-19T17:31:29',?,
            'pass：Suite 级地址双绿通过','suspect：门牌 2312 与目标 2320 不一致',
            'fail：Found 6 companies > 5',?,'{"unit":"103"}','','通过',3)""",
                        (self.address, json.dumps(list(map(str, self.files)))))
        self.db.commit()
        self.mocks = {}
        for obj, key in ((evidence.browser, "reset_stop"), (evidence.browser, "set_worker_ns"),
                         (evidence.browser, "close_current"), (evidence.proxy_runtime, "check_once"),
                         (evidence.smarty_retry, "verify_address"), (evidence.streetview, "capture_address_main"),
                         (evidence.opencorporates, "check_duplicates")):
            self.mocks[key] = self.enterContext(patch.object(obj, key))
        self.mocks["check_once"].return_value = True

    def query(self, address=None, **kwargs):
        run.api_address_evidence_start(dict(address=address or self.address, **kwargs))
        deadline = time.monotonic() + 3
        while evidence.running() and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertFalse(evidence.running())
        return evidence.status()

    def test_complete_uses_no_network_browser_or_provider(self):
        job = self.query("2320 South Robertson Boulevard Suite 103, Los Angeles, CA 90034")
        self.assertTrue(job["local_first"])
        self.assertEqual((job["stage"], job["standard_address"]), ("done", self.address))
        steps = job["steps"]
        self.assertEqual([s["status"] for s in steps.values()], ["pass", "suspect", "fail"])
        self.assertIn("2312", steps["streetview"]["message"])
        self.assertEqual(steps["streetview"]["screenshot"], str(self.files[2]))
        for step in steps.values():
            self.assertEqual((step["cached"], step["source"], step["record_id"], step["record_seq"]),
                             (True, "record", 353, 3))
        for mock in self.mocks.values():
            mock.assert_not_called()

    def test_different_suite_only_fetches_smarty(self):
        other = self.address.replace("103", "104")
        self.mocks["verify_address"].return_value = dict(status="pass", standard_address=other)
        job = self.query(other)
        self.assertEqual(job["standard_address"], other)
        self.assertEqual(self.mocks["verify_address"].call_args.args, (other,))
        self.mocks["verify_address"].assert_called_once()
        self.mocks["capture_address_main"].assert_not_called()
        self.mocks["check_duplicates"].assert_not_called()

    def test_missing_street_image_never_substitutes_listing_photo_and_caches_new_capture(self):
        self.files[2].unlink()

        def capture(address, tag):
            path = config.SHOTS_DIR / f"{tag}_maps_review_34_-118_162_test_4.png"
            path.write_bytes(b"new")
            return dict(status="pass", message="取得室外街景", screenshot=str(path))

        self.mocks["capture_address_main"].side_effect = capture
        self.assertEqual(self.query()["stage"], "done")
        self.assertEqual(self.query()["steps"]["streetview"]["source"], "evidence_cache")
        self.mocks["capture_address_main"].assert_called_once()
        self.mocks["check_once"].assert_called_once()
        self.mocks["verify_address"].assert_not_called()
        self.mocks["check_duplicates"].assert_not_called()

    def test_challenge_page_and_unverified_suite_skipped_on_offline_job(self):
        self.db.execute("UPDATE records SET step4='suspect：人机校验',notes='无法验证挂牌套间'")
        self.db.commit()
        self.mocks["check_once"].return_value = False
        job = self.query()
        self.assertEqual(job["stage"], "error")
        self.assertEqual([s["status"] for s in job["steps"].values()], ["skipped", "suspect", "skipped"])
        self.assertTrue(job["steps"]["streetview"]["cached"])

    def test_wrong_location_or_ambiguous_unit_is_not_a_match(self):
        for old, new in (("90034", "90035"), ("2320", "2312"), (" S ", " N "), (" CA ", " WI ")):
            self.assertEqual(cache.lookup(self.address.replace(old, new)), ("", {}))
        for unit in ("", " Ste 103 & 104"):
            self.assertNotIn("smarty", cache.lookup(self.address.replace(" Ste 103", unit))[1])

    def test_force_requires_boolean_and_bypasses_picture_cache(self):
        for value in ("false", 1, None):
            with self.assertRaises(run.HTTPException) as exc:
                self.query(force_refresh=value)
            self.assertEqual(exc.exception.status_code, 400)
        self.mocks["check_once"].assert_not_called()
        self.mocks["check_once"].return_value = False
        self.assertTrue(all(s["status"] == "skipped" for s in self.query(force_refresh=True)["steps"].values()))
        self.mocks["check_once"].assert_called_once()

    def test_unverified_input_still_preserves_valid_company_image(self):
        self.db.execute("UPDATE records SET step4='', step2=''")
        self.db.commit()
        self.mocks["verify_address"].return_value = dict(status="quota", message="额度不足")

        def company(address, tag):
            path = config.SHOTS_DIR / f"{tag}_opencorp_42.png"
            path.write_bytes(b"company")
            return dict(status="pass", message="Found 0 companies ≤ 5", screenshot=str(path))

        self.mocks["check_duplicates"].side_effect = company
        self.assertIn("尚未通过验证", self.query()["steps"]["opencorporates"]["message"])
        self.assertTrue(self.query()["steps"]["opencorporates"]["cached"])
        self.mocks["check_duplicates"].assert_called_once()
        self.assertFalse(cache._valid_result("opencorporates", "pass", "扫描异常。Found 0 companies"))

    def test_provider_cache_belongs_to_current_request_even_with_older_file_prefix(self):
        self.db.execute("UPDATE records SET step4=''")
        self.db.commit()
        for prefix in ("r900", "address_" + "f" * 32):
            with self.subTest(prefix=prefix):
                path = config.SHOTS_DIR / f"{prefix}b_opencorp_12.png"
                path.write_bytes(b"cache")
                self.mocks["check_duplicates"].return_value = dict(
                    status="pass", message="Found 0 companies ≤ 5，查重通过（同址缓存）", screenshot=str(path))
                first = self.query()["steps"]["opencorporates"]
                self.assertEqual(first["source"], "opencorporates_cache")
                second = self.query()["steps"]["opencorporates"]
                self.assertEqual(second["screenshot"], str(path))
                self.assertEqual(first["record_time"], second["record_time"])
                self.mocks["check_duplicates"].assert_called_once()
                self.mocks["check_duplicates"].reset_mock()
                path.unlink()

    def test_reordered_record_requires_exact_archived_filename(self):
        self.db.execute("UPDATE records SET id=20,quality=?",
                        (json.dumps({"archived_shots": [p.name for p in self.files[:3]]}),))
        self.db.commit()
        _, steps = cache.lookup(self.address)
        self.assertEqual(set(steps), {"smarty", "streetview"})
        self.assertEqual(steps["smarty"]["record_id"], 20)

    def test_manual_address_edits_preserve_original_picture_identity(self):
        old = dict(address=self.address, quality={"unit": "103"}, conclusion="通过")
        with patch.object(run.store, "get_record", return_value=old), \
                patch.object(run.store, "has_record_for_address", return_value=False), \
                patch.object(run.store, "update_record") as update:
            for change in (dict(address=self.address.replace("103", "104")), dict(phone="123"),
                           dict(address=self.address.replace("103", "105"))):
                run.api_record_update(353, change)
                old.update(update.call_args.kwargs)
                self.assertEqual(old["quality"]["evidence_address"], self.address)
        self.db.execute("UPDATE records SET address=?,quality=?", (old["address"], json.dumps(old["quality"])))
        self.db.commit()
        self.assertEqual(set(cache.lookup(old["address"])[1]), {"streetview", "opencorporates"})
        self.assertEqual(cache.lookup(self.address)[0], self.address)
        self.db.execute("UPDATE records SET quality='{}'")
        self.db.commit()
        self.assertEqual(cache.lookup(old["address"]), ("", {}))
