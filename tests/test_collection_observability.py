"""Production diagnostics must remain isolated from offline/scratch tasks."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import tests
from server import config, pipeline


class CollectionObservabilityTests(unittest.TestCase):
    def test_scratch_database_does_not_write_production_cache_or_health(self):
        with TemporaryDirectory() as folder:
            with patch.object(config, "DB_PATH", Path(folder) / "scratch.db"):
                runner = pipeline.TaskRunner("offline", {})
            self.assertIsNone(runner._sync_cache)
            self.assertIsNone(runner.collection_monitor._path)

    def test_actual_http_rejection_is_not_counted_as_success(self):
        runner = pipeline.TaskRunner("offline", {})
        runner._observe_read("crexi", ("detail", "https://www.crexi.com/lease/properties/1"),
                             {"http_status": 429}, 10, False)
        counts = runner.collection_health()["totals"]
        self.assertEqual(counts["failed_read_operations"], 1)
        self.assertEqual(counts.get("successful_read_operations", 0), 0)
        self.assertEqual(counts["error_rate_limited429"], 1)
        json.dumps(runner.collection_health())

    def test_cache_hit_is_not_an_http_attempt(self):
        runner = pipeline.TaskRunner("offline", {})
        runner._observe_read("cbre", ("detail", "https://www.cbre.com/properties/details/1"),
                             {"address": "123 Example St", "price": "$1000/MO"}, 0, True)
        self.assertEqual(runner.collection_health()["totals"], {"cache_hits": 1})

    def test_explicit_retry_or_screenshot_never_reuses_detail_cache(self):
        for params, options in (({}, {"screenshot": True}), ({"_retry_items": []}, {})):
            with self.subTest(params=params, options=options):
                runner = pipeline.TaskRunner("offline", params)
                runner._source_recovery = Mock()
                with patch.object(runner, "_finish_read", return_value={}):
                    runner._source_detail("crexi", "https://www.crexi.com/lease/properties/1", **options)
                self.assertIsNone(runner._source_recovery.scheduled.call_args.kwargs["cache_key"])


if __name__ == "__main__":
    unittest.main()
