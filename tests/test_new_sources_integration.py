"""新免费来源接入现有核价、同套间去重和重试边界，全部离线隔离。"""
import unittest
from unittest.mock import patch

import tests
from tests import test_listing_pipeline as fixture
from server import pipeline, record_retry, request_log, store
from server.feed_sites import DOMAINS, source_of_url
from server.steps import contact_quality
from server.supplement import _official_listing


NEW = ("cimls", "nai")
OLD = ("loopnet", "crexi", "cityfeet", "commercialcafe", "commercialsearch", "officespace", "cbre")
ADDRESS = "123 Example St Ste 101, Birmingham, AL 35203"


class NewSourceRegistrationTests(unittest.TestCase):
    def test_alias_domains_are_consistent_across_reading_retry_and_contact_profiles(self):
        for source in NEW:
            with self.subTest(source=source):
                url = f"https://www.{DOMAINS[source]}/properties/example"
                self.assertEqual(pipeline.FEEDS[source][2], DOMAINS[source])
                self.assertEqual(request_log.source_of(url), source)
                self.assertEqual(record_retry.DOMAINS[source], DOMAINS[source])
                self.assertEqual(contact_quality._site(url), source)
                self.assertTrue(_official_listing(source, url))
                self.assertIn(source, pipeline.STRICT_LISTINGS)

    def test_source_identity_rejects_spoofed_hosts_and_credentials(self):
        for source in (*OLD, *NEW):
            domain = DOMAINS[source]
            for url in (f"https://{domain}.example.org/x", f"https://example.org/{domain}/x",
                        f"https://{domain}@example.org/x", f"https://user@{domain}/x"):
                with self.subTest(source=source, url=url):
                    self.assertEqual(source_of_url(url), "")

    def test_platform_mail_does_not_replace_a_broker_but_nai_staff_mail_is_allowed(self):
        self.assertFalse(contact_quality._email_ok("broker@cimls.com"))
        self.assertTrue(contact_quality._email_ok("broker@nainorcal.com"))

    def test_cross_source_same_suite_dedup_keeps_one_whole_card_without_splicing(self):
        for old in OLD:
            for new in NEW:
                first = dict(source=old, address=ADDRESS, listing_url=f"https://{DOMAINS[old]}/a",
                             price="$1,100/MO", agent="Original Broker", phone="205-555-0101")
                second = dict(source=new, address=ADDRESS, listing_url=f"https://{DOMAINS[new]}/b",
                              price="$1,900/MO", agent="Other Broker", phone="205-555-0102")
                with self.subTest(old=old, new=new):
                    self.assertEqual(pipeline._dispatch_key(first), pipeline._dispatch_key(second))
                    unique = pipeline._prefer_complete_cards([[first], [second]])
                    self.assertEqual(unique, [first])
                    self.assertEqual(first["phone"], "205-555-0101")
        other = dict(second, address=ADDRESS.replace("101", "102"))
        self.assertEqual(len(pipeline._prefer_complete_cards([[first], [other]])), 2)

    def test_real_houston_address_without_zip_dedups_but_conflicting_zips_do_not(self):
        base = "1520 West Sam Houston Parkway South Suite B, Houston, TX"
        free = dict(source="cimls", address=base, listing_url="https://www.cimls.com/lease-listing/490746/x")
        old = dict(source="crexi", address=base + " 77042", listing_url="https://www.crexi.com/lease/properties/1")
        other_zip = dict(old, source="loopnet", address=base + " 77043")
        self.assertEqual(pipeline._prefer_complete_cards([[free], [old]]), [free])
        self.assertEqual(len(pipeline._prefer_complete_cards([[old], [other_zip]])), 2)
        self.assertEqual(len(pipeline._prefer_complete_cards([[old], [other_zip], [free]])), 3)


class NewSourcePipelineTests(unittest.TestCase):
    setUp = fixture.ListingPipelineTests.setUp
    run_listing = fixture.ListingPipelineTests.run_listing

    def check_approval(self, source):
        row = self.run_listing(source, dict(address=ADDRESS, use_type="Office", spaces=[
            fixture.suite(101, 800, 1250, use_type="Office")]), address=ADDRESS)
        self.assertEqual(row["conclusion"], "通过", row["notes"])

    def test_cimls_suite_follows_existing_approval_flow(self):
        self.check_approval("cimls")

    def test_nai_suite_follows_existing_approval_flow(self):
        self.check_approval("nai")

    def test_unknown_annual_unit_cannot_become_a_cheap_office(self):
        row = self.run_listing("nai", dict(address=ADDRESS, use_type="Office",
            price="$27.50 (Annual) USD", area="1000", price_uncertain=True,
            spaces=[dict(name="Suite 101", size="1000", rate="$27.50 (Annual) USD",
                         monthly=None, price_uncertain=True, use_type="Office")]), address=ADDRESS)
        self.assertNotEqual(row["conclusion"], "通过")
        pipeline.smarty.verify_address.assert_not_called()

    def test_unproven_cushman_source_is_not_offered_to_the_collector(self):
        self.assertNotIn("cushman", pipeline.FEEDS)

    def test_existing_record_from_another_source_is_seen_by_new_source(self):
        rid = store.insert_record(dict(source="crexi", address=ADDRESS,
            listing_url="https://www.crexi.com/lease/properties/old", conclusion="不通过"))
        for source in NEW:
            self.assertTrue(store.has_record_for_address(ADDRESS, f"https://{DOMAINS[source]}/new"))
        self.assertIsNotNone(store.get_record(rid))
