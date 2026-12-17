"""12/17 Atlanta 挂牌可见行回放。联系人均为虚构，浏览器请求均为 mock。"""
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import cityfeet, loopnet


CITY_HEADER = """600 Peachtree St NE
Atlanta, GA 30308  SoNo
$7,712 - $102,188 USD/MO
Office For Lease • 1,928+ SF
Property Details
Total Building Size 1,351,586 SF
31 Spaces Available
Name\tSpace Use\tSize\tRent\tDetails
"""
CITY_FORM = """Taylor Reed
205-555-0101
Example Realty
First Name
Last Name
Phone
Email
Your Message
Message"""
LOOP_ADDRESS = "600 Peachtree St NE, Atlanta, GA 30308"
LOOP_HEADER = """Space\tSpace Use\tSize\tRental Rate\tTerm\tBuild-Out\tAvailability\t
Details
"""
LOOP_TABLE = (LOOP_ADDRESS + "\nFrom $47.00 /SF/YR\nHighlights\n31 Spaces Available\n" + LOOP_HEADER +
              "4th Floor, Ste 410\tOffice\t3,953 SF\t$47.00 /SF/YR\tNegotiable\tFull Build-Out\tNow\tDetails\n"
              "6th Floor, Ste 600\tOffice\t24,363 SF\t$47.00 /SF/YR\tNegotiable\t--\tJun 1, 2027\tDetails\n"
              "See More\nStacking Plan\nBuilding Size: 1,351,586 SF\n")


class CityFeetReplay(unittest.TestCase):
    def test_full_table_after_6000_chars_and_each_date(self):
        rows = "".join(f"{i}th Floor Ste {i}00\tOffice\t3,953 SF\t$47.00 USD/SF/YR\t\n"
                       f"Date available: {i} Days\n" for i in range(1, 32))
        info = cityfeet.parse_detail_text(CITY_HEADER + rows + "X" * 6200 + "\n" + CITY_FORM)
        self.assertEqual(info["address"], LOOP_ADDRESS)
        self.assertEqual(info["building_sf"], 1351586)
        self.assertEqual((len(info["spaces"]), info["spaces_total"]), (31, 31))
        self.assertFalse(info["spaces_incomplete"])
        self.assertEqual(info["spaces"][-1]["available_date"], "31 Days")
        self.assertEqual(info["spaces"][-1]["size"], "3953")
        self.assertEqual(info["spaces"][-1]["use_type"], "Office")
        self.assertAlmostEqual(info["spaces"][-1]["monthly"], 3953 * 47 / 12)
        self.assertTrue(info["contact_form"])
        self.assertEqual((info["agent"], info["phone"], info["email"]), ("Taylor Reed", "205-555-0101", ""))

    def test_non_fixed_rates_and_size_ranges_do_not_borrow_header_price(self):
        info = cityfeet.parse_detail_text(CITY_HEADER +
            "1st Floor Ste 50\tOffice\t2,294 SF\tRate Upon Request\t\n"
            "32nd Floor Ste 3200\tOffice\t8,000-12,007 SF\t$41.50 USD/SF/YR\t\n"
            "Date available: Now\n")
        self.assertTrue(info["spaces_incomplete"])
        self.assertEqual([s["monthly"] for s in info["spaces"]], [None, None])
        self.assertEqual([s["available_date"] for s in info["spaces"]], ["", "Now"])
        self.assertFalse(info["area"])

    def test_public_email_only_inside_the_same_card(self):
        detail = CITY_HEADER + CITY_FORM.replace("Example Realty", "taylor@example.org\nExample Realty")
        self.assertEqual(cityfeet.parse_detail_text(detail)["email"], "taylor@example.org")
        self.assertEqual(cityfeet.parse_detail_text(CITY_HEADER + "Elsewhere\nx@example.org\n" + CITY_FORM)["email"], "")
        self.assertFalse(cityfeet.parse_detail_text(CITY_HEADER + CITY_FORM.split("First Name")[0])["phone"])


