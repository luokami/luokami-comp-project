"""Offline regressions for Serper identity, cache, persistence and provider boundaries."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import tests  # Isolate configuration and the import-time database before importing server.
from server import config, email_enrich as mail, store
from server.steps import broker_directory as directory, serper_enrich as serper


WHO = dict(name="David Havens", first="David", last="Havens", company="Jared Commercial",
           domain="", city="Springfield", state="MO", phone="")
URL = "https://jaredcommercial.com/team/david-havens"
EMAIL = "dhavens@jaredcommercial.com"
PHONE = "417-555-0111"
TITLE = "David Havens - Jared Commercial"
CARD = "<h1>David Havens</h1><p>Jared Commercial</p><p>Springfield, MO</p>"
EMPTY = ({"organic": []}, 200)


def organic(snippet, title=TITLE, link=URL):
    return [{"title": title, "snippet": snippet, "link": link}]


class SerperSafetyTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            config, DATA_DIR=root, DB_PATH=root / "isolated.db", SERPER_API_KEY="mock-serper",
            APOLLO_API_KEY="mock-apollo", HUNTER_API_KEY="", EMAIL_ENRICH_ENABLED=True,
            EMAIL_ENRICH_MIN_CONF=50,
        ))
        self.enterContext(patch.object(serper, "_COOLDOWN", {}))
        self.enterContext(patch.object(serper.httpx, "Client", side_effect=AssertionError("offline only")))
        self.post = self.enterContext(patch.object(serper, "_post_search", return_value=EMPTY))
        self.read = self.enterContext(patch.object(serper, "_read_public_profile", return_value=""))
        self.enterContext(patch.object(mail, "_known_contact", return_value={}))
        self.enterContext(patch.object(mail, "association_contact", return_value={"status": "miss"}))
        self.enterContext(patch.object(directory, "lookup_broker", return_value={}))
        self.paid = self.enterContext(patch.object(mail, "_paid", return_value={"status": "miss"}))

    def insert(self, **overrides):
        store.init_db()
        row = dict(agent="David Havens（Jared Commercial）", source="crexi",
                   listing_url="https://www.crexi.com/lease/properties/9999/main",
                   address="100 Main St, Springfield, MO 65806", conclusion="通过",
                   email="", phone="")
        row.update(overrides)
        return store.get_record(store.insert_record(row))

    def assert_rejected(self, result):
        self.assertIn(result["status"], {"miss", "conflict"})
        self.assertFalse(result.get("email") or result.get("phone"))

    def test_name_cannot_come_from_email_or_url(self):
        for email, link in [("david.havens@jaredcommercial.com", "https://jaredcommercial.com/"),
                            (EMAIL, URL)]:
            with self.subTest(email=email):
                items = organic(f"Springfield, MO. Email: {email}", "Jared Commercial", link)
                self.assert_rejected(serper._extract_from_organic(items, WHO))

    def test_missing_or_conflicting_region_cannot_confirm_identity(self):
        for region in ("", "Springfield, IL", "Kansas City, MO", "West Springfield, MO"):
            with self.subTest(region=region):
                items = organic(f"David Havens - Jared Commercial. {region}. Email: {EMAIL}")
                self.assert_rejected(serper._extract_from_organic(items, WHO))

    def test_city_containing_a_state_name_is_preserved(self):
        for city, state in (("Kansas City", "MO"), ("New York", "NY"),
                            ("Washington", "DC"), ("Oklahoma City", "OK")):
            for separator in (", ", " "):
                with self.subTest(city=city, state=state, separator=separator):
                    items = organic(f"{city}{separator}{state}. Email: {EMAIL}")
                    result = serper._extract_from_organic(items, dict(WHO, city=city, state=state))
                    self.assertEqual((result["status"], result.get("email")), ("hit", EMAIL))

    def test_team_profile_recognizes_matching_and_conflicting_full_state_names(self):
        local = CARD.replace("Springfield, MO", "Springfield, Missouri") + f"<p>{EMAIL}</p>"
        hit = serper._parse_team_html(local, URL, WHO)
        self.assertEqual((hit["status"], hit.get("email")), ("hit", EMAIL))
        conflicting = CARD + f"<p>{EMAIL}</p><p>Chicago, Illinois</p>"
        self.assertEqual(serper._parse_team_html(conflicting, URL, WHO)["status"], "conflict")

    def test_same_state_city_exception_requires_existing_personal_number(self):
        known = dict(WHO, phone="4175550111")
        snippet = f"David Havens. Kansas City, MO. {EMAIL} Direct: {PHONE}"
        items = organic(snippet)
        hit = serper._extract_from_organic(items, known)
        self.assertEqual((hit["status"], hit["email"]), ("hit", EMAIL))
        self.assertFalse(hit.get("phone"))
        self.assert_rejected(serper._extract_from_organic(items, WHO))
        for other in (snippet.replace("Direct:", "Office:"), snippet.replace("MO", "KS"),
                      snippet.replace(PHONE, "417-555-0112")):
            with self.subTest(snippet=other):
                self.assert_rejected(serper._extract_from_organic(organic(other), known))

    def test_former_employer_is_not_current_company_evidence(self):
        items = organic(f"David Havens, formerly with Jared Commercial. Springfield, MO. Email: {EMAIL}",
                        "David Havens - CBRE")
        self.assert_rejected(serper._extract_from_organic(items, WHO))

    def test_personal_address_at_other_company_blocks_a_phone_only_hit(self):
        items = organic(f"Springfield, MO. david.havens@cbre.com Direct: {PHONE}")
        result = serper._extract_from_organic(items, WHO)
        self.assertEqual(result["status"], "conflict")
        self.assertFalse(result.get("phone") or result.get("email"))

    def test_explicit_current_employer_can_confirm_same_company(self):
        items = organic(f"Springfield, MO. Current employer: Jared Commercial. Email: {EMAIL} Direct: {PHONE}")
        result = serper._extract_from_organic(items, WHO)
        self.assertEqual((result["status"], result.get("email"), result.get("phone")), ("hit", EMAIL, PHONE))

    def test_current_company_conflict_overrides_matching_title_and_old_email(self):
        for statement in ("Current employer: CBRE", "David Havens is now with CBRE after leaving Jared Commercial",
                          "David Havens left Jared Commercial", "Current employer: XYZ"):
            with self.subTest(statement=statement):
                items = organic(f"Springfield, MO. {statement}. Email: {EMAIL} Direct: {PHONE}")
                self.assert_rejected(serper._extract_from_organic(items, dict(WHO, phone="4175550111")))
        html = CARD + f"<p>David Havens - CBRE</p><p>{EMAIL}</p>"
        self.assert_rejected(serper._parse_team_html(html, URL, WHO))

    def test_new_out_of_state_address_without_comma_blocks_even_matching_phone(self):
        items = organic(f"Springfield, MO. Relocated to Chicago IL 60601. {EMAIL} Direct: {PHONE}")
        self.assert_rejected(serper._extract_from_organic(items, dict(WHO, phone="4175550111")))

    def test_full_state_name_conflicts_even_with_matching_phone_and_original_city(self):
        items = organic(f"Springfield, MO. Springfield, Illinois. {EMAIL} Direct: {PHONE}")
        result = serper._extract_from_organic(items, dict(WHO, phone="4175550111"))
        self.assertEqual(result["status"], "conflict")

    def test_multiple_wrong_numbers_cannot_hide_direct_phone_conflict(self):
        items = organic(f"Springfield, MO. {EMAIL} Direct: 417-555-0122 Mobile: 417-555-0133")
        self.assert_rejected(serper._extract_from_organic(items, dict(WHO, phone="4175550111")))

    def test_direct_extension_is_preserved_and_compared(self):
        items = organic(f"David Havens - Springfield, MO. {EMAIL} Direct: {PHONE};ext=44")
        match = serper._extract_from_organic(items, WHO)
        self.assertEqual(match["status"], "hit")
        self.assertEqual(match["phone"], PHONE + ";ext=44")
        other = dict(WHO, phone="4175550111x45")
        self.assert_rejected(serper._extract_from_organic(items, other))

    def test_split_office_label_cannot_mask_a_conflicting_direct_line(self):
        html = CARD + f"<p>Office:</p><p>{PHONE}</p><p>Direct: 417-555-0199</p><p>{EMAIL}</p>"
        wrong = serper._parse_team_html(html, URL, dict(WHO, phone="4175550111"))
        self.assertEqual(wrong["status"], "conflict")
        right = serper._parse_team_html(html, URL, dict(WHO, phone="4175550199"))
        self.assertEqual((right["status"], right["email"]), ("hit", EMAIL))

    def test_visible_extension_requires_exact_main_number_and_extension(self):
        for suffix in ("</p><p>ext.44", " EXT #44"):
            with self.subTest(suffix=suffix):
                html = CARD + f"<p>Direct: {PHONE}{suffix}</p><p>{EMAIL}</p>"
                missing_ext = serper._parse_team_html(html, URL, dict(WHO, phone="4175550111"))
                self.assertEqual(missing_ext["status"], "conflict")
                exact = serper._parse_team_html(html, URL, dict(WHO, phone="4175550111x44"))
                self.assertEqual((exact["status"], exact["email"]), ("hit", EMAIL))
                new = serper._parse_team_html(html, URL, WHO)
                self.assertEqual(mail._phone_key(new["phone"]), "4175550111x44")

    def test_phone_conflicts_survive_email_only_and_phone_only_results(self):
        first = organic(f"Springfield, MO. {EMAIL} Direct: {PHONE}")
        middle = organic(f"Springfield, MO. {EMAIL}")
        last = organic(f"Springfield, MO. {EMAIL} Direct: 417-555-0199")
        phone_only = organic("Springfield, MO. Direct: 417-555-0199")
        for items in (first + middle + last, first + phone_only, phone_only + first):
            with self.subTest(items=items):
                self.assertEqual(serper._extract_from_organic(items, WHO)["status"], "conflict")

    def test_team_page_does_not_cross_to_the_next_person(self):
        for tag in ("h2", "div"):
            with self.subTest(tag=tag):
                html = CARD + f"<{tag}>Another Person</{tag}><p>Mobile: {PHONE}</p><p>{EMAIL}</p>"
                self.assert_rejected(serper._parse_team_html(html, URL, WHO))

    def test_office_fax_and_unlabelled_numbers_are_not_personal(self):
        for label in ("Office: ", "Main: ", "Fax: ", ""):
            with self.subTest(label=label):
                html = CARD + f"<p>{label}{PHONE}</p>"
                self.assert_rejected(serper._parse_team_html(html, URL, WHO))
                items = organic(f"Springfield, MO. {EMAIL} {label}{PHONE}")
                self.assertFalse(serper._extract_from_organic(items, WHO).get("phone"))

    def test_team_page_keeps_same_person_mobile_only(self):
        html = CARD + f"<p>Mobile: {PHONE}</p><h2>Another Person</h2><p>Direct: 417-555-0199</p>"
        result = serper._parse_team_html(html, URL, WHO)
        self.assertEqual(result["status"], "phone_only")
        self.assertEqual(result["phone"], PHONE)

    def test_identical_mobile_rows_on_two_cards_are_shared(self):
        number = f"<p>Mobile: {PHONE}</p>"
        html = CARD + number + "<h2>Another Person</h2>" + number
        self.assert_rejected(serper._parse_team_html(html, URL, WHO))

    def test_lowercase_other_person_owns_the_following_direct_line(self):
        items = organic(f"Springfield, MO. jane smith Direct: {PHONE}")
        self.assert_rejected(serper._extract_from_organic(items, WHO))

    def test_longer_name_and_generation_cannot_confirm_target(self):
        for name in ("Mark David Havens", "David Havens Jr.", "David Havens, Jr.", "David Havens III"):
            with self.subTest(name=name):
                items = organic(f"Springfield, MO. Email: {EMAIL}", title=f"{name} - Jared Commercial")
                self.assert_rejected(serper._extract_from_organic(items, WHO))
                html = CARD.replace(WHO["name"], name) + f"<p>{EMAIL}</p>"
                self.assert_rejected(serper._parse_team_html(html, URL, WHO))

    def test_lowercase_other_person_before_punctuated_contact(self):
        for label in (". Direct:", " | Mobile:", "; Cell:"):
            with self.subTest(label=label):
                items = organic(f"Springfield, MO. jane smith{label} {PHONE}. Email: {EMAIL}")
                self.assert_rejected(serper._extract_from_organic(items, WHO))

    def test_official_pages_must_agree_in_both_orders(self):
        profiles = organic("Profile") + organic("Profile", link=URL + "-second")
        first = CARD + f"<p>{EMAIL}</p><p>Mobile: {PHONE}</p>"
        for other in (CARD + "<p>david.havens@jaredcommercial.com</p>",
                      CARD + "<p>Mobile: 417-555-0199</p>",
                      CARD + "<p>Chicago, IL</p>" + f"<p>{EMAIL}</p>"):
            for pages in ([first, other], [other, first]):
                with self.subTest(pages=pages):
                    self.read.side_effect = pages
                    result = serper._fetch_team_page(profiles, WHO, lambda: False)
                    self.assertEqual(result["status"], "conflict")
                    self.assertFalse(result.get("email") or result.get("phone"))

    def test_another_person_inside_the_same_block_invalidates_phone_attribution(self):
        with self.subTest(source="snippet"):
            items = organic(f"Jane Doe. Springfield, MO. Direct: {PHONE}")
            self.assert_rejected(serper._extract_from_organic(items, WHO))
        with self.subTest(source="profile"):
            html = CARD + f"<p>Mobile: {PHONE}</p><p>another.person@jaredcommercial.com</p>"
            self.assert_rejected(serper._parse_team_html(html, URL, WHO))
        with self.subTest(source="uppercase"):
            items = organic(f"JANE SMITH. Springfield, MO. Direct: {PHONE}")
            self.assert_rejected(serper._extract_from_organic(items, WHO))
        with self.subTest(source="split-name"):
            html = CARD + f"<span>Jane</span><span>Smith</span><p>Mobile: {PHONE}</p>"
            self.assert_rejected(serper._parse_team_html(html, URL, WHO))

    def test_company_domain_requires_exact_brand_or_approved_mapping(self):
        for company, domain in [("Blackwood Realty", "kw.com"), ("Express Properties", "expcommercial.com"),
                                ("CUSHMAN & WAKEFIELD EGS INC", "cushmanwakefield.com"),
                                ("Jared Commercial", "jared-news.example")]:
            with self.subTest(company=company):
                self.assertFalse(serper._domain_matches_company(domain, company))
        for company, domain in [("CBRE", "cbre.com"), ("Colliers", "colliers.com"),
                                ("WESTMAC Commercial Brokerage Company", "westmac.com"),
                                ("Jared Commercial", "jaredcommercial.com"), ("DAUM", "daumcommercial.com")]:
            with self.subTest(company=company):
                self.assertTrue(serper._domain_matches_company(domain, company))

    def test_team_url_rejects_company_word_in_unrelated_host(self):
        self.assertTrue(serper._is_candidate_team_url(URL, TITLE, WHO))
        for host in ("jared-news.example", "jaredcommercial.com.example"):
            with self.subTest(host=host):
                url = URL.replace("jaredcommercial.com", host)
                self.assertFalse(serper._is_candidate_team_url(url, TITLE, WHO))

    def test_malformed_team_url_is_rejected_without_throwing(self):
        for url in ("https://[invalid/team", "https://jaredcommercial.com:abc/team/david-havens"):
            with self.subTest(url=url):
                self.assertFalse(serper._is_candidate_team_url(url, TITLE, WHO))

    def test_script_link_cannot_serve_as_a_snippet_source(self):
        items = organic(f"Springfield, MO. {EMAIL} Direct: {PHONE}", link="javascript:void(0)")
        self.assert_rejected(serper._extract_from_organic(items, WHO))

    def test_fresh_and_cached_lookups_do_not_expose_raw_profile_evidence(self):
        self.post.return_value = ({"organic": organic("Profile")}, 200)
        self.read.return_value = CARD + f"<p>{EMAIL}</p><!--private-profile-marker-->"
        for cached in (False, True):
            with self.subTest(cached=cached):
                result = serper.lookup(WHO)
                self.assertEqual((result["status"], result["email"]), ("hit", EMAIL))
                self.assertEqual(bool(result.get("cached")), cached)
                self.assertNotIn("evidence", result)
                self.assertNotIn("html", result)
                self.assertNotIn("private-profile-marker", repr(result))
        self.read.assert_called_once_with(URL)

    def test_legacy_cache_cannot_self_confirm_from_current_phone(self):
        legacy = dict(status="hit", email="davidhavens@gmail.com", phone="", has_phone=True, url=URL)
        result = serper._revalidate_cached(legacy, dict(WHO, phone="4175550111"))
        self.assertNotEqual(result["status"], "hit")
        self.assertFalse(result.get("email"))

    def test_gmail_cache_rechecks_original_personal_number(self):
        items = organic(f"David Havens. Jared Commercial. Springfield, MO. davidhavens@gmail.com Direct: {PHONE}")
        self.post.return_value = ({"organic": items}, 200)
        original = dict(WHO, phone="4175550111")
        self.assertEqual(serper.lookup(original)["status"], "hit")
        again = serper.lookup(original)
        self.assertEqual(again["status"], "hit")
        self.assertTrue(again.get("cached"))
        self.post.assert_called_once()
        self.assert_rejected(serper.lookup(dict(WHO, phone="4175550199")))

    def test_negative_cache_separates_middle_names(self):
        first = dict(WHO, name="David Alan Havens")
        self.assertEqual(serper.lookup(first)["status"], "miss")
        self.post.reset_mock()
        self.assertEqual(serper.lookup(dict(WHO, name="David Brian Havens"))["status"], "miss")
        self.assertTrue(self.post.called)

    def test_negative_cache_cannot_hide_a_change_of_city_or_phone(self):
        first = dict(WHO, phone="4175550111")
        self.assertEqual(serper.lookup(first)["status"], "miss")
        self.post.reset_mock()
        self.assertTrue(serper.lookup(first).get("cached"))
        self.post.assert_not_called()
        moved = dict(first, city="Kansas City")
        for updated in (moved, dict(moved, phone="4175550199")):
            with self.subTest(updated=updated):
                self.post.reset_mock()
                self.assertEqual(serper.lookup(updated)["status"], "miss")
                self.assertTrue(self.post.called)

    def test_placeholder_email_replaced_when_only_email_is_found(self):
        row = self.insert(email="N/A")
        with patch.object(mail, "resolve", return_value=dict(status="hit", source="Serper", email=EMAIL)):
            self.assertEqual(mail.enrich_record(row)["status"], "hit")
        self.assertEqual(store.get_record(row["id"])["email"], EMAIL)

    def test_two_field_success_replaces_both_placeholders(self):
        row = self.insert(email="请联系官网", phone="N/A")
        self.assertTrue(store.save_verified_email(row, dict(source="Serper", email=EMAIL, phone=PHONE)))
        after = store.get_record(row["id"])
        self.assertEqual((after["email"], after["phone"]), (EMAIL, PHONE))

    def test_manual_phone_is_not_overwritten_or_reported_as_saved(self):
        manual = "417-555-0122 / 417-555-0133"
        row = self.insert(phone=manual)
        result = dict(status="hit", source="Serper", email=EMAIL, phone=PHONE)
        with patch.object(mail, "resolve", return_value=result):
            saved = mail.enrich_record(row)
        after = store.get_record(row["id"])
        self.assertEqual(after["phone"], manual)
        self.assertFalse(saved.get("phone"))
        self.assertNotIn("phone", after["quality"].get("contacts", {}))
        if saved["status"] == "hit":
            self.assertEqual(after["email"], EMAIL)

    def test_serper_phone_participates_in_paid_check_and_keeps_its_source(self):
        row = self.insert()
        phone = dict(status="phone_only", source="Serper", phone=PHONE, url=URL, score=95)
        checked_phones = []

        def paid_hit(provider, who, stopped):
            checked_phones.append(who.get("phone"))
            return dict(status="hit", source=provider, email=EMAIL, score=98,
                        url="https://apollo.example/contact")

        self.paid.side_effect = paid_hit
        with patch.object(serper, "lookup", return_value=phone):
            result = mail.enrich_record(row, allow_paid_fallback=True)
        self.assertEqual(result["status"], "hit")
        self.paid.assert_called_once()
        self.assertEqual(checked_phones, ["4175550111"])
        after = store.get_record(row["id"])
        self.assertEqual((after["email"], after["phone"]), (EMAIL, PHONE))
        sources = after["quality"]["contacts"]
        self.assertEqual(sources["phone"]["source"], "Serper")
        self.assertEqual(sources["phone"]["url"], URL)
        self.assertEqual(sources["email"]["source"], "Apollo")

    def test_conflicting_paid_phone_rejects_the_merge_before_write(self):
        row = self.insert()
        phone = dict(status="phone_only", source="Serper", phone=PHONE, url=URL, score=95)
        self.paid.return_value = dict(status="hit", source="Apollo", email=EMAIL,
                                      phone="417-555-0199", score=98)
        with patch.object(serper, "lookup", return_value=phone):
            result = mail.enrich_record(row, allow_paid_fallback=True)
        self.paid.assert_called_once()
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(store.get_record(row["id"]), row)

    def test_second_query_failure_is_not_cached_as_a_miss(self):
        self.post.side_effect = [EMPTY, (None, 503), EMPTY, EMPTY]
        self.assertEqual(serper.lookup(WHO)["status"], "api_error")
        self.assertEqual(serper.lookup(WHO)["status"], "miss")
        self.assertEqual(self.post.call_count, 4)

    def test_organic_array_does_not_hide_provider_error_on_either_query(self):
        row = self.insert()
        for error in ({"error": "exhausted"}, {"errors": ["quota"]}, {"statusCode": 429},
                      {"status": "failed"}, {"success": False}):
            failure = (dict(error, organic=[]), 200)
            for responses in ([failure], [EMPTY, failure]):
                with self.subTest(error=error, responses=len(responses)):
                    self.post.side_effect = responses
                    result = mail.resolve(row, allow_paid_fallback=True)
                    self.assertEqual(result["status"], "api_error")
                    self.paid.assert_not_called()
                    self.assertFalse(list(config.DATA_DIR.rglob("*.json")))

    def test_http_200_error_payload_never_becomes_a_cached_or_billable_miss(self):
        row = self.insert()
        error = ({"error": "response unavailable"}, 200)
        self.post.side_effect = [error, EMPTY, error, EMPTY, EMPTY]
        for calls in (1, 3):
            self.assertEqual(mail.resolve(row, allow_paid_fallback=True)["status"], "api_error")
            self.assertEqual(self.post.call_count, calls)
            self.paid.assert_not_called()
        self.assertEqual(mail.resolve(row)["status"], "miss")
        self.assertEqual(self.post.call_count, 5)
        self.paid.assert_not_called()

    def test_stopped_never_starts_a_search_or_profile_read(self):
        for run in (serper._run_queries, serper.lookup):
            with self.subTest(entry=run.__name__):
                self.post.reset_mock()
                self.read.reset_mock()
                self.assertEqual(run(WHO, stopped=lambda: True)["status"], "stopped")
                self.post.assert_not_called()
                self.read.assert_not_called()

    def test_no_automatic_paid_fallback_on_failure_cooldown_or_miss(self):
        row = self.insert()
        for status in ("api_error", "cooldown", "miss"):
            with self.subTest(status=status), patch.object(serper, "lookup", return_value={"status": status}):
                self.paid.reset_mock()
                self.assertEqual(mail.resolve(row)["status"], status)
                self.paid.assert_not_called()

    def test_explicit_paid_fallback_after_miss(self):
        row = self.insert()
        with patch.object(serper, "lookup", return_value={"status": "miss"}):
            mail.resolve(row, allow_paid_fallback=True)
        self.paid.assert_called_once()
        self.assertEqual(self.paid.call_args.args[0], "Apollo")

    def test_explicit_fallback_never_spends_on_serper_error_or_cooldown(self):
        row = self.insert()
        for code, status in [(502, "api_error"), (503, "api_error"), (429, "cooldown")]:
            with self.subTest(code=code):
                self.post.return_value = (None, code)
                self.assertEqual(mail.resolve(row, allow_paid_fallback=True)["status"], status)
                self.paid.assert_not_called()
        self.post.reset_mock()
        self.assertEqual(mail.resolve(row, allow_paid_fallback=True)["status"], "cooldown")
        self.post.assert_not_called()
        self.paid.assert_not_called()

    def test_provider_path_without_serper_is_unchanged(self):
        row = self.insert()
        with patch.object(config, "SERPER_API_KEY", ""):
            mail.resolve(row)
        self.post.assert_not_called()
        self.paid.assert_called_once()
        self.assertEqual(self.paid.call_args.args[0], "Apollo")
