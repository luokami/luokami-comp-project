"""Serper 邮箱与电话反查离线回归：使用临时 SQLite 与模拟响应，不访问外网。"""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import httpx
import tests
from server import config, email_enrich as mail, store
from server.steps import broker_directory as directory, serper_enrich as serper


def _serper_resp(organic, code=200):
    resp = MagicMock(status_code=code)
    resp.json.return_value = {"organic": organic}
    return resp


class SerperEnrichTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            config,
            DATA_DIR=root,
            DB_PATH=root / "isolated.db",
            SERPER_API_KEY="mock-serper-key",
            APOLLO_API_KEY="",
            HUNTER_API_KEY="",
            EMAIL_ENRICH_ENABLED=True,
            EMAIL_ENRICH_MIN_CONF=50,
        ))
        self.enterContext(patch.object(serper, "_COOLDOWN", {}))
        self.enterContext(patch.object(serper.proxy_runtime, "wait_ready", return_value=True))
        self.enterContext(patch.object(serper.proxy_runtime, "url", return_value=""))
        self.enterContext(patch.object(mail, "association_contact", return_value={"status": "miss"}))
        self.enterContext(patch.object(directory, "lookup_broker", return_value={}))
        store.init_db()

    def _insert(self, **overrides):
        base = dict(
            agent="David Havens（Jared Commercial）",
            source="crexi",
            address="100 Main St, Springfield, MO 65806",
            listing_url="https://www.crexi.com/lease/properties/9999/main",
            email="",
            phone="",
            conclusion="通过",
        )
        base.update(overrides)
        rid = store.insert_record(base)
        self.assertTrue(rid)
        return store.get_record(rid)

    def test_snippet_hit_saves_both_email_and_phone(self):
        row = self._insert(quality={"terms": {"area_sf": 900}, "missing": ["邮箱", "电话"], "total": 7, "filled": 5})
        organic = [{
            "title": "David Havens - Jared Commercial",
            "snippet": "Springfield, MO. Contact David Havens at dhavens@jaredcommercial.com. Direct: (417) 555-0192. Fax: (417) 555-0199.",
            "link": "https://jaredcommercial.com/team/david-havens",
        }]
        with patch.object(serper.httpx, "Client") as client:
            client.return_value.__enter__.return_value.post.return_value = _serper_resp(organic)
            res = mail.enrich_record(row)
        self.assertEqual(res["status"], "hit")
        self.assertEqual(res["email"], "dhavens@jaredcommercial.com")
        self.assertEqual(res["phone"], "(417) 555-0192")
        after = store.get_record(row["id"])
        self.assertEqual(after["email"], "dhavens@jaredcommercial.com")
        self.assertEqual(after["phone"], "(417) 555-0192")
        self.assertIn("邮箱", after["quality"]["contact_channels"])
        self.assertIn("电话", after["quality"]["contact_channels"])
        self.assertEqual(after["quality"]["missing"], [])
        self.assertEqual(after["quality"]["filled"], 7)

    def test_rejects_stale_employer_brand_domain(self):
        row = self._insert(
            agent="Bradley Avery（Industry Partners）",
            address="200 Pine St, Los Angeles, CA 90012",
            listing_url="https://www.crexi.com/lease/properties/9998/pine",
        )
        organic = [{
            "title": "Bradley Avery - Industry Partners",
            "snippet": "Bradley Avery Industry Partners email bradleyavery@kw.com",
            "link": "https://kiwisinla.com/events",
        }]
        with patch.object(serper.httpx, "Client") as client, \
                patch.object(serper, "_read_public_profile", return_value=""):
            client.return_value.__enter__.return_value.post.return_value = _serper_resp(organic)
            res = mail.resolve(row)
        self.assertEqual(res["status"], "unverified")
        self.assertFalse(res.get('email'))

    def test_free_webmail_requires_phone_corroboration(self):
        no_phone = self._insert(agent="Jane Doe（Acme Realty）", listing_url="https://www.crexi.com/lease/properties/9997/a")
        organic_free = [{
            "title": "Jane Doe - Acme Realty",
            "snippet": "Jane Doe Acme Realty. Springfield, MO. email: janedoe@gmail.com Direct: (417) 555-0144",
            "link": "https://example.org/jane",
        }]
        with patch.object(serper.httpx, "Client") as client, \
                patch.object(serper, "_read_public_profile", return_value=""):
            client.return_value.__enter__.return_value.post.return_value = _serper_resp(organic_free)
            self.assertEqual(mail.resolve(no_phone)["status"], "unverified")
            with_phone = self._insert(
                agent="Jane Doe（Acme Realty）",
                phone="417-555-0144",
                address="101 Main St, Springfield, MO 65806",
                listing_url="https://www.crexi.com/lease/properties/9996/b",
            )
            res = mail.resolve(with_phone)
        self.assertEqual(res["status"], "hit")
        self.assertEqual(res["email"], "janedoe@gmail.com")

    def test_stage2_fetches_official_team_page_and_skips_aggregators(self):
        row = self._insert(
            agent="Michael F. Rojas（WESTMAC Commercial Brokerage Company）",
            address="300 Wilshire Blvd, Los Angeles, CA 90010",
            listing_url="https://www.crexi.com/lease/properties/9995/wilshire",
        )
        organic = [
            {"title": "Michael Rojas Email", "snippet": "Unlock email", "link": "https://rocketreach.co/michael-rojas"},
            {"title": "Michael F. Rojas - WESTMAC", "snippet": "Team profile", "link": "https://www.westmac.com/team/michael-f-rojas/"},
        ]
        team_html = """
        <html><body>
          <h1>Michael F. Rojas</h1>
          <p>Senior Vice President</p><p>Los Angeles, CA</p><p>Direct:</p>
          <a href="tel:3105550188">(310) 555-0188</a>
          <a href="mailto:mrojas@westmac.com">mrojas@westmac.com</a>
        </body></html>
        """
        with patch.object(serper.httpx, "Client") as client, \
                patch.object(serper, "_read_public_profile", return_value=team_html) as reader:
            client.return_value.__enter__.return_value.post.return_value = _serper_resp(organic)
            res = mail.resolve(row)
        self.assertEqual(res["status"], "hit")
        self.assertEqual(res["email"], "mrojas@westmac.com")
        self.assertEqual(res["phone"], "(310) 555-0188")
        reader.assert_called_once_with("https://www.westmac.com/team/michael-f-rojas/")

    def test_phone_only_result_persists_phone_without_faking_email(self):
        row = self._insert(
            agent="Michael F. Rojas（WESTMAC Commercial Brokerage Company）",
            address="301 Wilshire Blvd, Los Angeles, CA 90010",
            listing_url="https://www.crexi.com/lease/properties/9994/wilshire",
        )
        organic = [
            {"title": "Michael F. Rojas - WESTMAC", "snippet": "Profile", "link": "https://www.westmac.com/team/michael-f-rojas/"},
        ]
        team_html = "<html><body><h1>Michael F. Rojas</h1><p>Los Angeles, CA</p><p>Direct:</p><a href='tel:3105550177'>(310) 555-0177</a></body></html>"
        with patch.object(serper.httpx, "Client") as client, \
                patch.object(serper, "_read_public_profile", return_value=team_html):
            client.return_value.__enter__.return_value.post.return_value = _serper_resp(organic)
            res = mail.enrich_record(row)
        self.assertEqual(res["status"], "phone_only")
        after = store.get_record(row["id"])
        self.assertEqual(after["email"], "")
        self.assertEqual(after["phone"], "(310) 555-0177")

    def test_conflict_on_multiple_distinct_emails(self):
        row = self._insert()
        organic = [
            {"title": "David Havens - Jared Commercial", "snippet": "Springfield, MO. dhavens@jaredcommercial.com", "link": "https://jaredcommercial.com/1"},
            {"title": "David Havens - Jared Commercial", "snippet": "Springfield, MO. david.havens@jaredcommercial.com", "link": "https://jaredcommercial.com/2"},
        ]
        with patch.object(serper.httpx, "Client") as client:
            client.return_value.__enter__.return_value.post.return_value = _serper_resp(organic)
            res = mail.resolve(row)
        self.assertEqual(res["status"], "conflict")

    def test_cache_reuse_and_phone_conflict_revalidation(self):
        row1 = self._insert()
        organic = [{
            "title": "David Havens - Jared Commercial",
            "snippet": "David Havens Jared Commercial. Springfield, MO. dhavens@jaredcommercial.com Direct: (417) 555-0192",
            "link": "https://jaredcommercial.com/team/david-havens",
        }]
        with patch.object(serper.httpx, "Client") as client:
            client.return_value.__enter__.return_value.post.return_value = _serper_resp(organic)
            first = mail.resolve(row1)
            second = mail.resolve(row1)
            conflict = mail.resolve(dict(row1, phone="417-555-0999"))
        self.assertEqual(first["status"], "hit")
        self.assertEqual(second["status"], "hit")
        self.assertTrue(second.get("cached"))
        self.assertEqual(conflict["status"], "conflict")
        client.return_value.__enter__.return_value.post.assert_called_once()

    def test_retry_only_before_connect_and_cooldown_on_429(self):
        row = self._insert()
        organic = [{
            "title": "David Havens - Jared Commercial",
            "snippet": "David Havens Jared Commercial. Springfield, MO. dhavens@jaredcommercial.com",
            "link": "https://jaredcommercial.com/team/david-havens",
        }]
        with patch.object(serper.httpx, "Client") as client, patch.object(serper.time, "sleep"):
            post = client.return_value.__enter__.return_value.post
            post.side_effect = [httpx.ConnectError("reset"), _serper_resp(organic)]
            res = mail.resolve(row)
        self.assertEqual(res["status"], "hit")
        self.assertEqual(post.call_count, 2)

        row_rt = self._insert(
            agent="Alex Reed（Jared Commercial）",
            address="102 Main St, Springfield, MO 65806",
            listing_url="https://www.crexi.com/lease/properties/9993/c",
        )
        with patch.object(serper.httpx, "Client") as client:
            post = client.return_value.__enter__.return_value.post
            post.side_effect = httpx.ReadTimeout("read timeout")
            res_rt = mail.resolve(row_rt)
        self.assertEqual(res_rt["status"], "api_error")
        post.assert_called_once()

        row_429 = self._insert(
            agent="Mark Cole（Jared Commercial）",
            address="103 Main St, Springfield, MO 65806",
            listing_url="https://www.crexi.com/lease/properties/9992/d",
        )
        with patch.object(serper.httpx, "Client") as client:
            post = client.return_value.__enter__.return_value.post
            post.return_value = _serper_resp([], code=429)
            self.assertEqual(mail.resolve(row_429)["status"], "cooldown")
            self.assertEqual(mail.resolve(row_429)["status"], "cooldown")
        post.assert_called_once()

    def test_dry_run_and_free_only_never_call_serper(self):
        row = self._insert()
        with patch.object(serper.httpx, "Client") as client:
            self.assertEqual(mail.enrich_record(row, dry_run=True, allow_paid=True)["status"], "free_miss")
            self.assertEqual(mail.resolve(row, allow_paid=False)["status"], "free_miss")
        client.assert_not_called()
