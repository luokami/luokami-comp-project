"""短地址详情重试。所有记录只落在临时 SQLite。"""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import tests
from server import config, record_retry, store


class RetrySearchContextTests(unittest.TestCase):
    def setUp(self):
        scope = dict(city="Los Angeles", state="CA", source="loopnet", address="6121 Santa Monica Blvd",
                     listing_url="https://www.loopnet.com/Listing/6121-Santa-Monica-Blvd/1234/")
        self.row = dict(address=scope["address"], source=scope["source"], listing_url=scope["listing_url"],
                        conclusion="待重试", quality={"retry_context": {"budget": [0, 5000], "search_scope": scope}})

    def test_finish_temporary_failure_keeps_original_listing_retryable(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=root, DB_PATH=root / "test.db", SHOTS_DIR=root / "shots"))
        store.init_db()
        rid = store.insert_record(dict(self.row, conclusion="核查中"), budget=(0, 5000))
        store.update_record(rid, conclusion="待重试", notes="详情页正文或地址未就绪，待重试")
        saved = store.get_record(rid)
        self.assertEqual(saved["conclusion"], "待重试")
        self.assertEqual(store.archive_unretryable_retries(), 0)
        job = record_retry.prepare(saved)
        self.assertEqual((job["params"]["city"], job["params"]["state"]), ("Los Angeles", "CA"))
        self.assertEqual(job["ticket"].row["address"], "6121 Santa Monica Blvd")
        self.assertEqual(store.get_record(rid), saved)

    def test_stale_or_invalid_search_scope_is_rejected(self):
        for change in ({"address": "100 Main St"}, {"source": "crexi"}, {"listing_url": "https://www.loopnet.com/2"},
                       {"city": ""}, {"city": "City, NV"}, {"city": None}, {"state": "ZZ"}, {"state": 2}):
            with self.subTest(change=change):
                row = deepcopy(self.row)
                row["quality"]["retry_context"]["search_scope"].update(change)
                self.assertEqual(record_retry.plan(row)["reason"], record_retry.MISSING_IDENTITY)
        for url in ("", "https://evil.example/Listing/1234/", "http://www.loopnet.com/Listing/1234/"):
            row = deepcopy(self.row)
            row["listing_url"] = url
            row["quality"]["retry_context"]["search_scope"]["listing_url"] = url
            self.assertEqual(record_retry.plan(row)["reason"], record_retry.MISSING_IDENTITY)
        self.assertFalse(record_retry.plan(dict(self.row, quality={}))["eligible"])

    def test_actual_address_has_priority_over_scope(self):
        row = dict(self.row, address="123 Main St, Boise, ID 83702")
        self.assertEqual(record_retry.location_context(row), ("Boise", "ID"))

    def test_saved_conflicts_and_uncertain_billing_remain_blocked(self):
        for fields in ({"conflicts": ["套间冲突"]}, {"terms": {"office_status": "exclude"}},
                       {"smarty_checks": [{"kind": "uncertain_delivery"}]}):
            row = dict(self.row, quality={**self.row["quality"], **fields})
            self.assertFalse(record_retry.plan(row)["eligible"])

    def test_short_address_never_resumes_later_stages(self):
        self.row["quality"].update(listing=dict(source="loopnet", url=self.row["listing_url"]),
                                   terms=dict(base_monthly=1800, area_sf=600), address_status="楼栋已核验")
        for step2 in ("", "pass：地址通过"):
            job = record_retry.prepare(dict(self.row, step2=step2))
            self.assertEqual(job["plan"]["phase"], "listing")
            self.assertIsNone(job["ticket"].resume)
