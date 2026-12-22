"""Official broker lookup. No external requests, browser login, forms, or application DB."""
from concurrent.futures import ThreadPoolExecutor
import json
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import broker_directory as directory
from server.steps.contact_quality import has_direct_contact


LISTING = "https://www.cityfeet.com/cont/listing/example"
CARD = dict(agent="Avery Reed", brokerage="CBRE, Inc.", source="cityfeet", listing_url=LISTING,
            address="25 Main Street, Phoenix, AZ 85001")
URL = "https://www.cbre.com/people/avery-reed"
HTML = """<h1>Avery Reed</h1><h2>Senior Vice President</h2><p>Contact</p>
<a href="tel:+16025550101">+1 602 555 0101</a><a href="mailto:areed@cbre.com">Email</a>
<h2>Professional Experience</h2><h3>Associated Office</h3><p>Phoenix, AZ 85001</p>
<p>602 555 0199</p><footer><a href="mailto:office@cbre.com">Email</a></footer>"""


class InFlowPhoneTests(unittest.TestCase):
    def test_no_merging_across_company_license_or_email_conflict(self):
        from server.listing_quality import Evidence
        for field, other in [("brokerage", "Another Company"), ("broker_license", "01234568"),
                             ("email", "other@example.com"), ("agent", "Avery Reed（Another Company）")]:
            row = dict(CARD, phone="", email="avery@example.com", broker_license="01234567")
            detail = dict(row, phone="415-555-0123")
            detail[field] = other
            evidence = Evidence(row)
            evidence.merge_detail(detail)
            self.assertFalse(row["phone"])
            self.assertTrue(evidence.broker_context.get("identity_conflict"))

    def test_team_card_ends_before_next_person(self):
        url = "https://hlcre.com/our-team/"
        first = "<h3>Avery Reed</h3><div>Associate</div><div>DRE #: 01234567</div>"
        rest = ('<div>Office</div><div>Mobile</div><a href="tel:4155550123">(415) 555-0123</a>'
                '<div>Email</div><a>View Profile</a>')
        def parse(middle):
            return directory._licensed_team(first + middle + rest, url, "Avery Reed", "01234567")
        self.assertEqual(parse("")["phone"], "(415) 555-0123")
        for bad in ("<div>Bob Smith</div>", "<h3>Bob Smith</h3><p>DRE #: 12345678</p>"):
            self.assertFalse(parse(bad))
        for tag in ("div", "h3"):
            html = ("<div>DRE# 01234567</div><h2>Avery Reed</h2>"
                    f"<{tag}>Bob Smith</{tag}><p>Phone:</p><p>4155550123</p>")
            self.assertFalse(directory._licensed_team(html, "https://anderson-senn.com/team/",
                                                       "Avery Reed", "01234567"))


