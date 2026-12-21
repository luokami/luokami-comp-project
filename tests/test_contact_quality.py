"""离线联系人、跨平台房号匹配及公开主页测试。"""
import json
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import contact_quality as cq, crexi, cross_lookup as cross


ADDRESS = "123 North Main Street, Birmingham, AL 35203"
LISTING = "https://www.crexi.com/lease/properties/123/test"
PROFILE = "https://www.crexi.com/profile/avery-reed"
AGENT = "Avery Reed（Example Realty）"
CARD = dict(source="crexi", listing_url=LISTING, agent=AGENT, profile_url=PROFILE, profile_agent="Avery Reed")
PERSON = {"@type": "Person", "name": "Avery Reed", "telephone": "(205) 555-0101",
          "email": "avery@example.org", "worksFor": {"name": "Example Realty"}}


class ContactTests(unittest.TestCase):
    def test_validate_formats_without_guessing_missing_digits(self):
        card = dict(phone="tel:+1-205-555-0101;ext=330", email="mailto:a%2Bb@cbre.com?subject=test")
        cross.sanitize_contact(card)
        self.assertEqual(card, dict(phone="+1-205-555-0101;ext=330", email="a+b@cbre.com"))
        for bad in ("请联系该官网工作人员", "205-555-XXXX", "205-155-0101", "5550101", "205-555-0101 / 205-555-0102",
                    "2222222222", "0112223333", "205-555-0101 or 123"):
            card = {"phone": bad}
            cross.sanitize_contact(card)
            self.assertFalse(card["phone"], bad)
        for bad in ("xxx@example.org", "a@.example.org", "a..b@example.org", "sales@www.crexi.com",
                    "noreply@example.org", "a@-example.org", "a@example.org; b@example.org", "a@b.c"):
            card = {"email": bad}
            cross.sanitize_contact(card)
            self.assertFalse(card["email"], bad)

    def test_anonymous_requires_verified_overlap(self):
        other = dict(agent=AGENT, phone="205-555-0101", email="avery@example.org")
        self.assertFalse(cross.merge_contact({}, other, cross_source=True))
        target = dict(phone="+1 (205) 555-0101")
        self.assertTrue(cross.merge_contact(target, other, cross_source=True))
        self.assertEqual(target["phone"], "+1 (205) 555-0101")
        self.assertEqual(target["agent"], AGENT)
        self.assertFalse(cross.merge_contact(dict(agent=AGENT), dict(other, agent="Avery Reed (Other)")))

    def test_no_false_matches_after_squashing_spaces(self):
        target = dict(agent="Ann Abel")
        self.assertFalse(cross.merge_contact(target, dict(agent="Anna Bel", phone="205-555-0101")))
        for name in ("Avery", "Example Realty", "Example Company LLC"):
            self.assertFalse(cross.merge_contact(dict(agent=name), dict(agent=name, phone="205-555-0101"),
                                                 cross_source=True))

    def test_archived_unit_and_ambiguous_suite(self):
        current = dict(agent=AGENT, address=ADDRESS, quality={"unit": "101"})
        other = dict(agent=AGENT, address=ADDRESS, phone="205-555-0101")
        for unit in ("102", "Suite 101 & 102"):
            self.assertFalse(cross.merge_contact(current, dict(other, quality={"unit": unit}), cross_source=True))
        self.assertTrue(cross.merge_contact(current, dict(other, quality={"unit": "101"}), cross_source=True))

    def test_no_placeholder_or_malformed_data(self):
        target = dict(agent=AGENT, phone="请联系该官网工作人员")
        self.assertTrue(cross.merge_contact(target, dict(agent=AGENT, phone="205-555-0101", email="masked")))
        self.assertEqual(target["phone"], "205-555-0101")
        self.assertNotIn("email", target)

    def test_wrong_suite_street_city_zip_or_no_identity(self):
        hit = dict(address=ADDRESS, agent=AGENT, phone="205-555-0101", listing_url=LISTING)
        with patch.object(crexi, "lookup_suites_by_address") as lookup, patch.object(crexi, "fetch_broker_info") as detail:
            for address in (ADDRESS, "", ADDRESS.replace("Street", "Street Ste 12A"),
                            ADDRESS.replace("North", "South"), ADDRESS.replace("35203", "35243"),
                            ADDRESS.replace("Birmingham", "Denver")):
                lookup.return_value = dict(hit, address=address)
                self.assertEqual(cross.lookup_contact(ADDRESS, suite_name="Ste 12"), {})
            detail.assert_not_called()
            lookup.return_value = dict(hit, spaces=[dict(name="Suite 12")])
            detail.return_value = dict(address=ADDRESS, agent=AGENT, spaces=[dict(name="Suite 12B")],
                                       email="not-this-suite@example.org")
            result = cross.lookup_contact(ADDRESS, suite_name="12")
            self.assertEqual(result["phone"], hit["phone"])
            self.assertNotIn("email", result)
            self.assertEqual(result["listing_url"], LISTING)

    def test_suite_on_both_addresses(self):
        address = ADDRESS.replace("Street", "St Ste 110")
        hit = dict(address=ADDRESS.replace("Street", "Street Suite 110"), agent=AGENT, email="avery@example.org")
        with patch.object(crexi, "lookup_suites_by_address", return_value=hit):
            self.assertEqual(cross.lookup_contact(address)["email"], hit["email"])
            self.assertEqual(cross.lookup_contact(address, suite_name="Suite 112"), {})
            self.assertEqual(cross.lookup_contact(ADDRESS), {})


