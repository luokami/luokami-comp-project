"""使用虚构名片验证跨城市、同名和执照约束；不发网络请求。"""
import unittest
from unittest.mock import patch

from server.steps import lee_associates as lee
from server.steps.broker_directory import BrokerCache, lookup_broker

CAND = dict(agent="Taylor Reed（Lee & Associates - Pasadena）", broker_license="CA 01234567",
            address="120 Main St, Downey CA 90240-3805", source="crexi")
TEAM = ["Team - Lee & Associates Pasadena", "MEET OUR TEAM", "TAYLOR REED", "Principal",
        "(626) 555-0111", "Visit Broker Website"]
PROFILE = ["Taylor Reed - Lee & Associates Pasadena", "Taylor Reed, Principal",
           "626.555.0111", "[email protected]", "License ID 01234567"]


def html(lines):
    return "".join(f"<div>{s}</div>" for s in lines)


class LeeAssociatesTests(unittest.TestCase):
    def setUp(self):
        self.read = self.enterContext(patch.object(lee, "_stream_profile"))

    def test_match_by_office_not_listing_city_and_cache(self):
        self.read.side_effect = [html(TEAM), html(PROFILE)]
        cache = BrokerCache()
        for _ in range(2):
            found = lee.lookup(CAND, cache)
            self.assertEqual(found["phone"], TEAM[4])
            self.assertEqual(found["email"], "")
            self.assertEqual(found["listing_url"], "https://www.lee-associates.com/pasadena/taylor-reed/")
        self.assertEqual(self.read.call_count, 2)
        self.assertFalse(lee.lookup(dict(CAND, broker_license="CA 01234568"), cache))

    def test_uncertain_identity_avoids_network(self):
        for change in (dict(company="JLL"), dict(brokerage="Lee & Associates - Irvine"),
                       dict(agent="Taylor Reed（Lee & Associates）"), dict(agent="Taylor Reed（Lee & Associates - Ontario）"),
                       dict(state="NV"), dict(address="21 Lake St, Reno NV 89501"),
                       dict(identity_conflict=True), dict(broker_license="TX 01234567"),
                       dict(phone="6265550111"), dict(agent="Taylor../Reed（Lee & Associates - Pasadena）")):
            self.assertFalse(lee.lookup(dict(CAND, **change), None))
        self.read.assert_not_called()

    def test_directory_dispatch_with_crexi_brokerage_and_license(self):
        self.read.side_effect = [html(TEAM), html(PROFILE)]
        row = dict(CAND, broker_license="01234567", brokerage="Lee & Associates - Pasadena")
        self.assertEqual(lookup_broker(row, cache=BrokerCache())["phone"], TEAM[4])

    def test_duplicate_name_shared_phone_wrong_office_or_person_rejected(self):
        for team, profile in ((TEAM + TEAM[2:], PROFILE), (TEAM + ["(626) 555-0111"], PROFILE),
                              (TEAM, PROFILE[:2] + ["626.555.0122"] + PROFILE[3:]),
                              (TEAM, [PROFILE[0], "Riley Reid, Principal"] + PROFILE[2:]),
                              (["Team - Lee & Associates Irvine"] + TEAM[1:], PROFILE),
                              (TEAM, PROFILE[:-1]), ([], PROFILE)):
            self.read.side_effect = [html(team), html(profile)]
            self.assertFalse(lee.lookup(CAND, None))

    def test_irvine_ignores_main_number_and_cross_checks_visible_and_tel_links(self):
        common = ["tel:+1.949.555.0100", "949.555.0100", "Taylor Reed", "President"]
        phone = ["tel:+1.949.555.0123", "949.555.0123", "treed(at)leeirvine(dotted)com"]
        team = ["Our Team - Lee & Associates Irvine Inc. - Irvine"] + common + phone + ["Read More"]
        profile = ["Taylor Reed - Lee & Associates Irvine Inc. - Irvine"] + common + [
            "|", "License #:", "01234567"] + phone
        self.read.side_effect = [html(team), html(profile)]
        cand = dict(CAND, agent="Taylor Reed", brokerage="Lee & Associates - Irvine")
        self.assertEqual(lee.lookup(cand, None)["phone"], "949.555.0123")
        self.read.side_effect = [html(team), html(profile).replace("tel:+1.949.555.0123", "tel:+1.949.555.0100")]
        self.assertFalse(lee.lookup(cand, None))
