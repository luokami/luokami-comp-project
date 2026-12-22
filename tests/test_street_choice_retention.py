import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import config, store


class StreetChoiceRetentionTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=root, DB_PATH=root / "test.db", SHOTS_DIR=root))
        store.init_db()
        self.root = root

    def record(self, number=123):
        rid = store.insert_record(dict(source="crexi", address=f"{number} Main St, Mesa, AZ 85201",
                                       listing_url=f"https://www.crexi.com/{number}"))
        self.shots = [self.root / f"r{rid}_maps_review_{n}.png" for n in (1, 2)]
        for shot in self.shots:
            shot.touch()
        self.choices = {self.shots[0].name: False, self.shots[1].name: True}
        store.update_record(rid, screenshots=list(map(str, self.shots)),
                            quality={"street_export": self.choices, "terms": {"area_sf": 350}})
        return rid

    def test_retry_retains_only_remaining_choices_and_reset_clears_evidence(self):
        rid = self.record()
        store.update_record(rid, quality={"verification": {"ok": True}})
        self.assertEqual(store.get_record(rid)["quality"],
                         {"verification": {"ok": True}, "street_export": self.choices})
        store.update_record(rid, quality={"photo_incomplete": True}, screenshots=[str(self.shots[0])])
        remaining = {self.shots[0].name: False}
        self.assertEqual(store.get_record(rid)["quality"]["street_export"], remaining)
        store.update_record(rid, quality={})
        self.assertEqual(store.get_record(rid)["quality"], {"street_export": remaining})

    def test_new_identity_does_not_inherit_choices(self):
        edits = (("source", "cbre"), ("address", "789 Oak St"), ("listing_url", "https://example.org"))
        for number, (key, value) in enumerate(edits, start=123):
            with self.subTest(key=key):
                rid = self.record(number)
                store.update_record(rid, quality={"photo_incomplete": True}, **{key: value})
                self.assertNotIn("street_export", store.get_record(rid)["quality"])

    def test_invalid_quality_and_explicit_override(self):
        rid = self.record()
        with self.assertRaises(TypeError):
            store.update_record(rid, quality=[])
        store.update_record(rid, quality={"street_export": {}})
        self.assertEqual(store.get_record(rid)["quality"]["street_export"], {})
