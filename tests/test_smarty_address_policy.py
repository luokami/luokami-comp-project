"""模拟 Smarty 返回，验证地址真实性与邮件投递标记相互独立。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tests
from server import config, store
from server.steps import smarty


ADDRESS = "123 Example St Ste 200, Birmingham, AL 35203"
STANDARD = "123 Example St Ste 200, Birmingham AL 35203"


def response(dpv="Y", **flags):
    return {"analysis": {"dpv_match_code": dpv, **flags},
            "delivery_line_1": "123 Example St Ste 200",
            "components": {"city_name": "Birmingham", "state_abbreviation": "AL",
                           "zipcode": "35203", "street_suffix": "St"}}


class SmartyAddressTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DB_PATH=root / "test.db",
                                         SMARTY_AUTH_ID="mock", SMARTY_AUTH_TOKEN="mock"))
        store.init_db()
        self.query = self.enterContext(patch.object(smarty, "_counted_query"))
        self.card = self.enterContext(patch.object(smarty, "_result_card", return_value="card"))

    def test_warning_flags_persist_across_verify_and_batch_cache(self):
        self.query.return_value = response(dpv_cmra="Y", dpv_vacant="Y", dpv_no_stat="Y",
                                           dpv_footnotes=["AA", "BB", "R7", "R5"])
        result = smarty.verify_address(ADDRESS)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(len(result["warnings"]), 5)
        for check in (smarty.standardize_address, smarty.verify_address):
            cached = check(ADDRESS)
            self.assertEqual(cached["warnings"], result["warnings"])
            self.assertIn("NoStat", cached["message"])
        self.assertTrue(self.card.call_args.kwargs["ok"])
        self.query.assert_called_once()
        store.insert_record(dict(address=ADDRESS, conclusion="通过"))
        self.assertEqual(store.backfill_standard_addresses()["updated"], 1)

    def test_legacy_rejection_and_unverified_pass_do_not_control_new_requests(self):
        store.smarty_cache_put("zip:35203|" + store.listing_key(ADDRESS), "fail")
        store.smarty_cache_put(store.listing_key(ADDRESS), "pass", STANDARD)
        self.query.return_value = response(dpv_footnotes="AABBRR")
        current = smarty.standardize_address(ADDRESS)
        self.assertFalse(current["cached"])
        self.assertIn("CMRA", current["message"])
        self.assertEqual(smarty.verify_address(ADDRESS)["warnings"], current["warnings"])
        self.query.assert_called_once()

    def test_unconfirmed_secondary_cannot_poison_cache(self):
        self.query.return_value = response("S", dpv_vacant="Y")
        self.assertEqual(smarty.standardize_address(ADDRESS)["status"], "fail")
        self.assertEqual(smarty.verify_address(ADDRESS)["status"], "fail")
        self.assertEqual(self.query.call_count, 2)

    def test_match_without_standard_fields_never_passes_or_caches(self):
        for key in ("delivery_line_1", "components", "city_name", "state_abbreviation"):
            payload = response()
            del (payload if key in payload else payload["components"])[key]
            self.query.return_value = payload
            for check in (smarty.verify_address, smarty.standardize_address):
                with self.subTest(key=key, check=check.__name__):
                    self.assertEqual(check(ADDRESS)["status"], "suspect")
                    self.assertIsNone(store.smarty_cache_get(store.smarty_cache_key(ADDRESS)))
        self.card.assert_not_called()

    def test_cache_pass_without_address_forces_fresh_validation(self):
        store.smarty_cache_put(store.smarty_cache_key(ADDRESS), "pass", "")
        self.query.return_value = response()
        self.assertEqual(smarty.verify_address(ADDRESS)["standard_address"], STANDARD)
        self.query.assert_called_once()

    def test_missing_suite_overrides_flags_and_absent_candidate_never_passes(self):
        for index, payload in enumerate((response("D"), response(dpv_footnotes="AAN1"),
                                          response(dpv_footnotes=["AA", "C1", "R1"]), None)):
            address = ADDRESS.replace("200", str(300 + index))
            self.query.return_value = payload
            result = smarty.verify_address(address)
            self.assertEqual(result["status"], "fail")
            if payload:
                self.assertIn("缺房间号", result["message"])
        self.assertEqual(self.query.call_count, 4)
