"""Offline, unit-scoped conflicts, promotional prices and delivery restrictions."""
import unittest

import tests
from server import pipeline
from server.lease_policy import lease_fields
from server.steps import crexi
from server.terms_quality import assess_terms


OPTIONS = (
    "Option A: $150,000 upfront equipment payment, $24/SF/YR NNN, minimum 10-year lease.\n"
    "Option B: Reduced upfront equipment payment, $27/SF/YR NNN.\n"
    "Option C: $0 upfront equipment purchase required, $30/SF/YR NNN."
)


def terms(description, rate="$16.00 USD/SF/YR", size=200, **fields):
    return assess_terms({}, dict(rate=rate, size=str(size), description=description, available_date="Now", **fields))


class OfferTests(unittest.TestCase):
    def test_explicit_monthly_rent_cannot_be_overridden_by_lower_table_value(self):
        for description in ("All this for only $595.00 per month!!", "All of this for ONLY $595.00 per month.",
                            "Monthly rent: $595", "$595/month", "Asking rent is $595 a month."):
            with self.subTest(description=description):
                checked = terms(description)
                self.assertIsNone(checked["base_monthly"])
                self.assertTrue(checked["conflicts"])
                self.assertIn("595", str(checked["conditions"]))
                self.assertIn("266.67", checked["conflicts"][0])

    def test_rounded_advertised_rent_is_not_a_conflict(self):
        for size, rent in ((1886, "3,135"), (2784, "4,628"), (1172, "1,948")):
            checked = terms("Available for only $" + rent + " per month.", "$19.95 USD/SF/YR", size)
            self.assertTrue(checked["base_monthly"])
            self.assertFalse(checked["conflicts"])
        self.assertFalse(terms("Only $595/month", quoted_total_monthly=595)["conflicts"])

    def test_fees_numbers_and_non_rent_text_do_not_change_rent(self):
        for text in ("Parking only $90/month.", "CAM: $200 per month.", "Save $100 per month.",
                     "Only $100 per month per desk.", "$20 per month for parking.", "Additional rent $700/mo",
                     "A $175,000 build-out in 2024.", "Call 602-555-0111. Over 1,000 clients per month.",
                     "Optional $150,000 upfront equipment payment.", "$0 upfront equipment purchase required.",
                     "No construction or equipment purchase is required."):
            with self.subTest(text=text):
                checked = terms(text)
                self.assertEqual(checked["base_monthly"], 266.67)
                self.assertFalse(checked["conditions"])
                self.assertFalse(checked["conflicts"])

    def test_first_year_is_not_full_lease_and_promo_mismatch_needs_review(self):
        for description in ("Year 1 special of $19/SF! Move-in ready with no construction.",
                            "$19.00/SF YEAR ONE RATE!!!!"):
            checked = terms(description, "$19/SF/YR", 930)
            self.assertTrue(checked["introductory"])
            self.assertEqual(checked["base_monthly"], 1472.50)
            self.assertEqual(checked["availability"], "now")
            self.assertEqual(checked["confidence"], "review")
            self.assertIn("$19", str(checked["conditions"]))
            mismatch = terms(description, "$25.75 USD/SF/YR", 1000)
            self.assertTrue(mismatch["introductory"])
            self.assertTrue(mismatch["conflicts"])
            self.assertIsNone(mismatch["base_monthly"])

    def test_construction_and_pending_delivery_override_immediate_availability(self):
        for description in ("This suite is currently under construction and offers stunning views.",
                            "Open Shell space will be delivered with new flooring.",
                            "The space will be delivered with all new flooring.",
                            "Build-out in progress.", "Available upon completion."):
            checked = terms(description)
            self.assertEqual(checked["available_date"], "Now")
            self.assertEqual(checked["availability"], "unknown")
            self.assertIn("交付", str(checked["conditions"]))
            self.assertTrue(checked["base_monthly"])
        for label, state in (("30 days", "future"), ("Leased", "unavailable")):
            self.assertEqual(lease_fields({"available_date": label, "description": "Under construction."})[
                "availability"], state)

    def test_completed_or_unrelated_work_is_not_a_delay(self):
        for description in ("Newly built suite.", "Renovated in 2024.", "Construction is complete.",
                            "This suite is no longer under construction.", "Move-in ready with no construction.",
                            "Nearby building is currently under construction.", "No construction required.",
                            "This space was under construction but is now finished."):
            self.assertEqual(terms(description)["availability"], "now", description)

    def test_planned_spec_suite_is_not_confirmed_ready(self):
        for description in ("Planned Spec Suite.", "Planned Spec Suite", "New Spec Suite coming soon!"):
            checked = terms(description, "$56.00 USD/SF/YR", 3158, service_type="Full Service Gross")
            self.assertEqual(checked["availability"], "unknown")
            self.assertIn(description.rstrip(".!"), str(checked["conditions"]))
            self.assertEqual(checked["base_monthly"], 14737.33)
            self.assertFalse(checked["fees"])
        for description in ("Spec Suite", "Newly built spec suite.", "Modern Spec Suite Available",
                            "Planned Spec Suite. Construction is complete.", "Planned spec suite - move-in ready.",
                            "Planned Spec Suite - Completed.", "Planned spec suite. No construction required.",
                            "Planned spec suite floor plan."):
            self.assertEqual(terms(description)["availability"], "now", description)

    def test_triple_net_service_is_evidence_not_an_estimated_charge(self):
        checked = terms("", "$26.00 USD/SF/YR", 4927, service_type="Triple Net")
        self.assertEqual(checked["base_monthly"], 10675.17)
        self.assertEqual(checked["known_monthly"], checked["base_monthly"])
        self.assertEqual(checked["fees"], [dict(kind="NNN", raw="Triple Net", monthly=None, included=False)])
        self.assertEqual(checked["confidence"], "review")
        self.assertIn("Triple Net", str(checked["conditions"]))
        self.assertIn("附加费用", str(checked["issues"]))
        self.assertFalse(assess_terms({"service_type": "Triple Net"}, {"rate": "$1200/MO"})["fees"])
        for raw in ("NNN $60/MO", "CAM $60/MO"):
            checked = terms("Planned Spec Suite.", "$1200/MO", raw_price=raw, service_type="NNN")
            self.assertEqual(checked["known_monthly"], 1260)
            self.assertEqual(sum(f["kind"] == "NNN" for f in checked["fees"]), 1)
            self.assertIn("交付", str(checked["issues"]))

    def test_conditions_do_not_cross_suite_boundaries(self):
        card = {"description": OPTIONS, "raw_price": OPTIONS, "available_date": "Now"}
        suite = {"size": "3100", "rate": "$24/SF/YR", "monthly": 6200}
        self.assertEqual(assess_terms(card, suite)["base_monthly"], 6200)
        self.assertEqual(assess_terms(card, suite)["conditions"], [])
        self.assertIsNone(assess_terms({}, {**suite, "raw_price": OPTIONS})["base_monthly"])

    def test_equipment_options_do_not_become_three_suites_or_unconditional_base_rent(self):
        body = ("2933 W Cactus Rd, Phoenix, AZ 85029 For Lease\nBuilding Details\nProperty Type\nOffice\n"
                "Spaces\n#1\n$24/SF/YR\n3,100 SqFt\nSpace / Unit\n#1\nRate (Per SqFt/YR)\n$24/SF/YR\n"
                "Rentable SqFt\n3,100\nSpace Subtype\nMedical Office\n" + OPTIONS +
                "\nView Floorplan\nBuilding description\nNo upfront equipment purchase required.")
        row, = crexi.parse_detail_text(body, "")["spaces"]
        old = dict(name="套间 1", size="3100", rate="$2/SF/MO", monthly=6200)
        merged, = pipeline._merge_crexi_spaces([old], [row], [])
        for space in (row, merged):
            checked = assess_terms({}, space)
            self.assertEqual(len(checked["conditions"]), 3)
            self.assertIn("$150,000", str(checked["conditions"]))
            self.assertIn("$30/SF/YR", str(checked["conditions"]))
            self.assertIn("设备", str(checked["conflicts"]))
            self.assertIsNone(checked["known_monthly"])

    def test_crexi_api_and_separate_units(self):
        base = dict(rentableSqft=3100, leaseRate={"perSqftAnnual": 24})
        conditioned, clear = crexi._item_spaces(dict(leaseDetails=[dict(base, description=OPTIONS), base]))
        self.assertTrue(conditioned["term_conflicts"])
        self.assertEqual(assess_terms({}, clear)["base_monthly"], 6200)
        left, right = crexi._spaces_from_rows([
            "Suite A\n$24/SF/YR\n3100 SqFt\n" + OPTIONS, "Suite B\n$24/SF/YR\n3100 SqFt\nCAM\n$60/MO"])
        self.assertIsNone(assess_terms({}, left)["base_monthly"])
        self.assertEqual(assess_terms({}, right)["base_monthly"], 6200)