class PublicProfiles(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("external connection")))
        self.read = self.enterContext(patch.object(directory, "_read_public_profile", return_value=HTML))

    def lookup(self, **extra):
        return directory.lookup_broker(dict(CARD, **extra))

    def test_profile_header_and_address_not_office_switchboard(self):
        result = self.lookup()
        self.read.assert_called_once_with(URL)
        self.assertEqual(result["email"], "areed@cbre.com")
        self.assertEqual(result["phone"], "+1 602 555 0101")
        self.assertEqual(result["listing_url"], URL)
        self.assertEqual(self.lookup(brokerage="", source="cbre", listing_url="https://www.cbre.com/properties/1"),
                         result)

    def test_limited_resolvers_for_supported_firms(self):
        for company, profile in [
            ("JLL", "https://www.jll.com/en-us/people/bio-broker/avery.reed"),
            ("Newmark - Phoenix, Newmark", "https://www.nmrk.com/people/avery-reed"),
            ("Colliers", "https://www.colliers.com/en/experts/avery-reed"),
            ("Cushman & Wakefield", "https://www.cushmanwakefield.com/en/united-states/people/avery-reed"),
        ]:
            self.read.return_value = "<h1>Avery Reed</h1><div>Phoenix | United States</div><p>P: 602.555.0101</p>"
            result = self.lookup(agent=f"Avery Reed, SIOR（{company}）", brokerage="")
            self.assertEqual(result["listing_url"], profile)
            self.assertEqual(result["phone"], "602.555.0101")

    def test_structured_person_requires_exact_company_name_and_city(self):
        person = {"@type": "Person", "name": "Avery Reed", "worksFor": {"name": "CBRE"},
                  "address": {"addressLocality": "Phoenix", "addressRegion": "AZ"},
                  "telephone": "(602) 555-0102", "email": "a.reed@cbre.com"}
        for patch_, accepted in [({}, True), ({"worksFor": "JLL"}, False), ({"name": "Ashley Reed"}, False),
                                 ({"address": {"addressLocality": "Phoenix", "addressRegion": "OR"}}, False)]:
            self.read.return_value = '<script type="application/ld+json">' + json.dumps(
                dict(person, **patch_)) + "</script>"
            self.assertEqual(bool(self.lookup()), accepted)
        self.read.return_value = '<script type="application/ld+json">' + json.dumps([person, person]) + "</script>"
        self.assertFalse(self.lookup())

    def test_levrose_directory_isolates_one_card(self):
        self.read.return_value = """<title>Commercial Real Estate Experts in Arizona | LevRose Team</title>
        <div>Avery Reed</div><div>480.555.0111</div><a>areed@levrose.com</a><a>Bio</a>
        <div>Other Person</div><div>480.555.0133</div><a>other@levrose.com</a><a>Bio</a>"""
        result = self.lookup(brokerage="LevRose Real Estate")
        self.assertEqual(result["phone"], "480.555.0111")
        self.assertEqual(result["email"], "areed@levrose.com")
        self.assertFalse(self.lookup(brokerage="LevRose", address="10 Main St, Portland, OR"))
        self.read.return_value = self.read.return_value.replace("Other Person", "Avery Reed")
        self.assertFalse(self.lookup(brokerage="LevRose"))

    def test_kidder_verifies_visible_card_before_preferring_cell(self):
        url = "https://kidder.com/professionals/reed-avery/"
        person = {"@type": "Person", "name": "Avery Reed", "worksFor": {"name": "Kidder Mathews"},
                  "url": url, "telephone": "602.555.0123", "email": "avery.reed@kidder.com"}
        html = ('<script type="application/ld+json">' + json.dumps(person) + '</script>'
                '<p>Phoenix, AZ</p><h1>Avery Reed</h1><p>Executive Vice President</p><div>Contact</div>'
                '<span>T</span><a href="tel:6025550123">602.555.0123</a>'
                '<span>C</span><a href="tel:6025550111">602.555.0111</a>'
                '<a href="mailto:avery.reed@kidder.com">avery.reed@kidder.com</a>'
                '<div>25 Main St</div><div>Suite 100</div><div>Phoenix, AZ 85001</div>')
        self.read.return_value = html
        result = self.lookup(brokerage="Kidder Mathews")
        self.read.assert_called_once_with(url)
        self.assertEqual((result["phone"], result["email"]), ("602.555.0111", person["email"]))
        self.assertFalse(self.lookup(brokerage="Kidder Mathews", broker_url=url.replace("reed-avery", "carder-dave")))
        for location in ({"addressLocality": "Portland", "addressRegion": "OR"},
                         {"addressRegion": "OR"}, {"addressLocality": "Tucson"}):
            self.read.return_value = html.replace(json.dumps(person), json.dumps(dict(person, address=location)))
            self.assertFalse(self.lookup(brokerage="Kidder Mathews"))
        for wrong in (html.replace("Phoenix, AZ 85001", "Phoenix, OR 85001"),
                      html.replace("reed-avery", "carder-dave"),
                      html.replace("tel:6025550111", "tel:6025550112"),
                      html.replace("602.555.0123", "602.555.0124", 1),
                      html.replace("<h1>Avery", "<h1>Alex"),
                      html.replace("avery.reed@kidder.com", "avery.reed@example.com"),
                      html.replace("Kidder Mathews", "Newmark"),
                      html.replace("kidder.com/professionals", "kidder.com.other.com/professionals")):
            self.read.return_value = wrong
            self.assertFalse(self.lookup(brokerage="Kidder Mathews"))

    def test_duplicate_cushman_heading_needs_one_verified_contact_panel(self):
        person = {"@type": "Person", "name": "Avery Reed", "telephone": "+1 (602) 5550101",
                  "worksFor": {"@id": "https://www.cushmanwakefield.com/en/#organization"},
                  "address": {"addressLocality": "Phoenix", "addressRegion": "AZ"}}
        html = ('<script type="application/ld+json">' + json.dumps(person) + '</script>'
                '<h1>Avery Reed</h1><p>Local Office:</p><p>Phoenix, AZ 85001</p>'
                '<p>Office:</p><a href="tel:+1 (602) 5550101">+1 (602) 5550101</a>'
                '<p>Mobile:</p><a href="tel:+1 (602) 5550102">+1 (602) 5550102</a>'
                '<p>Download VCard</p><h1>Avery Reed</h1><h2>About</h2>')
        self.read.return_value = html
        self.assertEqual(self.lookup(brokerage="Cushman & Wakefield")["phone"], "+1 (602) 5550102")
        for invalid in (html.replace("www.cushmanwakefield.com", "other.example.com"),
                        html.replace("tel:+1 (602) 5550102", "tel:+1 (602) 5550199"),
                        html.replace("5550101", "5550123", 1),
                        html.replace("Phoenix, AZ", "Tucson, AZ"),
                        html.replace("<h2>About", "<p>Mobile:</p><h2>About"),
                        html.replace("<h1>Avery Reed", "<h1>Other Person", 1)):
            self.read.return_value = invalid
            self.assertFalse(self.lookup(brokerage="Cushman & Wakefield"))

    def test_never_expand_nickname_even_if_email_contains_it(self):
        self.read.return_value = ("<h1>Steven Example, SIOR, CCIM</h1><p>Phoenix | United States</p>"
                                  "<p>+1 602 555 0199</p><a href='mailto:steve.example@jll.com'>Email</a>")
        self.assertFalse(self.lookup(agent="Steve Example, SIOR, CCIM", brokerage="JLL"))
        self.read.return_value = self.read.return_value.replace("steve.example", "steven.example")
        self.assertTrue(self.lookup(agent="Steven Example", brokerage="JLL"))

    def test_plain_div_second_person_and_shared_names_are_not_evidence(self):
        for fragment in (
            '<div>Team Member</div><div>John Doe</div><a href="mailto:john.doe@cbre.com">Email</a>',
            '<div>John Smith</div><a href="tel:6025550100">Call</a>',
            '<a href="mailto:john.doe@cbre.com">Email</a>',
            '<a href="mailto:jane.smith@cbre.com">Email</a>',
            '<p>Phoenix Office</p><p>Main office line</p><a href="tel:6025550100">Call</a>',
            '<div>Main line</div><div>602 555 0101</div>',
        ):
            self.read.return_value = "<h1>Jane Doe</h1><p>Phoenix, AZ</p>" + fragment
            self.assertFalse(self.lookup(agent="Jane Doe"), fragment)

    def test_ambiguous_body_hidden_fields_and_contact_areas(self):
        for html in (HTML + HTML, HTML.replace("Phoenix, AZ", "Phoenix, OR"),
                     HTML.replace("Phoenix", "Tucson"), HTML.replace("Avery", "Alex"),
                     HTML.replace("<p>Contact", "<h2>Bob Smith</h2><p>Contact"),
                     "<h1>Avery Reed</h1><p>Phoenix, AZ</p><div hidden>602 555 0101</div>"
                     "<div>contact@cbre.com</div><footer>602 555 0102</footer>",
                     "<h1>Avery Reed</h1><p>Phoenix, AZ</p><div>jill@other.com</div>",
                     "<h1>Avery Reed</h1><p>Phoenix, AZ</p><h2>Meet our team</h2><p>602 555 0102</p>"):
            self.read.return_value = html
            self.assertFalse(self.lookup())

    def test_never_request_arbitrary_or_mismatched_hosts(self):
        for link in [URL + "?next=https://127.0.0.1", URL + "/../secret", URL + "%2f",
                     URL.replace("www.", "127.0.0.1@www."), URL.replace(".com", ".com:8443"),
                     URL.replace(".com", ".com.evil.org"), URL.replace("https", "http"),
                     URL.replace("cbre", "nmrk"), URL.replace("cbre.com", "localhost"),
                     URL.replace("people", "user"), "https://[broken", "https://10.0.0.1/people/a-b"]:
            self.assertFalse(self.lookup(broker_url=link), link)
        self.assertFalse(self.lookup(brokerage=""))
        self.assertFalse(self.lookup(agent="Avery Reed（Newmark）"))
        self.assertFalse(self.lookup(agent="ABC Group"))
        self.assertFalse(self.lookup(address="25 Main Street"))
        self.read.assert_not_called()

    def test_single_original_link_and_no_cross_page_redirect(self):
        page = Mock(url=LISTING)
        page.evaluate.return_value = [["Avery Reed", URL], ["Other Person", URL + "-2"]]
        self.assertEqual(directory.extract_broker_url(page, "Avery Reed", LISTING), URL)
        self.assertEqual(self.lookup(brokerage="", broker_url=URL)["email"], "areed@cbre.com")
        page.evaluate.return_value.append(["Avery Reed", URL + "-3"])
        self.assertEqual(directory.extract_broker_url(page, "Avery Reed", LISTING), "")
        page.url += "-redirect"
        self.assertEqual(directory.extract_broker_url(page, "Avery Reed", LISTING), "")

    def test_reuse_is_task_scoped_and_failures_are_bounded(self):
        cache = directory.BrokerCache(limit=1)
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(lambda _: directory.lookup_broker(CARD, cache=cache), range(10)))
        self.read.assert_called_once_with(URL)
        self.assertTrue(all(results))
        self.assertFalse(directory.lookup_broker(dict(CARD, agent="Ashley Reed"), cache=cache))
        self.read.side_effect = TimeoutError()
        second = directory.BrokerCache()
        for _ in range(2):
            self.assertFalse(directory.lookup_broker(CARD, cache=second))
        self.assertEqual(self.read.call_count, 2)

    def test_company_context_and_different_person(self):
        for source, lines in [
            ("loopnet", "Leasing Team\nCBRE\nPower Broker\nAvery Reed, Advisor\nCall Avery Reed"),
            ("cityfeet", "Avery Reed\n(602) 555-0177\nCBRE\nFirst Name"),
            ("cityfeet", "Avery Reed\nCall\nCBRE\nFirst Name"),
            ("commercialsearch", "Contacts\nAvery Reed\nCBRE\nContact Broker")]:
            self.assertEqual(directory.extract_brokerage(lines, "Avery Reed", source), "CBRE")
            self.assertEqual(directory.extract_brokerage(lines, "Ashley Reed", source), "")

    def test_direct_contact_requires_named_person_and_valid_channel(self):
        for phone in ("888-273-0423", "tel:+18882730423", "1 (888) 273-0423 ext. 99"):
            self.assertFalse(has_direct_contact("Jane Doe", phone, ""))
        for name in ["", "123", "Contact Agent", "ABC Group", "CBRE, Inc.", "Team Phoenix",
                     "A*** Reed", "Property Manager", "Commercial Real Estate", "Unknown Broker"]:
            self.assertFalse(has_direct_contact(name, "602 555 0199", "avery@example.org"))
        for email in ["a***@example.org", "info@cbre.com", "leasing@jll.com", "support@a.com", "sales@a.com"]:
            self.assertFalse(has_direct_contact("Avery Reed", "XXX-XXX-0123", email))
        self.assertTrue(has_direct_contact("Avery Reed（CBRE）", "", "areed@cbre.com"))
        self.assertTrue(has_direct_contact("Avery Reed", "602 555 0101", "info@cbre.com"))

    def test_direct_only_rejects_company_names_and_job_titles(self):
        for name in ("ABC Holdings", "Acme Capital", "Property Services", "Building Manager",
                     "Regional Director", "Executive Assistant", "Tenant Coordinator", "Vice President",
                     "Example Enterprises", "ABC L.L.C.", "Green & Brown", "Reception Desk",
                     "Project Supervisor", "Senior Advisor", "Marketing Department", "Operations Specialist"):
            with self.subTest(name=name):
                self.assertFalse(has_direct_contact(name, "602 555 0101", "personal@example.org"))
                self.assertFalse(self.lookup(agent=name))
        self.read.assert_not_called()
        for name in ("Sam Greene（ABC Holdings）", "Avery O’Connor (Acme Capital)", "Lisa Reed, SIOR, CCIM"):
            self.assertTrue(has_direct_contact(name, "602 555 0101", ""))
