"""邮箱补全离线回归，使用临时 SQLite、公开名片样例与伪造的接口响应。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import tests
from server import config, email_enrich as mail, listing_quality, store
from server.steps import broker_directory as directory

CARD = dict(agent="Jane Doe（CBRE）", source="crexi", address="100 Main St, Irvine, CA 92614",
            listing_url="https://www.crexi.com/lease/properties/1234/main",
            email="", phone="", conclusion="通过")
PERSON = dict(first_name="Jane", last_name="Doe", organization={"name": "CBRE"},
              email="jane.doe@cbre.com", email_status="verified", city="Irvine", state="CA")
PUBLIC = dict(agent=CARD["agent"], email=PERSON["email"], phone="", source="cbre.com",
              listing_url="https://www.cbre.com/people/jane-doe")


def response(body, code=200):
    result = Mock(status_code=code)
    result.json.return_value = body
    return result


class EmailTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=root, DB_PATH=root/"isolated.db",
                                        SERPER_API_KEY="",
                                        APOLLO_API_KEY="mock-apollo", HUNTER_API_KEY="mock-hunter",
                                        EMAIL_ENRICH_ENABLED=True, EMAIL_ENRICH_MIN_CONF=50))
        self.enterContext(patch.object(mail, "_COOLDOWN", {}))
        self.enterContext(patch.object(mail, "association_contact", return_value={"status": "miss"}))
        self.public = self.enterContext(patch.object(directory, "lookup_broker", return_value={}))
        self.post = self.enterContext(patch.object(mail, "_http_post", return_value=response({"person": PERSON})))
        self.get = self.enterContext(patch.object(mail, "_http_get", return_value=response({"data": None})))
        store.init_db()

    def insert(self, **changes):
        rid = store.insert_record(dict(CARD, **changes))
        self.assertTrue(rid)
        return store.get_record(rid)

    def test_free_wins_and_quality_survives(self):
        q = dict(terms={"area_sf": 1230}, street_export={"p": True}, missing=["邮箱"], total=7, filled=6)
        row = self.insert(quality=q)
        self.public.return_value = PUBLIC
        mail.after_pass(row["id"])
        after = store.get_record(row["id"])
        self.assertEqual(after["email"], PERSON["email"])
        self.assertEqual(after["conclusion"], "通过")
        self.assertEqual(after["quality"]["terms"], q["terms"])
        self.assertEqual(after["quality"]["street_export"], q["street_export"])
        self.assertEqual(after["quality"]["filled"], 7)
        self.assertEqual(after["quality"]["contacts"]["email"]["url"], PUBLIC["listing_url"])
        self.post.assert_not_called()
        self.get.assert_not_called()

    def test_no_paid_for_manual_input_missing_identity_or_stopped(self):
        for changes in [dict(email="manual@example.org"), dict(agent="CBRE"),
                        dict(agent="Jane Doe"), dict(agent="Leasing Office (CBRE)"),
                        dict(conclusion="待人工"), dict(company="JLL")]:
            self.assertNotEqual(mail.enrich_record(dict(CARD, **changes))["status"], "hit")
        self.assertEqual(mail.resolve(CARD, stopped=lambda: True)["status"], "stopped")
        self.assertEqual(mail.enrich_record(CARD, dry_run=True, allow_paid=True)["status"], "free_miss")
        self.post.assert_not_called()
        self.get.assert_not_called()

    def test_name_city_state_and_phone_conflict(self):
        for changes in [dict(city="Los Angeles"), dict(state="NY"), dict(first_name="Janet"),
                        dict(state="New York", state_code="CA"), dict(name="Jane Doe", middle_name="B"),
                        dict(name="Jane Doe", full_name="Jane B Doe"),
                        dict(phone_number="9495550130"), dict(full_name="Jane B Doe"),
                        dict(organization={"name": "JLL"}), dict(email="info@cbre.com"),
                        dict(email="jane.doe@jll.com"), dict(email_status="guessed")]:
            with self.subTest(changes=changes):
                self.post.return_value = response({"person": dict(PERSON, **changes)})
                who = mail._context(dict(CARD, phone="949-555-0134"))[0]
                result = mail._paid_response("Apollo", who)
                self.assertNotEqual(mail._validate("Apollo", who, result)["status"], "hit")

    def test_conflicting_public_number_does_not_buy_or_merge(self):
        row = dict(CARD, phone="6025550198")
        self.public.return_value = dict(PUBLIC, phone="6025550155")
        listing_quality.Evidence(row).supplement_public({}, None, lambda: False)
        self.assertEqual(row["email"], "")
        self.assertEqual(mail.resolve(row)["status"], "conflict")
        self.post.assert_not_called()

    def test_hunter_only_after_confirmed_miss(self):
        self.post.return_value = response({"person": None})
        self.get.return_value = response({"data": dict(PERSON, verification={"status": "valid"},
                                                       score=85, company="CBRE", accept_all=False)})
        self.assertEqual(mail.resolve(CARD)["source"], "Hunter")
        self.post.assert_called_once()
        self.get.assert_called_once()
        self.assertEqual(self.get.call_args.args[1]["domain"], "cbre.com")
        self.assertNotIn("api_key", self.get.call_args.args[1])
        self.assertEqual(mail.resolve(CARD, min_conf=90)["status"], "low_score")
        self.get.assert_called_once()

    def test_hunter_uncertain_results_are_never_written(self):
        config.APOLLO_API_KEY = ""
        for changes in [dict(accept_all=True), dict(verification={"status":"unknown"}),
                        dict(first_name="John"), dict(company="JLL"), dict(score="100")]:
            d = dict(PERSON, verification={"status":"valid"}, company="CBRE", score=95)
            self.get.return_value = response({"data":dict(d, **changes)})
            who = mail._context(CARD)[0]
            self.assertNotEqual(mail._validate("Hunter", who, mail._paid_response("Hunter", who))["status"],"hit")

    def test_local_public_name_and_phone_before_paid(self):
        previous = self.insert(email="jane.doe@cbre.com",phone="9495550123",
                               quality={"contacts":{"email":{"kind":"挂牌","url":CARD["listing_url"]}}})
        other = dict(CARD, id=previous["id"]+1, phone="949.555.0123")
        self.assertEqual(mail.resolve(other)["email"], PERSON["email"])
        self.assertEqual(mail.resolve(dict(other, address="1 Main St, Tustin, CA 92780"),
                                      allow_paid=False)["email"], PERSON["email"])
        self.post.assert_not_called()
        self.assertEqual(mail.resolve(dict(other, phone="9495550124"), allow_paid=False)["status"], "free_miss")

    def test_shared_cache_revalidates_city_and_middle_name(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _:mail.resolve(CARD), range(6)))
        self.assertTrue(all(r["status"]=="hit" for r in results))
        self.assertEqual(mail.resolve(dict(CARD, address="1 Main St, Tustin, CA 92780"))["status"], "conflict")
        self.assertEqual(mail.resolve(dict(CARD,agent="Jane B Doe (CBRE)"))["status"], "unverified")
        self.post.assert_called_once()
        self.get.assert_not_called()

    def test_unverified_cached_and_error_does_not_fail_listing(self):
        self.post.return_value = response({"person":dict(PERSON,email_status="guessed")})
        for _ in range(2):
            self.assertEqual(mail.resolve(CARD)["status"],"unverified")
        self.post.assert_called_once()
        other = self.insert(agent="James Smith (CBRE)")
        self.post.return_value = response({},429)
        mail.after_pass(other["id"])
        self.assertEqual(mail.resolve(other)["status"], "cooldown")
        self.get.assert_not_called()
        self.assertEqual(store.get_record(other["id"]),other)

    def test_no_overwriting_edits(self):
        row = self.insert()
        store.update_record(row["id"],email="user@example.org")
        self.assertEqual(mail.enrich_record(row)["status"],"changed")
        self.assertEqual(store.get_record(row["id"])["email"],"user@example.org")

    def test_api_free_dry_run_and_disabled(self):
        import run
        row = self.insert()
        with patch.object(run.proxy_runtime,"check_once",return_value=True):
            self.assertEqual(run.api_email_enrich({})["done"][0]["status"],"free_miss")
            self.public.return_value = PUBLIC
            self.assertEqual(run.api_email_enrich({"dry_run":True,"allow_paid":True})["hit"],1)
            self.assertEqual(store.get_record(row["id"])["email"],"")
            self.assertEqual(run.api_email_enrich({"dry_run":False,"allow_paid":False})["hit"],1)
            self.assertEqual(store.get_record(row["id"])["email"],PERSON["email"])
            config.EMAIL_ENRICH_ENABLED=False
            self.assertFalse(run.api_email_enrich({})["ok"])
        self.post.assert_not_called()
        self.get.assert_not_called()


class DirectoryTests(unittest.TestCase):
    def test_public_read_retries_timeout_but_not_denied_or_empty_body(self):
        from server.steps import contact_quality as contacts
        with patch.object(contacts, "_stream_profile", side_effect=[
                contacts.httpx.ReadTimeout("timeout"), "public", "",
                contacts.httpx.ConnectError("connection"), "online"]) as read, \
                patch.object(contacts.proxy_runtime, "wait_ready", return_value=True):
            self.assertEqual(contacts._read_public_profile("https://example.invalid"), "public")
            self.assertEqual(contacts._read_public_profile("https://example.invalid"), "")
            self.assertEqual(contacts._read_public_profile("https://example.invalid"), "online")
            self.assertEqual(read.call_count, 5)

    def test_realistic_company_labels_and_scoped_directory(self):
        self.assertEqual(directory._company("CBRE - Orange County","Irvine"),"CBRE")
        self.assertFalse(directory._company("CBRE - Orange County","Boston"))
        self.assertFalse(directory._company("CBRE - Other Company","Irvine"))
        html = ('<title>HREA | Healthcare Real Estate Advisors</title><p>Jane Doe</p><p>Director</p>'
                '<p>(602) 555-0103</p><a href="mailto:jdoe@healthcarerea.com">jdoe@healthcarerea.com</a>'
                '<p>CA Broker License #: 00123456</p>')
        q = dict(CARD,agent="Jane Doe（HREA | Healthcare Real Estate Advisors）")
        cache = Mock()
        cache.read.return_value = html
        self.assertEqual(directory.lookup_broker(q, cache=cache)["email"], "jdoe@healthcarerea.com")
        result = directory.lookup_broker(q, cache=cache)
        self.assertTrue(directory.phone_conflict({"phone":"6025550177"}, result))
        self.assertFalse(result.get("phone"))
        for rejected in (html+html,html.replace("CA Broker","OR Broker"),html.replace("jdoe@","asmith@")):
            cache.read.return_value = rejected
            self.assertFalse(directory.lookup_broker(q, cache=cache))
