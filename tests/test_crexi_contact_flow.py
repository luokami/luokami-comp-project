"""Crexi 搜索与挂牌正常流程的名片归属回放，姓名号码均为测试值。"""
import unittest

from server.steps import crexi


URL = "https://www.crexi.com/lease/properties/123/test"
HEADER = "Listing Contacts\n100 Main St, Downey, CA 90240 For Lease\nListed by Example Realty\nListing Contacts\n"
CARD = "Taylor Reed\nPRO\nLIC:\n01234567\n•••-•••-1234\n••••@••••••.com\nExample Realty\nView Profile\n"


class CrexiCards(unittest.TestCase):
    def test_masked_card_keeps_identity_not_support_telephone(self):
        body = HEADER + CARD + CARD.replace("Taylor Reed", "Dana West").replace("01234567", "CA 07654321")
        info = crexi.parse_detail_text(body + "Similar Properties\n888.273.0423", URL,
                                       dom={"brokers": [{"name": "Taylor Reed"}, {"name": "Dana West"}]})
        self.assertEqual((info["agent"], info["brokerage"], info["broker_license"]),
                         ("Taylor Reed（Example Realty）", "Example Realty", "01234567"))
        self.assertFalse(info["phone"] or info["email"])
        self.assertTrue(info["contact_hidden"])

    def test_no_cross_license_on_same_name_or_different_person(self):
        info = crexi.parse_detail_text(HEADER + CARD + CARD.replace("01234567", "07654321"), URL)
        self.assertTrue(info["identity_conflict"])
        self.assertFalse(info.get("broker_license") or info["phone"])
        info = crexi.parse_detail_text(HEADER + CARD, URL, dom={"brokers": [{"name": "Other Person"}]})
        self.assertFalse(info.get("broker_license"))

    def test_direct_after_license_and_ten_digit_license_not_phone(self):
        direct = CARD.replace("•••-•••-1234", "602-555-0100")
        for identifier in ("01234567", "AR SA00094197"):
            info = crexi.parse_detail_text(HEADER + direct.replace("01234567", identifier), URL)
            self.assertEqual((info["phone"], info["broker_license"]), ("602-555-0100", identifier))
        info = crexi.parse_detail_text(HEADER + CARD.replace("01234567", "6025550101"), URL)
        self.assertFalse(info.get("broker_license") or info["phone"])

    def test_list_carries_only_chosen_brokerage(self):
        person = crexi._broker_contact([{"name": "Dana West", "brokerage": "Other Realty"},
                                        {"name": "Taylor Reed", "brokerage": "Example Realty", "phone": "6025550100"}])
        self.assertEqual((person["agent"], person["brokerage"]), ("Taylor Reed（Example Realty）", "Example Realty"))
