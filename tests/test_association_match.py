"""只使用模拟的协会卡片和付费响应，不启动浏览器或读取本地名录。"""
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch

import tests
from server import config, email_enrich as mail
from server.listing_quality import Evidence
from server.steps import broker_directory as directory, ccim_chapters, sior_directory as sior


ROW = dict(agent="Taylor Reed, SIOR（CBRE）", address="234 Main St, Knoxville, TN 37919",
           phone="", email="", source="crexi")
URL = sior._BASE + "?sior_id=01234567-0000-0000-0000-0123456789ab"
CARD = dict(name="Taylor Reed", company="CBRE", city="Knoxville", state="TN",
            email="taylor.reed@cbre.com", phone="8655550133", url=URL)


def success(*cards):
    return {"status": "ok", "cards": cards}


class AssociationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.multiple(config, EMAIL_ENRICH_ENABLED=True, APOLLO_API_KEY="fake",
                                        HUNTER_API_KEY="fake"))
        self.sior = self.enterContext(patch.object(sior, "lookup", return_value=success(CARD)))
        self.ccim = self.enterContext(patch.object(ccim_chapters, "lookup", return_value={"status": "miss"}))
        self.company = self.enterContext(patch.object(directory, "lookup_broker", return_value={}))
        self.paid = self.enterContext(patch.object(mail, "_paid", return_value={"status": "miss"}))

    def test_unique_named_card_and_provenance(self):
        self.sior.return_value = success(dict(CARD, name="Alex Reed"), CARD)
        ev = Evidence(dict(ROW))
        ev.supplement_public({}, directory.BrokerCache(), lambda: False)
        self.assertEqual(ev.card["email"], CARD["email"])
        self.assertEqual(ev.card["phone"], CARD["phone"])
        self.assertEqual(ev.origins["phone"]["url"], URL)
        self.sior.assert_called_once()
        self.ccim.assert_not_called()
        self.company.assert_not_called()
        self.paid.assert_not_called()

    def test_chapter_before_company_and_paid(self):
        self.sior.return_value = {"status": "miss"}
        self.ccim.return_value = success(dict(CARD, url="https://easttennesseeccim.com/directory.php"))
        self.assertEqual(mail.resolve(ROW)["source"], "CCIM")
        self.company.assert_not_called()
        self.paid.assert_not_called()

    def test_same_name_conflict_is_not_a_paid_miss(self):
        for changed in [dict(company="JLL"), dict(city="Memphis"), dict(state="AL"),
                        dict(email="other@cbre.com"), dict(email="taylor.reed@other.example"),
                        dict(ambiguous=True), dict(email="info@cbre.com")]:
            self.sior.return_value = success(dict(CARD, **changed))
            with self.subTest(changed=changed):
                self.assertEqual(mail.resolve(ROW)["status"], "conflict")
        self.sior.return_value = success(CARD, dict(CARD, phone="8655550144"))
        self.assertEqual(mail.resolve(ROW)["status"], "conflict")
        self.sior.return_value = success(CARD)
        self.assertEqual(mail.resolve(dict(ROW, phone="8655550144"))["status"], "conflict")
        self.assertEqual(mail.resolve(dict(ROW, state="AL"))["status"], "no_identity")
        self.paid.assert_not_called()

    def test_cache_shared_read_rechecks_identity_for_every_worker(self):
        cache = directory.BrokerCache()
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: mail.resolve(ROW, cache=cache), range(4)))
        self.assertTrue(all(r["status"] == "hit" for r in results))
        self.assertEqual(mail.resolve(dict(ROW, phone="8655550144"), cache=cache)["status"], "conflict")
        self.sior.assert_called_once()
        self.paid.assert_not_called()

    def test_only_a_real_miss_can_spend(self):
        for state in ("blocked", "unavailable", "ambiguous"):
            self.sior.return_value = {"status":state}
            self.assertNotEqual(mail.resolve(ROW)["status"], "hit")
        self.sior.return_value = {"status":"miss"}
        self.assertEqual(mail.resolve(ROW, allow_paid=False)["status"], "free_miss")
        self.paid.assert_not_called()
        self.assertEqual(mail.resolve(ROW)["status"], "miss")
        self.assertEqual([c.args[0] for c in self.paid.call_args_list], ["Apollo", "Hunter"])

    def test_paid_name_and_company_alone_insufficient(self):
        result = {"status":"candidate", "item":dict(company="CBRE", first_name="Taylor", last_name="Reed",
                                                   score=98, email=CARD["email"])}
        who, _ = mail._context(ROW)
        self.assertEqual(mail._validate("Hunter", who, result)["status"], "unverified")
        result["item"].update(city="Knoxville", state="Tennessee")
        self.assertEqual(mail._validate("Hunter", who, result)["status"], "hit")

    def test_no_spending_if_one_directory_incomplete_or_no_identity_anchor(self):
        phone_only = success(dict(CARD, email=""))
        for first, second in ((phone_only, {"status":"blocked"}), ({"status":"unavailable"}, phone_only)):
            self.sior.return_value, self.ccim.return_value = first, second
            self.assertEqual(mail.resolve(ROW)["status"], "directory_unavailable")
        self.assertEqual(mail.resolve(dict(ROW, address=""))["status"], "no_identity")
        self.paid.assert_not_called()

    def test_prior_conflict_and_phone_check_only(self):
        d = {"agent": ROW["agent"], "identity_conflict": True}
        self.assertEqual(mail.resolve(dict(ROW, quality={"broker_context": d}))["status"], "no_identity")
        self.sior.return_value = {"status": "miss"}
        self.company.return_value = dict(agent=ROW["agent"], check_phone="8655550109", email=CARD["email"])
        self.assertEqual(mail.resolve(dict(ROW, phone=CARD["phone"]))["status"], "conflict")
        self.paid.assert_not_called()

    def test_sior_scoped_result_and_incomplete_page(self):
        data = dict(count="Page 1 — showing 1 member (filtered)", state="TN", query="Reed",
                    cards=[dict(name="Taylor Reed", company="CBRE", region="Knoxville, TN", url=URL,
                                emails=[CARD["email"]], phones=[CARD["phone"]], cells=[])])
        info = sior._parse(data, "Reed", "TN")
        self.assertEqual(info["cards"][0]["phone"], "")  # 办公室电话不当作个人手机
        self.assertEqual(sior._parse(dict(data, more=True), "Reed", "TN")["status"], "ambiguous")
        self.assertEqual(sior._parse(data, "Reed", "TX")["status"], "unavailable")
        data["cards"][0]["url"] = "https://example.com/profile"
        self.assertEqual(sior._parse(data, "Reed", "TN")["status"], "ambiguous")


class SiorRateLimit(unittest.TestCase):
    def test_http_denial_blocks_waiting_worker(self):
        with patch.object(sior.proxy_runtime, "status", return_value={"state": "ready"}), \
                patch.multiple(sior, _next_read=0., _blocked_until=0.), \
                patch.object(sior.association_access, "page") as session:
            pg = session.return_value.__enter__.return_value
            pg.goto.return_value.status = 429
            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(lambda n: sior.lookup(n, "TN", lambda: False), ("Reed", "Davis")))
            self.assertEqual([d["status"] for d in results], ["blocked", "blocked"])
            pg.goto.assert_called_once()
