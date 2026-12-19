"""公司分支及同州个人电话的离线回归，不访问外网、付费接口或业务数据库。"""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tests
from server import config, email_enrich as mail, listing_quality, store
from server.steps import broker_directory as directory, ccim_chapters, sior_directory


ROW = dict(agent="Taylor Reed（CBRE）", source="crexi", phone="8655550133", email="",
           address="234 Main St, Knoxville, TN 37919", conclusion="通过")
CARD = dict(name="Taylor Reed", company="CBRE", city="Memphis", state="TN",
            phone="(865) 555-0133", email="taylor.reed@cbre.com", url="https://example.invalid/card",
            personal_phone=True)
PERSON = dict({"@type": "Person"}, name="Taylor Reed", worksFor={"name": "CBRE"}, telephone=CARD["phone"],
              email=CARD["email"], address={"addressLocality": "Memphis", "addressRegion": "TN"})


class CompanyIdentityTests(unittest.TestCase):
    def test_observed_branch_labels_preserve_original_record(self):
        for label, state, firm in [
            ("Colliers - Birmingham, Alabama", "AL", "Colliers"),
            ("Colliers - Boise, Idaho", "ID", "Colliers"),
            ("Colliers - Nampa, Idaho", "ID", "Colliers"),
            ("Colliers - Los Angeles - Downtown, California", "CA", "Colliers"),
            ("Colliers - Los Angels - Glendale, California", "CA", "Colliers"),
            ("Newmark | Los Angeles - Downtown", "CA", "Newmark"),
            ("Cushman & Wakefield - West Los Angeles, California", "CA", "Cushman & Wakefield"),
        ]:
            with self.subTest(label=label):
                row = dict(ROW, agent=f"Taylor Reed（{label}）", address=f"1 Main St, Example, {state}")
                saved = copy.deepcopy(row)
                context = mail._context(row)
                self.assertEqual(context[0]["company"], firm)
                self.assertEqual(context[0]["domain"], directory._SITES[firm][0])
                self.assertEqual(row, saved)

    def test_affiliate_is_not_parent_or_parent_domain(self):
        for label in ("Cushman & Wakefield / EGS Commercial Real Estate",
                      "Cushman & Wakefield | EGS Commercial", "EGS Commercial Real Estate"):
            context = mail._context(dict(ROW, agent=f"Taylor Reed（{label}）"))
            self.assertEqual(context[0]["company"], "EGS Commercial Real Estate")
            self.assertEqual(context[0]["domain"], "")
        self.assertFalse(directory.same_company("Cushman & Wakefield / EGS Commercial Real Estate",
                                                "Cushman & Wakefield"))
        with patch.object(directory, "_read_public_profile") as read:
            self.assertFalse(directory.lookup_broker(dict(ROW, agent="Taylor Reed（EGS Commercial）")))
        read.assert_not_called()

    def test_unknown_suffixes_and_wrong_branch_state_are_not_recognized(self):
        for label in ("Colliers - Another Company", "Colliers / Unknown Affiliate",
                      "Newmark | Unverified Region", "Cushman & Wakefield / Another Firm"):
            self.assertFalse(directory._company(label, "Knoxville", "TN"))
        self.assertIsNone(mail._context(dict(ROW, agent="Taylor Reed（Colliers - Boise, Idaho）")))
        for label in ("EGS Commercial（JLL）", "Colliers - Boise, Idaho（JLL）"):
            self.assertFalse(directory._company(label))
        self.assertFalse(directory.same_company("Another Co (Affiliate 1)", "Another Co (Affiliate 2)"))

    def test_saved_context_accepts_alias_but_retains_conflict_barriers(self):
        row = dict(ROW, agent="Taylor Reed（Colliers - Birmingham, Alabama）",
                   address="1 Main St, Hoover, AL", company="Colliers - Birmingham, Alabama")
        extra = dict(agent="Taylor Reed（Colliers）", company="Colliers")
        self.assertEqual(mail._context(row, extra)[0]["company"], "Colliers")
        for change in (dict(company="CBRE"), dict(identity_conflict=True)):
            self.assertIsNone(mail._context(row, dict(extra, **change)))
        row["broker_license"] = "01234567"
        self.assertIsNone(mail._context(row, dict(extra, broker_license="01234568")))
        self.assertIsNone(mail._context(ROW, dict(agent="Taylor Reed（JLL）", broker_license="11112222")))

    def test_evidence_merge_uses_aliases_without_losing_raw_company(self):
        row = dict(ROW, agent="Taylor Reed（Colliers - Birmingham, Alabama）",
                   brokerage="Colliers - Birmingham, Alabama", address="1 Main St, Hoover, AL")
        evidence = listing_quality.Evidence(row)
        detail = dict(agent=row["agent"], brokerage="Colliers")
        with patch.object(mail, "association_contact", return_value={"status": "miss"}), \
                patch.object(directory, "lookup_broker", return_value={}):
            evidence.supplement_public(detail, directory.BrokerCache(), lambda: False)
        self.assertFalse(evidence.broker_context.get("identity_conflict"))
        self.assertEqual(row["brokerage"], "Colliers - Birmingham, Alabama")

    def test_aliases_do_not_hide_license_or_branch_state_conflicts_in_pipeline(self):
        for row, detail in (
            (dict(ROW, agent="Taylor Reed", brokerage="Colliers - Boise, Idaho"),
             dict(agent="Taylor Reed", brokerage="Colliers", email="taylor.reed@colliers.com")),
            (dict(ROW, agent="Taylor Reed（Colliers - Birmingham, Alabama）", address="1 Main St, Hoover, AL",
                  broker_license="12345678"),
             dict(agent="Taylor Reed（Colliers）", broker_license="98765432", email="taylor.reed@colliers.com")),
        ):
            for operation in ("merge_detail", "supplement_public"):
                card = copy.deepcopy(row)
                evidence = listing_quality.Evidence(card)
                with patch.object(directory, "lookup_broker") as read, patch.object(mail, "association_contact") as member:
                    if operation == "merge_detail":
                        evidence.merge_detail(detail)
                    else:
                        evidence.supplement_public(detail, directory.BrokerCache(), lambda: False)
                self.assertTrue(evidence.broker_context.get("identity_conflict"), (row, operation))
                self.assertEqual(card["email"], "")
                read.assert_not_called()
                member.assert_not_called()

    def test_normalized_alias_can_merge_detail_without_replacing_raw_name(self):
        row = dict(ROW, agent="Taylor Reed（Colliers - Birmingham, Alabama）", address="1 Main St, Hoover, AL")
        raw_name = row["agent"]
        evidence = listing_quality.Evidence(row)
        evidence.merge_detail(dict(agent="Taylor Reed（Colliers）", email="taylor.reed@colliers.com"))
        self.assertEqual(row["email"], "taylor.reed@colliers.com")
        self.assertEqual(row["agent"], raw_name)

    def test_detail_alias_does_not_allow_phone_or_extension_conflicts(self):
        for number in ("8655550166", "8655550133 x11"):
            row = dict(ROW, agent="Taylor Reed（Colliers - Birmingham, Alabama）", address="1 Main St, Hoover, AL")
            evidence = listing_quality.Evidence(row)
            evidence.merge_detail(dict(agent="Taylor Reed（Colliers）", phone=number, email="taylor.reed@colliers.com"))
            self.assertEqual(row["email"], "")
            self.assertEqual(row["phone"], ROW["phone"])
            self.assertTrue(evidence.broker_context.get("identity_conflict"))


class PublicPhoneAnchorTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("unexpected network")))

    def parse(self, person=None, phone=ROW["phone"]):
        body = '<script type="application/ld+json">' + json.dumps(person or PERSON) + '</script>'
        return directory._parse_page(body, "CBRE", "Taylor Reed", "Knoxville", "TN", phone=phone)

    def test_structured_person_same_state_exact_phone_can_cross_city(self):
        self.assertEqual(self.parse()["email"], CARD["email"])

    def test_structured_conflicts_cannot_cross_city(self):
        for change in (dict(name="Other Person"), dict(worksFor={"name": "JLL"}),
                       dict(address={"addressLocality": "Memphis", "addressRegion": "AL"}),
                       dict(address={"addressLocality": "Memphis"}),
                       dict(telephone="8655550144"),
                       dict(worksFor={"name": "CBRE", "telephone": ROW["phone"]})):
            with self.subTest(change=change):
                self.assertFalse(self.parse(dict(PERSON, **change)))
        for number in ("", "XXX-XXX-0133", "8882730423", "8655550133 x12"):
            self.assertFalse(self.parse(phone=number))

    def test_visible_direct_number_can_cross_city_but_office_or_unlabeled_cannot(self):
        for prefix, accepted in (("Direct: ", True), ("Mobile: ", True), ("Office: ", False), ("", False)):
            body = ('<h1>Taylor Reed</h1><p>' + prefix + ROW["phone"] + '</p>'
                    '<a href="mailto:taylor.reed@cbre.com">Email</a><p>Memphis, TN</p>')
            found = directory._parse_page(body, "CBRE", "Taylor Reed", "Knoxville", "TN", phone=ROW["phone"])
            self.assertEqual(bool(found), accepted, prefix)

    def test_visible_shared_or_missing_state_and_multiple_people_are_rejected(self):
        body = ('<h1>Taylor Reed</h1><p>Direct: 8655550133</p>'
                '<a href="mailto:taylor.reed@cbre.com">Email</a><p>Memphis, TN</p>')
        for bad in (body.replace(", TN", ""), body.replace(", TN", ", AL"),
                    body + '<h2>Other Person</h2><p>8655550133</p>',
                    body + '<h2>Other Person</h2><p>Direct: 8655550133</p>',
                    body + '<p>Office:</p><a href="tel:8655550133">8655550133</a>',
                    body + '<footer>Office: 8655550133</footer>', body + body):
            self.assertFalse(directory._parse_page(bad, "CBRE", "Taylor Reed", "Knoxville", "TN",
                                                   phone=ROW["phone"]))

    def test_structured_person_cannot_override_visible_shared_or_office_phone(self):
        body = '<script type="application/ld+json">' + json.dumps(PERSON) + '</script>'
        for fragment in ('<h1>Taylor Reed</h1><p>Office: 8655550133</p>',
                         '<h1>Taylor Reed</h1><h2>Other Person</h2><p>Direct: 8655550133</p>',
                         '<footer><a href="tel:8655550133">Call</a></footer>'):
            self.assertFalse(directory._parse_page(body + fragment, "CBRE", "Taylor Reed", "Knoxville", "TN",
                                                   phone=ROW["phone"]))

    def test_structured_person_cannot_override_visible_person_conflicts(self):
        body = '<script type="application/ld+json">' + json.dumps(PERSON) + '</script><h1>Taylor Reed</h1>'
        for fragment in ('<p>Direct: 8655550133 x13</p>', '<p>Memphis, AL</p>',
                         '<a href="mailto:treed@cbre.com">Email</a>',
                         '<h2>Other Person</h2><a href="TEL:8655550133">Call</a>'):
            self.assertFalse(directory._parse_page(body + fragment, "CBRE", "Taylor Reed", "Knoxville", "TN",
                                                   phone=ROW["phone"]))
        valid = '<p>Direct: 8655550133</p><p>Memphis, TN</p><a href="mailto:taylor.reed@cbre.com">Email</a>'
        self.assertTrue(directory._parse_page(body + valid, "CBRE", "Taylor Reed", "Knoxville", "TN",
                                              phone=ROW["phone"]))

    def test_explicit_state_formats_are_checked_in_both_profile_paths(self):
        visible = ('<h1>Taylor Reed</h1><p>Direct: 8655550133</p>'
                   '<a href="mailto:taylor.reed@cbre.com">Email</a>')
        structured = '<script type="application/ld+json">' + json.dumps(PERSON) + '</script>'
        for place in ('<p>Knoxville AL</p>', '<p>Knoxville</p><p>AL</p>',
                      '<p>Knoxville, AL 37919 United States</p>'):
            for prefix in ("", structured):
                self.assertFalse(directory._parse_page(prefix + visible + '<p>Memphis, TN</p>' + place,
                                                       "CBRE", "Taylor Reed", "Knoxville", "TN", phone=ROW["phone"]))
        for place in ('<p>West Memphis TN</p>', '<p>West Memphis</p><p>TN</p>',
                      '<p>West Memphis, TN 37919 United States</p>'):
            self.assertTrue(directory._parse_page(visible + place, "CBRE", "Taylor Reed", "Knoxville", "TN",
                                                  phone=ROW["phone"]))

    def test_next_person_address_does_not_hide_name_boundary(self):
        visible = ('<h1>Taylor Reed</h1><a href="mailto:taylor.reed@cbre.com">Email</a>'
                   '<div>Other Person</div><p>Memphis, TN</p><p>Direct: 8655550133</p>')
        structured = '<script type="application/ld+json">' + json.dumps(PERSON) + '</script>'
        for prefix in ("", structured):
            self.assertFalse(directory._parse_page(prefix + visible, "CBRE", "Taylor Reed", "Knoxville", "TN",
                                                   phone=ROW["phone"]))

    def test_lookup_passes_anchor_through_real_parser(self):
        cache = directory.BrokerCache()
        html = '<script type="application/ld+json">' + json.dumps(PERSON) + '</script>'
        with patch.object(directory, "_read_public_profile", return_value=html):
            self.assertEqual(directory.lookup_broker(ROW, cache=cache)["email"], CARD["email"])
            self.assertFalse(directory.lookup_broker(dict(ROW, phone=""), cache=cache))


class FreeAssociationAnchorTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(config, "EMAIL_ENRICH_ENABLED", True))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("unexpected network")))
        self.sior = self.enterContext(patch.object(sior_directory, "lookup", return_value={"status":"miss"}))
        self.ccim = self.enterContext(patch.object(ccim_chapters, "lookup", return_value={"status":"miss"}))
        self.company = self.enterContext(patch.object(directory, "lookup_broker", return_value={}))
        self.paid = self.enterContext(patch.object(mail, "_paid", side_effect=AssertionError("paid forbidden")))

    def tearDown(self):
        self.paid.assert_not_called()

    def test_sior_and_ccim_same_state_personal_phone_can_cross_city(self):
        for provider in (self.sior, self.ccim):
            self.sior.return_value = self.ccim.return_value = {"status":"miss"}
            provider.return_value = {"status":"ok", "cards":[CARD]}
            self.assertEqual(mail.resolve(ROW, allow_paid=False)["email"], CARD["email"])

    def test_cross_city_still_blocks_name_company_state_email_phone_and_ambiguity(self):
        for change in (dict(name="Other Person"), dict(company="JLL"), dict(state="AL"),
                       dict(email="other@cbre.com"), dict(phone="8655550144"), dict(ambiguous=True),
                       dict(phone="8655550133 x12"), dict(phone="", phones=[ROW["phone"]])):
            self.sior.return_value = {"status":"ok", "cards":[dict(CARD, **change)]}
            self.assertNotEqual(mail.resolve(ROW, allow_paid=False)["status"], "hit", change)
        self.sior.return_value = {"status":"ok", "cards":[CARD]}
        for phone in ("", "8882730423", "XXX-XXX-0133"):
            self.assertNotEqual(mail.resolve(dict(ROW, phone=phone), allow_paid=False)["status"], "hit")

    def test_shared_phone_duplicate_name_and_cached_identity_are_blocked(self):
        self.sior.return_value = {"status":"ok", "cards":[CARD, dict(CARD, name="Other Person")]}
        self.assertEqual(mail.resolve(ROW, allow_paid=False)["status"], "conflict")
        self.sior.return_value = {"status":"ok", "cards":[CARD, CARD]}
        self.assertEqual(mail.resolve(ROW, allow_paid=False)["status"], "conflict")
        self.sior.return_value = {"status":"ok", "cards":[CARD]}
        cache = directory.BrokerCache()
        self.assertEqual(mail.resolve(ROW, cache=cache, allow_paid=False)["status"], "hit")
        self.assertEqual(mail.resolve(dict(ROW, phone="8655550144"), cache=cache,
                                      allow_paid=False)["status"], "conflict")

    def test_ccim_office_number_is_not_a_cross_city_anchor(self):
        data = dict(count=1, headers=["member name", "company", "contact info"], name="Taylor Reed",
                    person="Taylor Reed", place="CBRE\nMemphis, TN",
                    contact="Office:\n8655550133\ntaylor.reed@cbre.com", emails=[CARD["email"]])
        parsed = ccim_chapters._parse(data, "Taylor Reed", "flccim.org")
        who, _ = mail._context(ROW)
        self.assertEqual(mail._member_match(who, ROW, "CCIM", parsed)["status"], "conflict")
        parsed = ccim_chapters._parse(dict(data, contact=data["contact"].replace("Office:", "Mobile:")),
                                      "Taylor Reed", "flccim.org")
        self.assertEqual(mail._member_match(who, ROW, "CCIM", parsed)["status"], "hit")


class HistoricalAnchorTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=root, DB_PATH=root / "test.db",
                                        EMAIL_ENRICH_ENABLED=True))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("unexpected network")))
        self.enterContext(patch.object(mail, "association_contact", return_value={"status":"miss"}))
        self.enterContext(patch.object(directory, "lookup_broker", return_value={}))
        self.paid = self.enterContext(patch.object(mail, "_paid", side_effect=AssertionError("paid forbidden")))
        store.init_db()
        past = dict(ROW, address="1 Other St, Memphis, TN", email=CARD["email"],
                    quality={"contacts":{"email":{"kind":"挂牌", "url":CARD["url"]}}})
        store.insert_record(past)
        self.row = dict(ROW, id=99)

    def tearDown(self):
        self.paid.assert_not_called()

    def test_same_state_personal_phone_reuses_provenance_across_city(self):
        result = mail.resolve(self.row, allow_paid=False)
        self.assertEqual((result["email"], result["url"]), (CARD["email"], CARD["url"]))

    def test_shared_number_is_not_a_personal_anchor(self):
        store.insert_record(dict(ROW, agent="Other Person（CBRE）", address="2 Other St, Memphis, TN"))
        self.assertEqual(mail.resolve(self.row, allow_paid=False)["status"], "conflict")

    def test_wrong_phone_company_state_and_extension_do_not_reuse(self):
        for change in (dict(phone="8655550144"), dict(agent="Taylor Reed（JLL）"),
                       dict(address="1 Main St, Birmingham, AL"), dict(phone="8655550133 x12")):
            self.assertNotEqual(mail.resolve(dict(self.row, **change), allow_paid=False)["status"], "hit")

    def test_historical_license_conflict_and_missing_state_are_blocked(self):
        previous = store.list_records()[0]
        quality = dict(previous["quality"], broker_context=dict(agent=previous["agent"], broker_license="12345678"))
        store.update_record(previous["id"], quality=quality)
        row = dict(self.row, quality={"broker_context":dict(agent=ROW["agent"], broker_license="87654321")})
        self.assertEqual(mail.resolve(row, allow_paid=False)["status"], "conflict")
        peer = dict(previous, address="", city="Memphis", state="", quality=previous["quality"])
        query = dict(self.row, address="", city="Knoxville", state="")
        with patch.object(store, "recent_broker_contacts", return_value=[peer]):
            self.assertNotEqual(mail.resolve(query, allow_paid=False)["status"], "hit")

    def test_extra_context_license_is_used_against_history(self):
        previous = store.list_records()[0]
        quality = dict(previous["quality"], broker_context=dict(agent=ROW["agent"], broker_license="12345678"))
        store.update_record(previous["id"], quality=quality)
        extra = dict(agent=ROW["agent"], broker_license="12345679")
        self.assertEqual(mail.resolve(self.row, extra=extra, allow_paid=False)["status"], "conflict")
