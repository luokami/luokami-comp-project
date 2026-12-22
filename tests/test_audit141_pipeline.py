import unittest
import tests
from server import pipeline
from server.listing_quality import standard_matches
from server.listing_quality import selected_range_building
from server.addrutil import unit_key


class Audit141PipelineTests(unittest.TestCase):
    def test_room_description_is_not_a_unit(self):
        self.assertEqual(unit_key("Two-room Suite"), "")
        self.assertEqual(unit_key("Suite 200"), "200")
        self.assertEqual(unit_key("Two-room Suite #210"), "210")

    def test_range_requires_full_explicit_street_in_selected_space(self):
        for base, name, expected in (
            ("4502-4504 S Broadway, Los Angeles, CA 90037", "4504 S Broadway", "4504"),
            ("707-711 East 10th St, Los Angeles, CA 90021", "711 E 10th St Available Space 2", "711"),
        ):
            self.assertTrue(selected_range_building(base, {"name": name}).startswith(expected+" "))
            for wrong in ("2nd Floor Ste", "709 E 10th St", "711 W 10th St",
                          "711 E 10th St NW", "711 E 10th St & 707 E 10th St",
                          "711 E 10th St, New York, NY 10010"):
                self.assertEqual(selected_range_building(base, {"name": wrong}), "")

    def test_whole_dollar_total_can_round_same_area_unit_rate(self):
        old = dict(name="#1", size="5454", rate="$27.84/SF/YR", monthly=12653.28)
        new = dict(name="#1", size="5454", rate="$12,653/MO", monthly=12653)
        for a, b in ((old, new), (new, old)):
            conflicts = []
            merged, = pipeline._merge_crexi_spaces([a], [b], conflicts)
            self.assertFalse(conflicts)
            self.assertEqual(merged["monthly"], 12653.28)
        for changes in (dict(size="5455"), dict(monthly=12652, rate="$12,652/MO")):
            conflicts = []
            pipeline._merge_crexi_spaces([old], [dict(new, **changes)], conflicts)
            self.assertTrue(conflicts)

    def test_postal_city_requires_exact_street_state_zip_and_suite(self):
        for street, unit, city, zipcode in (
            ("6350 Laurel Canyon Blvd", "200", "North Hollywood", "91606"),
            ("4533 Van Nuys Blvd", "301", "Sherman Oaks", "91403"),
        ):
            requested = f"{street} Ste {unit}, Los Angeles, CA {zipcode}"
            returned = f"{street} Ste {unit}, {city}, CA {zipcode}"
            self.assertTrue(standard_matches(requested, returned))
            for changed in (returned.replace(zipcode, "99999"), returned.replace(" CA ", " NV "),
                            returned.replace(f"Ste {unit}", "Ste 999"), returned.replace(street, "1 Other St")):
                self.assertFalse(standard_matches(requested, changed))
            self.assertFalse(standard_matches(requested.replace(zipcode, ""), returned))
