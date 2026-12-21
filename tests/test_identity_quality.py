"""All SQLite files in this suite are disposable, including the legacy schema."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tests
from server import addrutil, config, store


BASE = "123 Main St, Birmingham, AL 35203"
A = "123 Main St Ste 102A, Birmingham, AL 35203"
B = "123 Main St Suite 103, Birmingham, AL 35203"
ALT = "123 Main Street, #102a, Birmingham, AL 35203-1234"
URL = "https://example.org/123"


class IdentityTests(unittest.TestCase):
    def test_direction_position_and_value_preserved(self):
        north = A.replace("Main St", "North Main Street")
        self.assertTrue(addrutil.same_listing(north, A.replace("Main St", "N. MAIN ST")))
        self.assertTrue(addrutil.same_listing(A.replace("Main St", "Main Street Southwest"),
                                              A.replace("Main St", "Main St SW")))
        for street in ("S Main St", "Main St N", "Main St", "Northeast Main Street"):
            self.assertFalse(addrutil.same_listing(north, A.replace("Main St", street)))

    def test_smarty_city_before_state_without_comma(self):
        standard = "123 Main St Ste 102A, Birmingham AL 35203"
        self.assertTrue(addrutil.same_listing(A, standard))
        self.assertTrue(addrutil.matches_location(standard, "Birmingham", "AL"))
        self.assertFalse(addrutil.same_listing(A, standard.replace("AL", "TN")))
        self.assertFalse(addrutil.same_listing(A, standard.replace("35203", "35205")))
        self.assertTrue(addrutil.matches_location("14 State St, New York NY 10001-1234", "New York", "NY"))

    def test_strict_unit(self):
        for name in ("Ste. #102a", "Suite102A", "Unit 102A", "# 102A"):
            self.assertEqual("102a", addrutil.unit_key(name))
        for name in ("Stevenson St", "102 Main St", "Suite 102 & 103", "Suite 2, Unit 3",
                     "Unit 102/103", "3rd Floor", "Suite 102, 103", "Suite 102-105",
                     "Suite 102 – 105", "Unit TBD", "Suite Available"):
            self.assertEqual("", addrutil.unit_key(name))

    def test_full_location_and_unit_required(self):
        self.assertTrue(addrutil.same_listing(A, ALT))
        self.assertTrue(addrutil.same_listing(A, BASE + ", Suite 102a"))
        for address in (B, BASE, "123 Main St Suite 102A", A.replace("123", "124"),
                        A.replace("35203", "35204"), A.replace("Birmingham", "Leeds"),
                        A.replace("AL", "AZ"), A.replace("Main St", "Main St Bldg B")):
            self.assertFalse(addrutil.same_listing(A, address))
        self.assertFalse(addrutil.same_listing(BASE, BASE))
        self.assertFalse(addrutil.same_listing(A.replace("Main St", "Highway 21"),
                                               A.replace("Main St", "Highway 22")))

    def test_unit_keys_do_not_collide(self):
        self.assertEqual(store.listing_key(A), store.listing_key(ALT))
        self.assertEqual(3, len({store.listing_key(x) for x in (A, B, BASE)}))
        self.assertNotEqual(store.listing_key(A.replace("Main St", "Highway 21")),
                            store.listing_key(A.replace("Main St", "Highway 22")))


class StorageTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(config, "DB_PATH", root / "test.db"))
        store.init_db()

    def add(self, address, **overrides):
        row = dict(address=address, source="crexi", listing_url=URL, conclusion="待人工")
        row.update(overrides)
        return store.insert_record(row)

    def test_distinct_suites_can_share_url(self):
        self.assertTrue(self.add(A))
        self.assertTrue(self.add(B, listing_url=URL + "?utm=xyz"))
        self.assertFalse(self.add(ALT, listing_url=URL + "/other"))
        self.assertTrue(store.has_record_for_address(ALT))
        self.assertEqual(2, len(store.list_records()))

    def test_quality_only_unit_and_explicit_unit_share_url(self):
        rid = self.add(BASE, quality={"unit": "102a"}, conclusion="待重试")
        self.assertTrue(store.has_record_for_address(A))
        self.assertFalse(store.has_record_for_address(B, URL))
        self.assertTrue(self.add(B))
        self.assertEqual(rid, store.insert_record(dict(address=A, source="crexi", listing_url=URL),
                                                  budget=(0, 5000)))
        self.assertEqual(2, len(store.list_records()))

    def test_quality_only_units_do_not_collide_or_disable_generic_card_retry(self):
        rid = self.add(BASE, quality={"unit": "102a"}, conclusion="待重试")
        self.assertFalse(store.has_record_for_address(BASE, URL, budget=(0, 5000)))
        self.assertEqual(rid, store.insert_record(dict(address=BASE, source="crexi", listing_url=URL),
                                                  budget=(0, 5000)))
        store.update_record(rid, quality={"unit": "102a"})
        self.assertTrue(self.add(BASE, quality={"unit": "103"}))
        self.assertFalse(self.add(BASE, quality={"unit": "102A"}))

    def test_legacy_record_without_unit_is_not_reassigned_by_url(self):
        rid = self.add(BASE, conclusion="待重试")
        self.assertFalse(store.insert_record(dict(address=B, source="crexi", listing_url=URL),
                                             budget=(0, 5000)))
        self.assertEqual(rid, store.insert_record(dict(address=BASE, source="crexi", listing_url=URL),
                                                  budget=(0, 5000)))

    def test_hash_suite_and_suffix_after_zip_have_same_identity(self):
        self.assertTrue(self.add("123 Main St #A, Birmingham, AL 35203"))
        self.assertTrue(store.has_record_for_address(BASE + ", Suite A"))
        self.assertFalse(store.has_record_for_address(BASE + ", Suite B"))

    def test_direction_word_and_abbreviation_share_one_record(self):
        first = self.add("250 North Temple St, Salt Lake City, UT 84101",
                         listing_url="https://www.cbre.com/a")
        self.assertTrue(first)
        self.assertTrue(store.has_record_for_address("250 N Temple Street, Salt Lake City, UT 84101"))
        self.assertFalse(store.insert_record(dict(
            address="250 N Temple Street, Salt Lake City, UT 84101", source="crexi",
            listing_url="https://www.crexi.com/b")))
        second = self.add("800 N King St, Wilmington, DE 19801",
                          listing_url="https://www.crexi.com/c")
        self.assertTrue(second)
        self.assertFalse(store.insert_record(dict(
            address="800 North King Street, Wilmington, DE 19801", source="cbre",
            listing_url="https://www.cbre.com/d")))
        self.assertTrue(self.add("250 North Temple St Suite 5, Salt Lake City, UT 84101",
                                 listing_url="https://www.crexi.com/e"))
        store.import_known_addresses(["1551 North Tustin Avenue, Santa Ana, CA 92705"])
        self.assertTrue(store.is_known_address("1551 N Tustin Ave, Santa Ana, CA 92705"))
        self.assertFalse(store.is_known_address("1553 N Tustin Ave, Santa Ana, CA 92705"))

    def test_retry_claim_never_transfers_a_different_suite(self):
        rid = self.add(A, conclusion="待重试", quality={"unit": "102a"})
        self.assertFalse(store.insert_record(dict(address=B, listing_url=URL), budget=(0, 5000),
                                             previous_address=A))
        self.assertEqual(rid, store.insert_record(dict(address=ALT, listing_url=URL, source="crexi"),
                                                  budget=(0, 5000)))
        row = store.get_record(rid)
        self.assertEqual({}, row["quality"])
        self.assertEqual({"unit": "102a"}, row["price_history"][0]["quality"])

    def test_cross_source_read_is_strict_and_non_mutating(self):
        rid = self.add(BASE, quality={"unit": "102a", "missing": ["电话"]})
        snapshot = store.get_record(rid)
        for address, source in [(BASE, "cbre"), (B, "cbre"), (A, "crexi"),
                                (A.replace("AL", "AZ"), "cbre")]:
            self.assertEqual([], store.matching_listing_records(address, source))
        self.assertEqual([], store.matching_listing_records(A, "cbre", exclude_id=rid))
        self.assertEqual([snapshot], store.matching_listing_records(ALT, "cbre"))
        self.assertEqual(snapshot, store.get_record(rid))
        store.update_record(rid, quality={"unit": "103"})
        self.assertEqual([], store.matching_listing_records(A, "cbre"))

    def test_conflicting_quality_and_address_never_supply_evidence(self):
        self.add(A, quality={"unit": "103"})
        for address in (A, B):
            self.assertEqual([], store.matching_listing_records(address, "loopnet"))

    def test_quality_migration_and_roundtrip(self):
        rid = self.add(BASE)
        with sqlite3.connect(config.DB_PATH) as con:
            con.execute("ALTER TABLE records DROP COLUMN quality")
        con.close()
        store.init_db()
        self.assertEqual({}, store.get_record(rid)["quality"])
        data = {"unit": "305", "fields": {"address": "原始挂牌"}}
        store.update_record(rid, quality=data)
        store.init_db()
        self.assertEqual(data, store.list_records()[0]["quality"])
        with self.assertRaises(TypeError):
            store.update_record(rid, quality="[]")
        with sqlite3.connect(config.DB_PATH) as con:
            con.execute("UPDATE records SET quality='broken'")
        con.close()
        self.assertEqual({}, store.get_record(rid)["quality"])

    def test_failed_known_addresses_leave_pass_table(self):
        tech = "456 Main St, Birmingham, AL 35203"
        business = "789 Main St, Birmingham, AL 35203"
        tech_id = store.insert_record(dict(address=tech, source="crexi", conclusion="不通过",
                                           listing_url=""))
        store.update_record(tech_id, notes="步骤3技术问题：DeepSeek 对比调用失败: 504 Gateway Time-out")
        business_id = store.insert_record(dict(address=business, source="crexi", conclusion="不通过",
                                               listing_url=""))
        store.update_record(business_id, notes="所有套间均超预算")
        store.import_known_addresses([tech, business, BASE])
        self.assertTrue(store.is_known_address(tech))
        store.init_db()
        self.assertFalse(store.is_known_address(tech))
        self.assertFalse(store.is_known_address(business))
        self.assertTrue(store.is_known_address(BASE))
        excluded = {row["raw"]: row for row in store.list_known_excluded()}
        self.assertEqual(excluded[tech]["kind"], "error")
        self.assertEqual(excluded[business]["kind"], "failed")
        self.assertIn("504", excluded[tech]["reason"])

    def test_standard_addresses_do_not_leak_across_suites(self):
        rid = self.add(A, conclusion="通过")
        store.smarty_cache_put(store.normalize(A), "pass", B)
        store.smarty_cache_put(store.listing_key(A), "pass", B)
        self.assertIsNone(store.smarty_cache_get(store.listing_key(BASE)))
        self.assertIsNone(store.smarty_cache_get(store.listing_key(A)))
        self.assertEqual(0, store.backfill_standard_addresses()["updated"])
        store.smarty_cache_put(store.listing_key(A), "pass", ALT)
        self.assertEqual(ALT, store.smarty_cache_get(store.listing_key(A))["standard"])
        self.assertEqual(1, store.backfill_standard_addresses()["updated"])
        self.assertEqual(ALT, store.get_record(rid)["address"])

    def test_backfill_requires_same_building_and_zip_even_without_unit(self):
        rid = self.add(BASE, conclusion="通过")
        standard = "123 Main Street, Birmingham AL 35203"
        for wrong in (standard.replace("35203", "35204"), standard.replace("123", "125")):
            store.smarty_cache_put(store.listing_key(BASE), "pass", wrong)
            self.assertEqual(0, store.backfill_standard_addresses()["updated"])
        store.smarty_cache_put(store.listing_key(BASE), "pass", standard)
        self.assertEqual(1, store.backfill_standard_addresses()["updated"])
        self.assertEqual(standard, store.get_record(rid)["address"])
