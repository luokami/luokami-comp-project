"""CommercialCafe / CommercialSearch 在同一张名片内确认经纪人及公司。"""
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import commercialcafe as cafe, commercialsearch as search


class CommercialContacts(unittest.TestCase):
    def fetch(self, site, action, cards):
        host = site.__name__.split(".")[-1]
        url = f"https://www.{host}.com/commercial-property/us/ca/monrovia/105-w-lemon-ave-1/"
        page = Mock(url=url)
        page.title.return_value = "105 West Lemon Avenue"
        page.evaluate.return_value = {
            "body": "105 W Lemon Ave, Monrovia, CA 91016\nFor Lease\n$29.40/SF/YR\nContacts\n"
                    f"Avery Reed\nCIBA Commercial Real Estate\n{action}\n"
                    f"Taylor West\nOther Realty\n{action}\nLocation",
            "contacts": cards}
        with patch.object(cafe.browser, "new_page_in", return_value=page), \
                patch.object(cafe.browser, "goto_retry", return_value=Mock(status=200)), \
                patch.object(cafe.browser, "safe_close"), patch.object(cafe, "_property_images", return_value=[]):
            return site.fetch_broker_info(url)

    def test_call_belongs_only_to_named_card(self):
        for site, action in ((cafe, "Contact"), (search, "Contact Broker")):
            with self.subTest(site=site.__name__):
                other = {"name": "Taylor West", "links": ["tel:626-555-0120"]}
                match = {"name": "Avery Reed", "text": f"Avery Reed\nCIBA Commercial Real Estate\n{action}",
                         "links": ["tel:626-555-0121"]}
                info = self.fetch(site, action, [other])
                self.assertEqual(info["brokerage"], "CIBA Commercial Real Estate")
                self.assertFalse(info["phone"])
                self.assertEqual(self.fetch(site, action, [other, match])["phone"], "626-555-0121")
                extra = dict(match, text="Avery Reed\nSecond Realty")
                info = self.fetch(site, action, [match, extra])
                self.assertTrue(info["identity_conflict"])
                self.assertFalse(info.get("brokerage") or info["phone"])
