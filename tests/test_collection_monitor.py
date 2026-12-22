import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from server.collection_monitor import CollectionMonitor


class CollectionMonitorTests(unittest.TestCase):
    def test_retries_cache_and_completed_records_use_distinct_denominators(self):
        monitor = CollectionMonitor("offline")
        for cached in (False, True, True):
            monitor.observe_request(dict(source="cbre", stage="source_read", from_cache=cached,
                                         outcome="success"))
        monitor.record_final(dict(id=1, source="cbre", conclusion="待重试"), source_photos=0, display_photos=0)
        monitor.record_final(dict(id=1, source="cbre", conclusion="通过"), source_photos=3, display_photos=3)
        result = monitor.snapshot()
        self.assertEqual(result["totals"]["source_read_operations"], 1)
        self.assertEqual(result["totals"]["cache_hits"], 2)
        self.assertEqual(result["totals"]["final_records"], 1)
        self.assertEqual(result["approval_rate"], 1)
        self.assertEqual(result["totals"]["approved_with_three_images"], 1)

    def test_photo_failure_does_not_become_rejected_property(self):
        monitor = CollectionMonitor("offline")
        monitor.observe_request(dict(source="cbre", record_id=1, stage="photo_summary",
                                     extracted_count=6, request_count=6, saved_count=0,
                                     valid_count=0, outcome="failure"))
        result = monitor.snapshot()
        self.assertEqual(result["totals"]["photo_extracted_count"], 6)
        self.assertEqual(result["totals"].get("final_records", 0), 0)
        self.assertEqual(result["alerts"][0]["kind"], "no_source_photos")
        self.assertIsNone(result["approval_rate"])

    def test_repeated_denial_alert_is_throttled_and_cache_is_not_a_new_denial(self):
        notices = []
        monitor = CollectionMonitor("offline", notify=notices.append)
        for _ in range(5):
            monitor.observe_request(dict(source="crexi", stage="source_read", outcome="failure",
                                         error_kind="forbidden403"))
        self.assertEqual(len(notices), 1)
        monitor.observe_request(dict(source="cbre", stage="source_read", from_cache=True,
                                     outcome="failure", error_kind="forbidden403"))
        self.assertEqual(len(notices), 1)

    def test_idle_and_image_completeness_alerts_do_not_change_results(self):
        clock = [100]
        monitor = CollectionMonitor("offline", clock=lambda: clock[0])
        monitor.record_final(dict(id=1, source="crexi", conclusion="通过"), source_photos=0, display_photos=1)
        clock[0] += 301
        monitor.check_idle()
        result = monitor.snapshot()
        self.assertEqual(result["totals"]["approved"], 1)
        self.assertEqual(result["totals"]["approved_without_source_photos"], 1)
        self.assertEqual({a["kind"] for a in result["alerts"]},
                         {"approved_below_three_images", "no_completed_activity"})

    def test_snapshot_persists_and_write_failure_is_nonfatal(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "health.json"
            monitor = CollectionMonitor("offline", path=path)
            monitor.record_final(dict(id=1, source="cbre", conclusion="不通过"), source_photos=0)
            monitor.flush(force=True)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["totals"]["rejected"], 1)
            blocked = CollectionMonitor("offline", path=path / "impossible.json")
            blocked.flush(force=True)
            self.assertEqual(blocked.snapshot()["write_errors"], 1)

    def test_only_cache_hits_do_not_hide_stalled_progress(self):
        clock = [100]
        monitor = CollectionMonitor("offline", clock=lambda: clock[0])
        for _ in range(15):
            clock[0] += 60
            monitor.observe_request(dict(source="cbre", stage="source_read", cache_hit=True,
                                         outcome="success"))
        monitor.check_idle()
        self.assertEqual(monitor.snapshot()["alerts"][0]["kind"], "no_completed_activity")


if __name__ == "__main__":
    unittest.main()
