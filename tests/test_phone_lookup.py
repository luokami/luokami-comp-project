"""采集流程的电话查询用例。所有公开查询和付费请求均由假数据代替。"""
import unittest
from unittest.mock import patch

import httpx

from server import phone_lookup as phone


ROW = dict(agent="Taylor Reed（CBRE）", address="234 Main St, Knoxville, TN 37919",
           phone="请联系该官网工作人员", email="", source="crexi")
CARD = dict(name="Taylor Reed", company="CBRE", city="Knoxville", state="TN",
            email="taylor.reed@cbre.com", phone="8655550133", url="https://example.invalid/card")
PERSON = dict(name="Taylor Reed", organization={"name": "CBRE", "phone": "8655550122"},
              city="Knoxville", state="Tennessee", id="PERSON", match_confidence="high")
NUMBER = dict(sanitized_number="+18655550133", raw_number="8655550133", type_cd="work_direct",
              confidence_cd="high", status_cd="valid_number", dnc_status_cd="not_found")
RID = "-718432950164203887"


def initial(person=PERSON):
    return httpx.Response(200, json={"person": person, "request_id_str": RID,
                                    "phone_enrichment": {"status": "pending", "request_id": "123"}})


def complete(numbers=(NUMBER,), person_id="PERSON", request_id=RID):
    return httpx.Response(200, json={"request_type": "phone", "request_id": request_id,
        "webhook_result": {"status": "success", "people": [
            {"status": "success", "id": person_id, "phone_numbers": numbers}]}})


class PhoneLookupTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(phone.config, "APOLLO_API_KEY", "fake"))
        self.sior = self.enterContext(patch.object(phone.sior_directory, "lookup", return_value={"status":"miss"}))
        self.ccim = self.enterContext(patch.object(phone.ccim_chapters, "lookup", return_value={"status":"miss"}))
        self.company = self.enterContext(patch.object(phone.directory, "lookup_broker", return_value={}))
        self.send = self.enterContext(patch.object(phone.mail, "_request", return_value=initial()))
        self.poll = self.enterContext(patch.object(phone.mail, "_http_get", return_value=complete()))

    def test_first_proof_wins_and_does_not_mutate_input(self):
        self.sior.return_value = {"status":"ok", "cards":[CARD]}
        saved = ROW.copy()
        hit = phone.lookup(ROW, None, True)
        self.assertEqual((hit["source"], hit["phone"]), ("SIOR", CARD["phone"]))
        self.assertEqual(saved, ROW)
        self.ccim.assert_not_called()
        self.company.assert_not_called()
        self.send.assert_not_called()

    def test_missing_phone_continues_after_email_hit(self):
        self.sior.return_value = {"status":"ok", "cards":[dict(CARD, phone="")]}
        self.ccim.return_value = {"status":"ok", "cards":[CARD]}
        self.assertEqual(phone.lookup(ROW, None, True)["source"], "CCIM")
        self.ccim.return_value = {"status":"miss"}
        self.company.return_value = dict(CARD, source="cbre.com", agent=ROW["agent"], listing_url=CARD["url"])
        self.assertEqual(phone.lookup(ROW, None, True)["source"], "cbre.com")
        self.assertTrue(self.company.call_args.kwargs["require_region"])
        self.send.assert_not_called()

    def test_same_name_or_wrong_city_cannot_fall_through_to_paid(self):
        for cards in [[CARD, CARD], [dict(CARD, city="Memphis")], [dict(CARD, company="JLL")]]:
            self.sior.return_value = {"status":"ok", "cards":cards}
            self.assertEqual(phone.lookup(ROW, None, True)["status"], "conflict")
        self.sior.return_value = {"status":"unavailable"}
        self.assertEqual(phone.lookup(ROW, None, True)["status"], "directory_unavailable")
        self.send.assert_not_called()

    def test_dont_overwrite_or_send_incomplete_evidence(self):
        for fields in [dict(agent="Taylor Reed（Your name）"), dict(agent="Taylor Reed"), dict(address=""),
                       dict(email="other@cbre.com"), dict(phone="8655550100"), dict(phone="两个可能的电话")]:
            self.assertFalse(phone.lookup(dict(ROW, **fields), None, True)["phone"])
        self.assertEqual(phone.lookup(ROW, None, True, lambda: True)["status"], "stopped")
        self.sior.assert_not_called()
        self.assertEqual(phone.lookup(ROW, None)["status"], "free_miss")
        self.assertEqual(phone.lookup(ROW, None, "false")["status"], "free_miss")
        with patch.object(phone.config, "APOLLO_API_KEY", ""):
            self.assertEqual(phone.lookup(ROW, None, True)["status"], "no_key")
        self.send.assert_not_called()

    def test_paid_poll_does_not_resubmit(self):
        pending = {"error_details": {"code": "WEBHOOK_RESULT.NOT_FOUND.RESULT_PENDING",
                                     "suggestions": [{"retry_after_seconds": 0}]}}
        self.poll.side_effect = [httpx.Response(404, json=pending), complete()]
        cache = phone.directory.BrokerCache()
        for _ in range(2):
            self.assertEqual(phone.lookup(ROW, cache, True)["phone"], "+18655550133")
            for i in range(65):
                cache.members(("free", i), lambda: {"status": "miss"})
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], "POST")
        self.assertEqual(self.send.call_args.kwargs["params"]["poll_only"], "true")
        self.assertEqual(self.poll.call_count, 2)
        self.assertTrue(self.poll.call_args.args[0].endswith("/" + RID))

    def test_paid_wrong_name_firm_city_state_or_low_confidence(self):
        for change in [dict(city="Memphis"), dict(state="Alaska"), dict(name="Taylor M. Reed"),
                       dict(organization={"name":"JLL"}), dict(match_confidence="medium")]:
            self.send.return_value = initial(dict(PERSON, **change))
            self.assertEqual(phone.lookup(ROW, None, True)["status"], "conflict")
        self.poll.assert_not_called()

    def test_no_main_line_or_wrong_person(self):
        for reply in [complete(person_id="other"), complete(request_id="123"), complete([]),
                      complete([dict(NUMBER, type_cd="other")]), complete([dict(NUMBER, status_cd="unknown")]),
                      complete([dict(NUMBER, raw_number="8655550155")]), complete([dict(NUMBER, dnc_status_cd="found")]),
                      complete([NUMBER, dict(NUMBER, sanitized_number="+18655550144", raw_number="8655550144")])]:
            self.poll.return_value = reply
            self.assertFalse(phone.lookup(ROW, None, True)["phone"])

    def test_bad_response_or_timeout_is_not_retried(self):
        for response in [None, httpx.Response(429), httpx.Response(200, text="Invalid")]:
            self.send.return_value = response
            self.assertEqual(phone.lookup(ROW, None, True)["status"], "api_error")
        self.assertEqual(self.send.call_count, 3)
        self.poll.assert_not_called()

    def test_required_region_in_company_profile(self):
        body = "<h1>Taylor Reed</h1><p>8655550133</p><p>{}</p>"
        def parse(place):
            return phone.directory._parse_page(body.format(place), "CBRE", "Taylor Reed", "Knoxville", "TN",
                                               require_region=True)
        self.assertFalse(parse("Knoxville"))
        self.assertFalse(parse("Knoxville, KY"))
        self.assertEqual(parse("Knoxville, TN")["phone"], "8655550133")