class LoopNetReplay(unittest.TestCase):
    def test_use_type_cannot_come_from_street_or_amenities(self):
        address = "6481 Peachtree Industrial Blvd, Atlanta, GA 30360"
        self.assertEqual(loopnet._card_use(address + "\nOffice amenities nearby"), "")
        self.assertEqual(loopnet._card_use(address + "\n1,800 SF of Office Space Available"), "Office")
        self.assertEqual(loopnet._card_use(address + "\n3 Industrial Spaces"), "Industrial")
        self.assertEqual(loopnet._card_use("Property Type: Warehouse"), "Warehouse")
        self.assertEqual(loopnet._card_use("Office for Lease\nProperty Type: Retail"), "")
        self.assertEqual(loopnet._card_use("Industrial Park for Lease 5,006 - 36,145 SF"), "Industrial Park")

    def test_only_site_photos_without_new_navigation(self):
        page = Mock()
        url = "https://images1.loopnet.com/i2/example/photo.jpg"
        page.evaluate.return_value = [url, url, url.replace("photo", "avatar"), url.replace("loopnet", "example")]
        self.assertEqual(loopnet._photo_urls(page), [url])
        page.goto.assert_not_called()

    def test_public_phone_and_incomplete_table(self):
        info = loopnet.parse_detail_text(LOOP_TABLE +
            "Leasing Team\nCall Taylor Reed\n(205) 555-0101\nContact Taylor Reed\n"
            "Request Details\n(205) 555-0102\nTaylor Reed\nDana Reed\n")
        self.assertEqual(info["address"], LOOP_ADDRESS)
        self.assertEqual((info["agent"], info["phone"]), ("Taylor Reed", "(205) 555-0101"))
        self.assertTrue(info["inquiry_button"])
        self.assertFalse(info["contact_form"])
        self.assertTrue(info["spaces_incomplete"])
        self.assertEqual(info["spaces_total"], 31)
        a, b = info["spaces"]
        self.assertEqual((a["size"], a["building_sf"], b["available_date"]), ("3953", 1351586, "Jun 1, 2027"))
        self.assertAlmostEqual(a["monthly"], 3953 * 47 / 12)

    def test_income_and_other_building_are_never_rent(self):
        info = loopnet.parse_detail_text(
            "6481 Peachtree Industrial Blvd, Atlanta, GA 30360\nRental Rate Upon Request\nHighlights\n"
            "Over 100,000 households report an average annual income of $123,941\n3 Spaces Available\n"
            "Park | 6479 Peachtree Industrial Blvd\n" + LOOP_HEADER +
            "1st Floor - 6479-A\tIndustrial\t5,006 SF\t$10/SF/YR\tNegotiable\t--\tNow\tDetails\n"
            "Park | 6481 Peachtree Industrial Blvd\n" + LOOP_HEADER +
            "1st Floor - 6481-G\tIndustrial\t21,139 SF\tUpon Request\tNegotiable\tSpec Suite\tNow\tDetails\n")
        self.assertFalse(info["price"])
        self.assertNotIn("123,941", info["raw_price"])
        row, = info["spaces"]
        self.assertIsNone(row["monthly"])
        self.assertEqual((row["use_type"], row["size"]), ("Industrial", "21139"))

    def test_denial_never_parses_or_retries(self):
        with patch.object(loopnet, "browser") as browser, patch.object(loopnet, "_throttle") as delay, \
                patch.object(loopnet, "_record_block") as blocked:
            browser.stop_requested.return_value = False
            browser.goto_retry.return_value = Mock(status=403)
            result = loopnet.fetch_broker_info("https://www.loopnet.com/Listing/123/")
            self.assertTrue(result["blocked"])
            browser.goto_retry.assert_called_once()
            self.assertEqual(browser.goto_retry.call_args.kwargs["retries"], 0)
            delay.assert_called_once()
            blocked.assert_called_once()
            browser.new_listing_page.return_value.evaluate.assert_not_called()
            browser.safe_close.assert_called_once()

    def test_manual_one_visit_and_wrong_redirect_fails_closed(self):
        url = "https://www.loopnet.com/Listing/600-Peachtree-St-NE-Atlanta-GA/8188352/"
        with patch.object(loopnet, "browser") as browser, patch.object(loopnet, "_throttle"):
            browser.stop_requested.return_value = False
            browser.goto_retry.return_value = Mock(status=200)
            page = browser.new_listing_page.return_value
            page.url, page.title.return_value = url, "Office"
            page.evaluate.side_effect = lambda script: [] if script == loopnet._CONTACT_JS else LOOP_TABLE
            candidate, = loopnet.candidates_from_urls([url])["candidates"]
            self.assertTrue(candidate["detail_loaded"])
            browser.goto_retry.assert_called_once()
            page.url = url + "unrelated/"
            self.assertTrue(loopnet.fetch_broker_info(url)["unverified_address"])
