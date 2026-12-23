"""本地来源图只用临时数据库、临时照片和合成响应验证。"""
from io import BytesIO
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

import tests
from server import config, feed_sites, loaded_photos, local_gallery, request_log
from server import excel_export as excel
from server.source_sync import SourceSync
from server.steps import streetview


class LocalGalleryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=self.root, DB_PATH=self.root/"app.db",
                                         SHOTS_DIR=self.root))
        self.enterContext(patch.object(streetview, "_HASH_DB", self.root/"hashes.json"))
        self.enterContext(patch.object(streetview, "stop_requested", return_value=False))
        self.enterContext(patch.object(excel, "_cancelled", return_value=False))
        self.event = self.enterContext(patch.object(request_log, "record_event"))
        self.grab = self.enterContext(patch.object(streetview, "grab_listing_photos", return_value=[]))
        self.check = self.enterContext(patch.object(streetview, "check_street_view", return_value={}))
        self.db = SourceSync(self.root/"source_sync.sqlite3")
        self.assets = [f"https://cdn.example.com/{i}.jpg" for i in range(3)]
        self.row = dict(id=1, source="cbre", listing_url="https://www.cbre.com/example",
                        address="123 Main St Ste 4, Austin, TX 78701", conclusion="通过", screenshots=[])
        self.info = dict(address=self.row["address"], price="$1000", photo_urls=self.assets)

    def seed(self, row=None, info=None, count=1, rendered=False):
        r = row or self.row
        self.db.save(r["source"], r["listing_url"], info or self.info)
        for i, asset in enumerate(self.assets[:count]):
            image = Image.frombytes("RGB", (350, 200), random.Random(i).randbytes(350*200*3))
            image.paste((20, 65, 60), (i * 100, 5, i * 100 + 80, 170))
            buf = BytesIO()
            image.save(buf, format="JPEG")
            loaded_photos.put(r["listing_url"], asset, buf.getvalue(), {}, rendered=rendered)

    def test_every_feed_prefers_local_without_web(self):
        for source, domain in feed_sites.DOMAINS.items():
            with self.subTest(source=source):
                row = dict(self.row, source=source, listing_url=f"https://www.{domain}/example")
                self.seed(row)
                photos = excel._backfill_one(row, "streetview", allow_streetview=False)
                self.assertEqual(len(photos), 1)
                self.assertEqual(excel.qualifying_photos(dict(row, screenshots=photos)), photos)
        self.grab.assert_not_called()
        self.check.assert_not_called()

    def test_cbre_with_existing_street_restores_original_and_rendered_only_once(self):
        self.row["quality"] = dict(street_export={"r1_maps_review_1_2_3_pano_4.png":False})
        self.seed(count=2)
        self.seed(count=1, rendered=True)
        self.assertTrue(excel._needs_photo(self.row))
        photos = excel._backfill_one(self.row, "streetview")
        self.assertEqual(len(photos), 2)
        self.assertNotIn("_rendered", photos[0])
        self.assertIn("_rendered", photos[1])
        self.row["screenshots"] = photos
        self.assertEqual(excel._backfill_one(self.row, "streetview"), [])
        self.assertEqual(len(list(self.root.glob("r1_photo*"))), 2)
        self.grab.assert_not_called()
        self.check.assert_not_called()

    def test_cache_never_crosses_unit_address_shared_gallery_or_listing(self):
        self.seed()
        for change in (dict(listing_url="https://www.cbre.com/other"), dict(source="crexi"),
                       dict(address="123 Main St Ste 5, Austin, TX 78701"),
                       dict(address="999 Main St Ste 4, Austin, TX 78701"),
                       dict(quality={"is_campus":True}), dict(quality={"building_source":"campus"}),
                       dict(quality={"shared_gallery":True})):
            self.assertEqual(local_gallery.cached_photos(dict(self.row,**change)), [])
        self.seed(info=dict(self.info, shared_gallery=True))
        self.assertEqual(local_gallery.cached_photos(self.row), [])
        self.assertFalse(list(self.root.glob("r1_photo*")))

    def test_expired_detail_or_complete_record_does_not_fetch_cbre(self):
        self.seed(count=3)
        self.db.ttl = 0
        with patch.object(local_gallery, "SourceSync", return_value=self.db):
            self.assertEqual(excel._backfill_one(self.row, "source"), [])
        self.row["screenshots"] = local_gallery.cached_photos(self.row)
        self.assertEqual(len(self.row["screenshots"]), 3)
        self.assertFalse(excel._needs_photo(self.row))
        self.assertEqual(excel._backfill_one(self.row, "source"), [])
        self.grab.assert_not_called()

    def test_conflict_callback_can_veto_before_saving(self):
        self.seed()
        seen = []
        result = local_gallery.cached_photos(self.row, check_info=lambda info: seen.append(info) or False)
        self.assertEqual(seen, [self.info])
        self.assertEqual(result, [])
        self.assertFalse(list(self.root.glob("r1_photo*")))

    def test_background_cache_does_not_require_network_even_after_proxy_error(self):
        self.seed()
        rows = {1:self.row, 2:dict(self.row, id=2, source="crexi", listing_url="https://www.crexi.com/test")}
        self.enterContext(patch.object(excel.store, "get_record", side_effect=rows.get))
        self.enterContext(patch.object(excel.store, "save_photo_backfill",
                                       side_effect=lambda r, p: r.update(screenshots=p) or True))
        self.enterContext(patch.multiple(excel.browser, reset_stop=lambda:None, set_worker_ns=lambda _:None,
                                         close_current=lambda:None))
        self.enterContext(patch.object(excel, "_bprint"))
        self.enterContext(patch.dict(excel._BACKFILL_STATE, running=True))
        probe = self.enterContext(patch.object(excel.proxy_runtime, "check_once", side_effect=OSError()))
        excel._backfill_worker([rows[1]])
        probe.assert_not_called()
        self.assertEqual(len(self.row["screenshots"]), 1)
        self.row["screenshots"] = []
        excel._backfill_worker([rows[2], rows[1]], allow_streetview=True)
        probe.assert_called_once()
        self.assertEqual(len(self.row["screenshots"]), 1)
        self.grab.assert_not_called()
        self.check.assert_not_called()
