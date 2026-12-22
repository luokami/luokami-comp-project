"""地方分会目录测试使用匿名化公开表单样例。"""
import unittest
from unittest.mock import patch

import tests
from server.steps import ccim_chapters as ccim


DOMAIN = "easttennesseeccim.com"
URL = "https://easttennesseeccim.com/directory.php"
ROW = dict(count=1, headers=["member name", "company", "contact info"],
           name="Taylor Reed, CCIM", person="Taylor Reed, CCIM\nPrincipal",
           place="Example Realty\n100 Main St\nKnoxville, TN 37919",
           contact="(865) 555-0146\nE-mail", emails=["taylor.reed@example.org"])


class ChapterLookup(unittest.TestCase):
    def setUp(self):
        self.open = self.enterContext(patch.object(ccim.association_access, "page"))
        self.pg = self.open.return_value.__enter__.return_value
        self.pg.url = URL
        self.pg.goto.return_value.status = 200
        self.form = self.pg.locator.return_value
        self.form.count.return_value = self.form.locator.return_value.count.return_value = 1
        self.response = self.pg.expect_navigation.return_value.__enter__.return_value.value
        self.response.status = 200
        self.pg.evaluate.return_value = ROW

    def lookup(self):
        return ccim.lookup("Taylor Reed", "Knoxville", "TN")

    def test_specific_query_returns_only_one_contact(self):
        actual = self.lookup()
        self.assertEqual(actual, {"status": "ok", "cards": [dict(name="Taylor Reed",
                         company="Example Realty", city="Knoxville", state="TN",
                     phone="(865) 555-0146", email="taylor.reed@example.org", url=URL, personal_phone=False)]})
        self.assertEqual(self.pg.goto.call_args.args[0], URL)
        self.form.locator.return_value.fill.assert_called_once_with("Taylor Reed", timeout=2000)
        self.pg.evaluate.assert_called_once_with(ccim._RESULT, "Taylor Reed")

    def test_different_layouts_keep_company_and_city_separate(self):
        data = dict(ROW, headers=["member name", "address", "contact info"],
                    person="Taylor Reed, CCIM\nExample Co.\nPresident",
                    place="100 Campus Drive\nSan Diego, CA 92000")
        card, = ccim._parse(data, "Taylor Reed", "ccimsandiego.com")["cards"]
        self.assertEqual((card["company"], card["city"], card["state"]), ("Example Co.", "San Diego", "CA"))
        data.update(place="Example LLC\n100 Campus Drive\nTucson, AZ 85701")
        card, = ccim._parse(data, "Taylor Reed", "southernazccimchapter.com")["cards"]
        self.assertEqual((card["company"], card["city"]), ("Example LLC", "Tucson"))

    def test_ambiguous_or_malformed_row_never_accepted(self):
        for changes in (dict(count=2), dict(name="Taylor B Reed"), dict(place="Example\nTN"),
                        dict(place="Example\nKnoxville, TN\nJackson, TN"),
                        dict(contact="865-555-0146\n865-555-0147"),
                        dict(emails=["taylor.reed@example.org", "other@example.org"]),
                        dict(emails=["taylor.reed@example.org?cc=a@example.org"])):
            with self.subTest(changes=changes):
                self.assertEqual(ccim._parse(dict(ROW, **changes), "Taylor Reed", DOMAIN),
                                 {"status": "ambiguous", "cards": []})
        self.assertEqual(ccim._parse({}, "Taylor Reed", DOMAIN)["status"], "unavailable")
        self.assertEqual(ccim._parse({"count": 0}, "Taylor Reed", DOMAIN)["status"], "miss")

    def test_restricted_and_redirected_pages_do_not_submit(self):
        for status, url in [(403, URL), (429, URL), (200, "https://example.org/directory.php")]:
            self.pg.goto.return_value.status = status
            self.pg.url = url
            self.assertEqual(self.lookup()["status"], "unavailable")
        self.form.evaluate.assert_not_called()

    def test_failed_submission_does_not_use_default_directory(self):
        self.response.status = 403
        self.assertEqual(self.lookup()["status"], "unavailable")
        self.pg.evaluate.assert_not_called()

    def test_no_name_or_chapter_means_no_request(self):
        for name, city, state in [("Taylor Reed", "Nashville", "TN"), ("Taylor Reed", "Phoenix", "AZ"),
                                  ("Broker", "Knoxville", "TN"), ("Taylor Reed", "", "FL")]:
            self.assertEqual(ccim.lookup(name, city, state)["status"], "unsupported")
        self.open.assert_not_called()
