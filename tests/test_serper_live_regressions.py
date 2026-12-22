"""Replay the public fields of two 2026-12-18 Serper responses, fully offline.

The JSON fixtures preserve ordering, titles, snippets and links. Extra cards below
are synthetic controls, never evidence that either live search returned a hit.
"""
from itertools import permutations
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import tests  # Keep the import-time database in memory.
from server import config, email_enrich as mail
from server.steps import serper_enrich as serper


FIXTURES = Path(__file__).parent / "fixtures" / "serper_live_20261218"
BRYAN = json.loads((FIXTURES / "serper-509.json").read_text(encoding="utf-8"))
JOHN = json.loads((FIXTURES / "serper-483.json").read_text(encoding="utf-8"))
PROFILE = "https://kidder.com/professionals/anthony-john/"
EMAIL = "john.anthony@kidder.com"
PHONE = "213-555-0123"


def card(snippet, *, link=PROFILE):
    return {"title": "John Anthony | Kidder Mathews", "snippet": snippet, "link": link}


def clean_card():
    return card(f"Los Angeles, CA. Email: {EMAIL}")


class SerperLiveRegressionTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            config, DATA_DIR=root, DB_PATH=root / "isolated.db", SERPER_API_KEY="offline-only",
            APOLLO_API_KEY="", HUNTER_API_KEY="", EMAIL_ENRICH_ENABLED=True, EMAIL_ENRICH_MIN_CONF=50))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline only")))
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("offline only")))
        self.enterContext(patch.object(serper, "_COOLDOWN", {}))
        self.search = self.enterContext(patch.object(serper, "_post_search", return_value=({"organic": []}, 200)))
        self.read = self.enterContext(patch.object(serper, "_read_public_profile", return_value=""))

    def assert_hit(self, items, *, who=None):
        result = serper._extract_from_organic(items, who or JOHN["who"])
        self.assertEqual((result["status"], result.get("email"), result.get("url")), ("hit", EMAIL, PROFILE))
        self.assertFalse(result.get("phone"))

    def assert_conflict_in_both_orders(self, first, second, **context):
        for pair in ([first, second], [second, first]):
            with self.subTest(items=pair):
                result = serper._extract_from_organic(pair, dict(JOHN["who"], **context))
                self.assertEqual(result["status"], "conflict")
                self.assertFalse(result.get("email") or result.get("phone"))

    def test_bryan_real_state_and_executive_title_are_not_a_second_person(self):
        profile = BRYAN["organic"][1]
        self.assertFalse(serper._has_other_identity([profile["title"], profile["snippet"]], BRYAN["who"]))

    def test_bryan_real_results_have_no_public_email_or_personal_phone(self):
        result = serper._extract_from_organic(BRYAN["organic"], BRYAN["who"])
        self.assertEqual(result["status"], "miss")
        self.assertFalse(result.get("email") or result.get("phone"))

    def test_john_real_results_do_not_abort_or_auto_accept_a_listing_title(self):
        # The official listing at rank four shows an email, but its title is an
        # address and its contact has a middle initial absent from the input.
        listing = JOHN["organic"][3]
        self.assertIn(EMAIL, listing["snippet"])
        for items in ([listing], JOHN["organic"], list(reversed(JOHN["organic"]))):
            with self.subTest(count=len(items)):
                result = serper._extract_from_organic(items, JOHN["who"])
                self.assertEqual(result["status"], "miss")
                self.assertFalse(result.get("email") or result.get("phone"))

    def test_john_real_team_and_previous_addresses_do_not_veto_valid_card(self):
        for rank in (2, 8):
            noise = JOHN["organic"][rank - 1]
            for items in ([noise, clean_card()], [clean_card(), noise]):
                with self.subTest(rank=rank, first=items[0]["link"]):
                    self.assert_hit(items)

    def test_john_full_replay_and_added_valid_card_are_order_independent(self):
        original = JOHN["organic"]
        for index in (0, 3, len(original)):
            with self.subTest(index=index):
                self.assert_hit(original[:index] + [clean_card()] + original[index:])

    def test_real_noise_allows_second_query_and_cache_reuses_only_valid_card(self):
        self.search.side_effect = [({"organic": JOHN["organic"]}, 200), ({"organic": [clean_card()]}, 200)]
        first = serper.lookup(JOHN["who"])
        cached = serper.lookup(JOHN["who"])
        self.assertEqual((first["status"], first.get("email"), first.get("url")), ("hit", EMAIL, PROFILE))
        self.assertEqual((cached["status"], cached.get("email"), cached.get("cached")), ("hit", EMAIL, True))
        self.assertEqual(self.search.call_count, 2)
        self.read.assert_not_called()

    def test_real_noise_can_reach_official_profile_after_second_query(self):
        self.search.side_effect = [({"organic": JOHN["organic"]}, 200), ({"organic": [card("Profile")]}, 200)]
        self.read.return_value = (
            f"<h1>John Anthony</h1><p>Executive Vice President</p><p>Los Angeles, CA</p><p>{EMAIL}</p>")
        result = serper.lookup(JOHN["who"])
        self.assertEqual((result["status"], result.get("email")), ("hit", EMAIL))
        self.read.assert_called_once_with(PROFILE)

    def test_real_noise_does_not_hide_failure_of_second_query(self):
        self.search.side_effect = [({"organic": BRYAN["organic"]}, 200), (None, 503)]
        result = serper.lookup(BRYAN["who"])
        self.assertEqual(result["status"], "api_error")
        self.assertEqual(self.search.call_count, 2)
        self.read.assert_not_called()

    def test_stop_between_queries_still_prevents_more_requests(self):
        self.search.return_value = ({"organic": JOHN["organic"]}, 200)
        result = serper._run_queries(JOHN["who"], stopped=lambda: self.search.called)
        self.assertEqual(result["status"], "stopped")
        self.search.assert_called_once()
        self.read.assert_not_called()

    def test_official_personal_card_accepts_role_and_state_across_title_boundary(self):
        for role in ("Executive Managing Director", "EXECUTIVE VICE PRESIDENT, SHAREHOLDER",
                     "Senior Vice President", "Managing Director"):
            with self.subTest(role=role):
                profile = card(f"{role}. Los Angeles, CA. {EMAIL}")
                profile["title"] += " | Los Angeles, CA"
                self.assert_hit([profile])

    def test_title_filter_never_suppresses_a_second_person(self):
        for other in ("Jane Smith", "JANE SMITH", "jane smith"):
            with self.subTest(other=other):
                mixed = card(f"Executive Managing Director. Los Angeles, CA. {other} Direct: {PHONE}. {EMAIL}")
                result = serper._extract_from_organic([mixed], JOHN["who"])
                self.assertFalse(result.get("email") or result.get("phone"))
                self.assertIn(result["status"], {"miss", "conflict"})

    def test_director_does_not_turn_an_unlabelled_number_into_a_direct_line(self):
        for role in ("Director", "EXECUTIVE MANAGING DIRECTOR"):
            with self.subTest(role=role):
                profile = card(f"{role}. Los Angeles, CA. P: {PHONE}")
                result = serper._extract_from_organic([profile], JOHN["who"])
                self.assertEqual(result["status"], "miss")
                self.assertFalse(result.get("phone"))
                self.assert_hit([card(f"{profile['snippet']}. Email: {EMAIL}")])

    def test_director_cannot_supply_a_cross_city_phone_anchor(self):
        who = dict(JOHN["who"], phone="2135550123")
        unsupported = card(f"Director. Irvine, CA. P: {PHONE}. Email: {EMAIL}")
        result = serper._extract_from_organic([unsupported], who)
        self.assertEqual(result["status"], "miss")
        self.assertFalse(result.get("email"))
        self.assert_hit([card(f"Director. Irvine, CA. Direct: {PHONE}. Email: {EMAIL}")], who=who)

    def test_job_title_substring_in_another_person_surname_remains_a_conflict(self):
        mixed = card(f"Los Angeles, CA. Jane Directorfield. Direct: {PHONE}. Email: {EMAIL}")
        result = serper._extract_from_organic([mixed], JOHN["who"])
        self.assertIn(result["status"], {"miss", "conflict"})
        self.assertFalse(result.get("email") or result.get("phone"))

    def test_third_party_mixed_card_cannot_donate_phone_or_veto_clean_card(self):
        mixed = card(f"Los Angeles, CA. Jane Smith Direct: {PHONE}. Email: jane.smith@kidder.com",
                     link="https://rocketreach.co/john-anthony-email_7944196")
        rejected = serper._extract_from_organic([mixed], JOHN["who"])
        self.assertFalse(rejected.get("email") or rejected.get("phone"))
        self.assert_hit([mixed, clean_card()])
        self.assert_hit([clean_card(), mixed])

    def test_wrong_state_on_named_official_card_is_still_a_conflict(self):
        self.assert_conflict_in_both_orders(card(f"Phoenix, AZ. {EMAIL}"), clean_card())

    def test_conflicting_direct_line_on_named_official_card_is_still_a_conflict(self):
        self.assert_conflict_in_both_orders(
            card(f"Los Angeles, CA. Direct: {PHONE}. {EMAIL}"), clean_card(), phone="2135550199")

    def test_conflicting_extension_on_named_official_card_is_still_a_conflict(self):
        self.assert_conflict_in_both_orders(
            card(f"Los Angeles, CA. Direct: {PHONE};ext=44. {EMAIL}"), clean_card(), phone="2135550123x45")

    def test_conflicting_current_or_former_company_is_still_a_conflict(self):
        for employer in ("Current employer: CBRE", "Previously at Kidder Mathews"):
            with self.subTest(employer=employer):
                self.assert_conflict_in_both_orders(card(f"Los Angeles, CA. {employer}. {EMAIL}"), clean_card())

    def test_two_different_plausible_emails_remain_ambiguous(self):
        self.assert_conflict_in_both_orders(card("Los Angeles, CA. janthony@kidder.com"), clean_card())

    def test_two_personal_numbers_remain_ambiguous_even_when_email_matches(self):
        self.assert_conflict_in_both_orders(
            card(f"Los Angeles, CA. {EMAIL} Direct: {PHONE}"),
            card(f"Los Angeles, CA. {EMAIL} Mobile: 213-555-0199"))

    def test_authoritative_conflict_does_not_spend_a_second_query(self):
        self.search.return_value = ({"organic": [card(f"Phoenix, AZ. {EMAIL}"), clean_card()]}, 200)
        result = serper.lookup(JOHN["who"])
        self.assertEqual(result["status"], "conflict")
        self.search.assert_called_once()
        self.read.assert_not_called()

    def test_third_party_contradiction_allows_independent_official_evidence(self):
        other = card(f"Phoenix, AZ. Email: {EMAIL}", link="https://directory.example/anthony")
        for items in ([other, clean_card()], [clean_card(), other]):
            with self.subTest(first=items[0]["link"]):
                self.assert_hit(items)
        self.search.side_effect = [({"organic": [other]}, 200), ({"organic": [clean_card()]}, 200)]
        result = serper.lookup(JOHN["who"])
        self.assertEqual((result["status"], result.get("email"), result.get("url")), ("hit", EMAIL, PROFILE))
        self.assertEqual(self.search.call_count, 2)

    def test_unresolved_third_party_contradiction_is_not_a_cached_or_billable_miss(self):
        other = card(f"Phoenix, AZ. Email: {EMAIL}", link="https://directory.example/anthony")
        self.search.side_effect = [({"organic": [other]}, 200), ({"organic": []}, 200)] * 2
        row = dict(agent="John Anthony (Kidder Mathews)", city="Los Angeles", state="CA", phone="", email="")
        with patch.object(config, "APOLLO_API_KEY", "offline-only"), \
                patch.object(mail, "_known_contact", return_value={}), \
                patch.object(mail, "association_contact", return_value={"status": "miss"}), \
                patch.object(mail.directory, "lookup_broker", return_value={}), \
                patch.object(mail, "_paid", return_value={"status": "miss"}) as paid:
            for expected_calls in (2, 4):
                result = mail.resolve(row, allow_paid_fallback=True)
                self.assertEqual(result["status"], "unverified")
                self.assertEqual(self.search.call_count, expected_calls)
                paid.assert_not_called()

    def test_second_person_immediately_before_city_must_not_be_erased_with_address(self):
        mixed = card(f"Los Angeles, CA. Jane Smith Los Angeles, CA. Direct: {PHONE}. {EMAIL}")
        result = serper._extract_from_organic([mixed], JOHN["who"])
        self.assertIn(result["status"], {"miss", "conflict"})
        self.assertFalse(result.get("email") or result.get("phone"))

    def test_second_person_before_another_city_is_not_a_three_word_city(self):
        mixed = card(f"Los Angeles, CA. Jane Smith Irvine, CA. Direct: {PHONE}. {EMAIL}")
        for items in ([mixed], [mixed, clean_card()], [clean_card(), mixed]):
            with self.subTest(items=items):
                result = serper._extract_from_organic(items, JOHN["who"])
                self.assertIn(result["status"], {"miss", "conflict"})
                self.assertFalse(result.get("email") or result.get("phone"))

    def test_second_person_split_at_line_break_with_trailing_contact_is_rejected(self):
        mixed = card(f"Los Angeles, CA. Jane\nSmith. Direct: {PHONE}. {EMAIL}")
        result = serper._extract_from_organic([mixed], JOHN["who"])
        self.assertIn(result["status"], {"miss", "conflict"})
        self.assertFalse(result.get("email") or result.get("phone"))

    def test_profile_does_not_cross_into_split_name_with_role(self):
        html = ("<h1>John Anthony</h1><p>Los Angeles, CA</p><span>Jane</span>"
                f"<span>Smith | Director</span><p>Direct: {PHONE}</p>")
        result = serper._parse_team_html(html, PROFILE, JOHN["who"])
        self.assertIn(result["status"], {"miss", "conflict"})
        self.assertFalse(result.get("email") or result.get("phone"))

    def test_period_terminated_titles_do_not_hide_real_state_or_phone_conflicts(self):
        for role in ("Senior Director", "Executive Director", "Regional Director", "Senior Associate",
                     "Regional Manager", "Chief Executive Officer"):
            with self.subTest(role=role, case="local"):
                self.assert_hit([card(f"{role}. Los Angeles, CA. {EMAIL}")])
            with self.subTest(role=role, case="state"):
                self.assert_conflict_in_both_orders(card(f"{role}. Phoenix, AZ. {EMAIL}"), clean_card())
            with self.subTest(role=role, case="phone"):
                mismatch = card(f"{role}. Los Angeles, CA. Direct: {PHONE}. {EMAIL}")
                self.assert_conflict_in_both_orders(mismatch, clean_card(), phone="2135550199")

    def assert_unverified_without_paid_fallback(self, first, second):
        self.search.side_effect = [({"organic": first}, 200), ({"organic": second}, 200)]
        row = dict(agent="John Anthony (Kidder Mathews)", city="Los Angeles", state="CA", phone="", email="")
        with tempfile.TemporaryDirectory() as cache, \
                patch.multiple(config, DATA_DIR=Path(cache), APOLLO_API_KEY="offline-only"), \
                patch.object(mail, "_known_contact", return_value={}), \
                patch.object(mail, "association_contact", return_value={"status": "miss"}), \
                patch.object(mail.directory, "lookup_broker", return_value={}), \
                patch.object(mail, "_paid", return_value={"status": "miss"}) as paid:
            result = mail.resolve(row, allow_paid_fallback=True)
            paid.assert_not_called()
            self.assertEqual(result["status"], "unverified")
            self.assertFalse(result.get("email") or result.get("phone"))

    def test_third_party_email_in_title_only_still_blocks_paid_fallback(self):
        other = card("Phoenix, AZ.", link="https://directory.example/anthony")
        other["title"] += f" | {EMAIL}"
        self.assert_unverified_without_paid_fallback([other], [])

    def test_unresolved_email_and_phone_only_are_not_a_billable_miss(self):
        other = card(f"Phoenix, AZ. {EMAIL}", link="https://directory.example/anthony")
        phone_only = card(f"Los Angeles, CA. Direct: {PHONE}")
        self.read.return_value = f"<h1>John Anthony</h1><p>Los Angeles, CA</p><p>Direct: {PHONE}</p>"
        for first, second in (([other, phone_only], []), ([phone_only, other], []), ([other], [phone_only])):
            with self.subTest(first=first, second=second):
                self.assert_unverified_without_paid_fallback(first, second)

    def test_same_source_cannot_resolve_its_own_contradiction(self):
        source = "https://directory.example/anthony"
        other = card(f"Phoenix, AZ. {EMAIL}", link=source)
        local = card(f"Los Angeles, CA. {EMAIL}", link=source)
        for first, second in (([other, local], []), ([local, other], []), ([other], [local])):
            with self.subTest(first=first, second=second):
                self.assert_unverified_without_paid_fallback(first, second)
        self.assert_hit([other, local, clean_card()])

    def test_split_names_survive_city_and_state_cleanup(self):
        for name in ("Jane\nSmith Irvine, CA", "Jane\nMa", "Jane\nOh"):
            with self.subTest(name=name):
                mixed = card(f"Los Angeles, CA. {name}. Direct: {PHONE}. {EMAIL}")
                result = serper._extract_from_organic([mixed], JOHN["who"])
                self.assertIn(result["status"], {"miss", "conflict"})
                self.assertFalse(result.get("email") or result.get("phone"))

    def test_mixed_official_profile_cannot_confirm_itself_via_url_variations(self):
        mixed = f"<h1>John Anthony</h1><p>Los Angeles, CA</p><p>Jane Smith | Director</p><p>{EMAIL}</p>"
        clean = f"<h1>John Anthony</h1><p>Los Angeles, CA</p><p>{EMAIL}</p>"
        for alias in (PROFILE + "?ref=2", PROFILE + "#contact", PROFILE.rstrip("/")):
            with self.subTest(alias=alias):
                self.read.reset_mock()
                self.read.side_effect = [mixed, clean]
                result = serper._fetch_team_page([card("Profile"), card("Profile", link=alias)],
                                                 JOHN["who"], lambda: False)
                self.assertEqual(result["status"], "unverified")
                self.assertFalse(result.get("email") or result.get("phone"))
                self.read.assert_called_once_with(PROFILE)

    def test_independent_clean_official_profile_can_resolve_mixed_profile(self):
        details = PROFILE + "details"
        self.read.side_effect = [
            f"<h1>John Anthony</h1><p>Los Angeles, CA</p><p>Jane Smith | Director</p><p>{EMAIL}</p>",
            f"<h1>John Anthony</h1><p>Los Angeles, CA</p><p>{EMAIL}</p>",
        ]
        items = [card("Profile"), card("Profile", link=PROFILE + "#contact"), card("Profile", link=details)]
        result = serper._fetch_team_page(items, JOHN["who"], lambda: False)
        self.assertEqual((result["status"], result.get("email"), result.get("url")), ("hit", EMAIL, details))
        self.assertEqual([call.args[0] for call in self.read.call_args_list], [PROFILE, details])

    def test_unrelated_mixed_card_cannot_erase_an_existing_conflict_between_emails(self):
        second = card("Los Angeles, CA. janthony@kidder.com", link="https://directory.example/anthony")
        mixed = card(f"Los Angeles, CA. Jane Smith Direct: {PHONE}", link="https://other.example/team")
        self.assert_conflict_in_both_orders(clean_card(), second)
        for items in permutations([clean_card(), second, mixed]):
            with self.subTest(order=[item["link"] for item in items]):
                result = serper._extract_from_organic(items, JOHN["who"])
                self.assertEqual(result["status"], "conflict")
                self.assertFalse(result.get("email") or result.get("phone"))
