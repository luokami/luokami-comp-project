"""Offline regressions for reviewed card boundaries and the paid fallback entry point."""
import unittest
from unittest.mock import patch

import tests
import run
from server import config, email_enrich as mail
from server.steps import serper_enrich as serper
from tests.test_serper_safety import CARD, EMAIL, PHONE, TITLE, URL, WHO, organic


class SerperBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline only")))

    def test_following_address_cannot_hide_lowercase_person_boundary(self):
        for name in ("jane smith", "JANE SMITH", "Jane Smith"):
            with self.subTest(name=name):
                html = CARD + f"<p>{name}</p><p>Springfield, MO</p><p>Direct: {PHONE}</p>"
                self.assertIn(serper._parse_team_html(html, URL, WHO)["status"], {"miss", "conflict"})

    def test_cross_city_personal_phone_handles_full_state_and_zip(self):
        who = dict(WHO, phone="4175550111")
        for city in ("Kansas City, Missouri", "Kansas City MO 64106", "Kansas City, MO"):
            with self.subTest(city=city):
                html = f"<h1>David Havens</h1><p>{city}</p><p>{EMAIL}</p><p>Direct: {PHONE}</p>"
                self.assertEqual(serper._parse_team_html(html, URL, who)["status"], "hit")
                result = serper._extract_from_organic(organic(f"{city}. {EMAIL} Direct: {PHONE}"), who)
                self.assertEqual(result["status"], "hit")

    def test_unsupported_extension_never_silently_matches_main_number(self):
        # EXT # is a valid extension spelling; the original main line alone is not the same contact.
        result = serper._extract_from_organic(
            organic(f"Springfield, MO. {EMAIL} Direct: {PHONE} EXT #44"),
            dict(WHO, phone="4175550111"),
        )
        self.assertEqual(result["status"], "conflict")

    def test_endpoint_forwards_explicit_fallback_and_defaults_off(self):
        row = dict(id=1, agent=TITLE, email="", conclusion="通过")
        with patch.object(config, "EMAIL_ENRICH_ENABLED", True), \
                patch.object(run.store, "list_records", return_value=[row]), \
                patch.object(run.proxy_runtime, "check_once", return_value=True), \
                patch.object(mail, "enrich_record", return_value={"status": "miss"}) as enrich:
            run.api_email_enrich({"dry_run": False})
            self.assertIs(enrich.call_args.kwargs["allow_paid_fallback"], False)
            run.api_email_enrich({"dry_run": False, "allow_paid_fallback": True})
            self.assertIs(enrich.call_args.kwargs["allow_paid_fallback"], True)

    def test_endpoint_rejects_truthy_non_boolean_fallback(self):
        with patch.object(mail, "enrich_record") as enrich:
            for value in ("false", 1, [], None):
                with self.subTest(value=value), self.assertRaises(run.HTTPException) as error:
                    run.api_email_enrich({"allow_paid_fallback": value})
                self.assertEqual(error.exception.status_code, 400)
            enrich.assert_not_called()
