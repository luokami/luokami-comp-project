"""手动补查仅用模拟服务，实际读写临时 SQLite 和 XLSX。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tests
from tests.test_email_enrich import CARD
import run
from server import config, email_enrich as mail, store
from server.steps import serper_enrich as serper
from openpyxl import load_workbook


class EmailTraceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=root, DB_PATH=root/"test.db",
                                        EMAIL_ENRICH_ENABLED=True, SERPER_API_KEY="mock-serper",
                                        EMAIL_ENRICH_MIN_CONF=50, APOLLO_API_KEY="mock-apollo"))
        self.enterContext(patch.object(run.proxy_runtime, "check_once", return_value=True))
        self.enterContext(patch.object(mail.directory, "lookup_broker", return_value={}))
        self.enterContext(patch.object(mail.sior_directory, "lookup", return_value={"status": "miss"}))
        self.enterContext(patch("server.steps.ccim_chapters.lookup", return_value={"status": "miss"}))
        self.paid = self.enterContext(patch.object(mail, "_paid", side_effect=AssertionError))
        self.search = self.enterContext(patch.object(serper, "_post_search", return_value=({"organic": []}, 200)))
        self.enterContext(patch.object(serper, "_cache_path", return_value=root/"cache.json"))
        self.enterContext(patch.object(serper, "_COOLDOWN", {}))
        self.enterContext(patch.object(run.excel_export, "_needs_photo", return_value=False))
        store.init_db()
        self.row = store.get_record(store.insert_record(dict(CARD, phone="949-555-0100")))
        self.body = dict(record_id=self.row["id"], expected=self.row, dry_run=False, allow_paid=True,
                         allow_paid_fallback=False, serper_only_paid=True)

    def test_miss_and_cached_retry(self):
        result = run.api_email_record(self.body)["done"][0]
        self.assertEqual(result["status"], "miss", result)
        self.assertEqual(self.search.call_count, 2)
        self.assertEqual(store.get_record(self.row["id"]), self.row)
        trace = run.api_records()[0]["quality"]["email_trace"]
        self.assertEqual(trace, result["email_trace"])
        self.assertIn("Serper · 补充搜索", [s["name"] for s in trace["steps"]])
        run.api_email_record(self.body)
        self.assertEqual(self.search.call_count, 2)
        self.assertTrue(any(s["cached"] for s in run.api_records()[0]["quality"]["email_trace"]["steps"]))
        store.update_record(self.row["id"], agent="Other Person")
        self.assertNotIn("email_trace", run.api_records()[0]["quality"])
        self.assertFalse(run.api_email_record(self.body)["ok"])
        self.paid.assert_not_called()

    def test_hit_and_export(self):
        store.insert_record(dict(CARD, address="101 Second Ave, Irvine, CA 92614",
                                 agent="Other Person", listing_url="https://example.org/second"))
        with patch.object(serper, "lookup", return_value=dict(status="hit", email="jane.doe@cbre.com",
                                                             score=98, source="Serper")):
            self.assertEqual(run.api_email_record(self.body)["done"][0]["status"], "hit")
        self.assertFalse(run.api_email_record(self.body)["ok"])
        for complete, count in ((False, 3), (True, 2)):
            book = load_workbook(run.api_export(complete_only=complete).path)
            self.assertEqual(book.active.max_row, count)
            values = [c.value for c in book.active[2]]
            for item in (CARD["address"], CARD["agent"], self.row["phone"], "jane.doe@cbre.com"):
                self.assertIn(item, values)
            book.close()

    def test_key_missing_or_error(self):
        with patch.object(config, "SERPER_API_KEY", ""):
            self.assertEqual(run.api_email_record(self.body)["done"][0]["status"], "no_key")
        self.paid.assert_not_called()
        self.search.side_effect = RuntimeError("private-token")
        self.assertEqual(run.api_email_record(self.body)["done"][0]["status"], "api_error")
        self.assertNotIn("private-token", str(run.api_records()))

    def test_dry_run_and_changed_target(self):
        mail.enrich_record(self.row, dry_run=True)
        self.assertNotIn("email_trace", run.api_records()[0]["quality"])
        body = dict(self.body, expected=dict(self.row, address="other"))
        self.assertFalse(run.api_email_record(body)["ok"])
        self.search.assert_not_called()

    def test_manual_retry_ignores_negative_cache(self):
        run.api_email_record(self.body)
        run.api_email_record(dict(self.body, refresh_miss=True))
        self.assertEqual(self.search.call_count, 4)
        self.paid.assert_not_called()

    def test_team_redirect_gzip_and_limits(self):
        import gzip
        import httpx
        from contextlib import nullcontext
        url = "https://example.org/team"
        def response(code, body=b"", **headers):
            return nullcontext(httpx.Response(code, headers={"content-type":"text/html", **headers},
                                               stream=httpx.ByteStream(body)))
        self.enterContext(patch.object(serper.proxy_runtime, "run_connected", side_effect=lambda f: f()))
        with patch.object(serper.httpx, "stream", side_effect=[
                response(301, location="https://www.example.org/person"),
                response(200, gzip.compress(b"test"), **{"content-encoding":"gzip"})]) as stream:
            self.assertEqual(serper._read_public_profile(url), ("test", [url, "https://www.example.org/person"]))
            self.assertEqual(stream.call_count, 2)
        for item, reason in [(response(302, location="https://example.org.evil.test"), "跳转"),
                             (response(301, location="http://example.org/"), "跳转"),
                             (response(403), "HTTP 403"),
                             (response(200, gzip.compress(b"a"*2000001), **{"content-encoding":"gzip"}), "2 MB")]:
            with patch.object(serper.httpx, "stream", return_value=item) as stream:
                with self.assertRaisesRegex(serper._PageError, reason):
                    serper._read_public_profile(url)
                self.assertEqual(stream.call_count, 1)

    def test_redirect_cannot_confirm_disputed_team_page(self):
        from tests.test_serper_live_regressions import JOHN, PROFILE, EMAIL, card
        html = f"<h1>John Anthony</h1><p>Los Angeles, CA</p><p>{EMAIL}</p>"
        alias = PROFILE + "alias"
        with patch.object(serper, "_read_public_profile", return_value=(html, [alias, PROFILE])):
            for disputed in (alias, PROFILE):
                result = serper._fetch_team_page([card("Profile", link=alias)], JOHN["who"], lambda: False,
                                                 uncertain_sources=[serper._source_key(disputed)])
                self.assertEqual(result["status"], "unverified")
            result = serper._fetch_team_page([card("Profile", link=alias)], JOHN["who"], lambda: False)
            self.assertEqual(result["url"], PROFILE)
