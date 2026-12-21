"""启动不得重新判定历史记录或再次缩短已保存的公路地址键。"""
import unittest

import tests
from tests import test_listing_pipeline as fixtures
from server import store


class StartupPreservationTests(unittest.TestCase):
    setUp = fixtures.ListingPipelineTests.setUp

    def test_closed_history_and_compound_highway_keys_survive_repeated_startup(self):
        ids = [store.insert_record(dict(address=address, source="cityfeet", conclusion=conclusion))
               for address, conclusion in (
                   ("4202 Highway 20/26, Caldwell, ID 83605", "不通过"),
                   ("4914 Highway 20/26, Caldwell, ID 83605", "待人工"),
                   ("123 Main St, Caldwell, ID 83605", "待核查"))]
        before = {rid: store.get_record(rid) for rid in ids}
        for _ in range(2):
            store.init_db()
            self.assertEqual({rid: store.get_record(rid) for rid in ids}, before)
