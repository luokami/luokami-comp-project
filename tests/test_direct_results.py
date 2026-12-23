"""直联筛选、具名补查和多楼栋挂牌的离线端到端回归。"""
import unittest
from unittest.mock import patch

from tests import test_listing_pipeline as fx
from server import campus, pipeline, store
from server.listing_quality import Evidence, Observations
from server.steps import broker_directory
import run

BASE = "123 Example St, Birmingham, AL 35203"
OTHER = "340 Palm Ln, Birmingham, AL"
CITY = "https://www.cityfeet.com/cont/listing/example/cs31072631"
LOOP = "https://www.loopnet.com/Listing/example/31072631/"


def suite(**extra):
    return dict(fx.suite("A300", 800, 1200), **extra)


class DirectResults(unittest.TestCase):
    def setUp(self):
        fx.ListingPipelineTests.setUp(self)

    def test_record_filter_consistent_for_stats_dates_and_export(self):
        rows = [
            ("Avery Reed", "", "avery@agency.org"), ("Sam Greene", "205-555-0189", ""),
            ("Sam Greene", "205-***-0189", "info@agency.org"), ("", "205-555-0189", ""),
            ("Contact Broker", "205-555-0189", ""), ("Avery Reed", "", ""),
        ]
        ids = [store.insert_record(dict(address=f"{i+1} Main St, Birmingham, AL 35203",
                                        source="cbre", agent=name, phone=phone, email=email, conclusion="通过"))
               for i, (name, phone, email) in enumerate(rows)]
        rows = run.api_records()
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[-1]["direct_links"], {"email": "mailto:avery@agency.org"})
        self.assertEqual(rows[-2]["direct_links"], {"phone": "tel:+12055550189"})
        self.assertTrue(all(not item["direct_links"] for item in rows[:-2]))
        self.assertEqual([r["id"] for r in run.api_records(direct_only=True)], ids[:2][::-1])
        self.assertEqual(run.api_records_stats(direct_only=True)["通过"], 2)
        self.assertEqual(run.api_record_dates(direct_only=True)[0]["n"], 2)
        self.assertEqual(run.api_records_stats(keyword="Sam", direct_only=True)["total"], 1)
        with patch.object(run.excel_export, "export_records", return_value="test.xlsx") as export:
            run.api_export(keyword="Avery", direct_only=True)
            self.assertEqual([r["id"] for r in export.call_args.args[0]], ids[:1])
            run.api_export(by="physical", ids=",".join(map(str, ids)), direct_only=True)
            self.assertEqual([r["id"] for r in export.call_args.args[0]], ids[:2])

    def test_cbre_verified_card_replaces_name_only_as_one_contact(self):
        detail = dict(address=BASE, agent="Sam Greene", phone="205-555-0189", email="sam@cbre.com",
                      contact_verified_card=True, spaces=[suite()])
        row = fx.ListingPipelineTests.run_listing(self, "cbre", detail)
        self.assertEqual([row[k] for k in ("agent", "phone", "email")],
                         ["Sam Greene", "205-555-0189", "sam@cbre.com"])
        self.assertEqual(row["quality"]["contacts"]["phone"]["kind"], "挂牌详情")
        old = Evidence(dict(source="cbre", agent="Avery Reed", email="avery@cbre.com"))
        old.merge_detail(detail)
        self.assertNotIn("phone", old.card)
        self.assertEqual(old.card["agent"], "Avery Reed")

    def test_suspect_address_does_not_fetch_public_profile(self):
        pipeline.smarty.verify_address.return_value = dict(status="suspect", message="offline")
        with patch.object(broker_directory, "_read_public_profile") as get:
            row = fx.ListingPipelineTests.run_listing(self, "commercialsearch",
                dict(agent="Avery Reed", address=BASE, brokerage="CBRE", spaces=[suite()]))
            get.assert_not_called()
        self.assertFalse(row["email"])

    def test_official_url_provenance_after_visual_check(self):
        official = "https://www.cbre.com/people/avery-reed"
        html = "<h1>Avery Reed</h1><div>Birmingham, AL</div><a href='mailto:avery.reed@cbre.com'>Email</a>"
        with patch.object(broker_directory, "_read_public_profile", return_value=html) as get:
            row = fx.ListingPipelineTests.run_listing(self, "commercialsearch",
                dict(agent="Avery Reed", address=BASE, brokerage="CBRE", spaces=[suite()]))
            get.assert_called_once_with(official)
        pipeline.streetview.check_street_view.assert_called_once()
        self.assertEqual(row["email"], "avery.reed@cbre.com")
        self.assertEqual(row["quality"]["contacts"]["email"]["url"], official)

    def test_same_unit_cannot_import_contact_for_another_building_or_conflict(self):
        address = "123 Example St Ste A300, Birmingham, AL 35203"
        for fields in (dict(building_unverified=True), dict(building_address=OTHER),
                       dict(term_conflicts=["表价与正文冲突"])):
            e = Evidence(dict(address=address, agent="Avery Reed", source="cityfeet"))
            e.assess(suite())
            row = dict(address=address, source="loopnet", agent="Avery Reed",
                       phone="205-555-0189", spaces=[suite(**fields)])
            obs = Observations()
            obs.observe(row, "loopnet")
            if "term_conflicts" not in fields:
                self.assertFalse(obs.matches(address, "cityfeet"))
            e.compare([row])
            self.assertNotIn("phone", e.card)

    def test_unassigned_campus_stays_pending(self):
        row = fx.ListingPipelineTests.run_listing(self, "cityfeet",
            dict(address=BASE, is_campus=True, spaces=[suite(building_unverified=True)]))
        self.assertEqual(row["conclusion"], "待核查")
        self.assertIn("楼栋", row["notes"])
        pipeline.smarty.verify_address.assert_not_called()

    def test_selected_building_reaches_verification(self):
        row = fx.ListingPipelineTests.run_listing(self, "loopnet",
            dict(address=BASE, is_campus=True, spaces=[], campus_spaces=[suite(building_address=OTHER)]))
        self.assertEqual(row["address"], OTHER)
        self.assertEqual(pipeline.smarty.verify_address.call_args.args[0], OTHER)
        self.assertEqual(row["quality"]["unit"], "a300")

    def test_campus_pair_requires_same_project_unit_area_and_amount(self):
        a = dict(address=BASE, listing_url=CITY, source="cityfeet", is_campus=True)
        b = dict(address=BASE, listing_url=LOOP, source="loopnet")
        table = dict(address=BASE, is_campus=True, campus_spaces=[suite(building_address=OTHER)])
        for batches in ([[a], [b]], [[b], [a]]):
            card, = pipeline._prefer_complete_cards(batches)
            self.assertEqual(card["_campus_url"], LOOP)
            def resolve(**fields):
                return campus.resolve_spaces(card, {}, [suite(building_unverified=True, **fields)],
                                             lambda _: table)[0]
            self.assertEqual(resolve()["building_address"], OTHER)
            for change in (dict(monthly=1280), dict(size="700"), dict(name="Suite A350"),
                           dict(street_conflict=True)):
                self.assertTrue(resolve(**change)["building_unverified"])
            for change in (dict(available_date="Leased"), dict(use_type="Industrial"),
                           dict(term_conflicts=["报价冲突"])):
                table["campus_spaces"] = [suite(building_address=OTHER, **change)]
                self.assertTrue(resolve()["building_unverified"])
            table["campus_spaces"] = [suite(building_address=OTHER)]
        self.assertFalse(campus.peer_url(a, dict(b, listing_url=LOOP.replace("310", "320"))))
        self.assertFalse(campus.peer_url(a, dict(b, address=OTHER)))
        self.assertFalse(campus.peer_url(a, dict(b, listing_url=LOOP.replace("www.", "fake."))))