class ProfileTests(unittest.TestCase):
    def test_private_profile_does_not_block_public_listings_but_rate_limit_propagates(self):
        with patch.object(cq.httpx, "stream") as request:
            response = request.return_value.__enter__.return_value
            response.status_code = 401
            self.assertEqual(cross.lookup_profile(CARD), {})
            response.status_code = 429
            real = cq.httpx.Response(429, request=cq.httpx.Request("GET", PROFILE),
                                     headers={"Retry-After": "74"})
            response.raise_for_status.side_effect = real.raise_for_status
            result = cross.lookup_profile(CARD)
            self.assertEqual((result["http_status"], result["retry_after"]), (429, "74"))

    def test_accept_unique_named_profile_on_same_listing(self):
        page = Mock(url=LISTING)
        page.evaluate.return_value = [["Sam Reed", PROFILE + "-other"], ["Avery Reed", PROFILE + "?token=dummy"]]
        self.assertEqual(cq.extract_profile_url(page, AGENT, LISTING), PROFILE)
        page.evaluate.return_value.append(["Avery Reed", PROFILE + "-2"])
        self.assertEqual(cq.extract_profile_url(page, AGENT, LISTING), "")
        page.url += "-other"
        page.evaluate.return_value = [["Avery Reed", PROFILE]]
        self.assertEqual(cq.extract_profile_url(page, AGENT, LISTING), "")
        self.assertEqual(cq.extract_profile_url(Mock(), AGENT, LISTING), "")

    def test_only_allowed_urls_and_matching_agent(self):
        with patch.object(cq.httpx, "stream") as request:
            for url in ("https://www.crexi.com@example.org/profile/user", "http://www.crexi.com/profile/user",
                        "https://www.crexi.com:444/profile/user", "https://www.crexi.com.evil.com/profile/user",
                        "https://www.crexi.com/logout", "https://www.crexi.com/profile/../logout",
                        "https://www.cbre.com/people/agent", "https://localhost/profile/agent", "", "https://["):
                self.assertEqual(cross.lookup_profile(dict(CARD, profile_url=url)), {})
            self.assertEqual(cross.lookup_profile(dict(CARD, profile_agent="Sam Reed")), {})
            self.assertEqual(cross.lookup_profile(dict(CARD, phone="205-555-0101", email="avery@example.org")), {})
            request.assert_not_called()

    def test_one_public_request_only_accepts_named_person(self):
        data = {"@type": "ProfilePage", "mainEntity": PERSON}
        content = ('<footer><a href="tel:9999999999">Help</a></footer>'
                   '<script type="application/ld+json">' + json.dumps(data) + '</script>')
        with patch.object(cq.httpx, "stream") as request:
            response = request.return_value.__enter__.return_value
            response.status_code = 200
            response.headers = {"content-type": "text/html"}
            response.iter_raw.return_value = [content.encode()]
            result = cross.lookup_profile(CARD)
            request.assert_called_once()
            self.assertFalse(request.call_args.kwargs["follow_redirects"])
            self.assertEqual(result["listing_url"], PROFILE)
            self.assertEqual(result["phone"], PERSON["telephone"])
            self.assertEqual(result["email"], PERSON["email"])

    def test_reject_ambiguous_profiles_or_different_company(self):
        with patch.object(cq, "_read_public_profile") as read:
            for obj in (dict(PERSON, worksFor="Other"), {"@graph": [PERSON, PERSON]},
                        dict(PERSON, name="Sam Reed"), dict(PERSON, **{"@type": "Organization"})):
                read.return_value = '<script type="application/ld+json">' + json.dumps(obj) + '</script>'
                self.assertEqual(cross.lookup_profile(CARD), {})
            read.side_effect = cq.httpx.ReadTimeout("offline")
            self.assertEqual(cross.lookup_profile(CARD), {})

    def test_reject_redirects_oversize_and_non_html(self):
        with patch.object(cq.httpx, "stream") as request:
            response = request.return_value.__enter__.return_value
            response.status_code = 302
            self.assertEqual(cross.lookup_profile(CARD), {})
            response.status_code = 200
            response.headers = {"content-type": "application/octet-stream"}
            self.assertEqual(cross.lookup_profile(CARD), {})
            response.iter_raw.assert_not_called()
            response.headers = {"content-type": "text/html"}
            response.iter_raw.return_value = [b"A" * 2_000_001]
            self.assertEqual(cross.lookup_profile(CARD), {})
