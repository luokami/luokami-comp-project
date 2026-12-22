"""跨任务快照和调度事件的离线验收，只用临时目录。"""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

import tests
from server.shared_pacing import SharedPacing
from server.source_reads import SourceReads, detail_key
from server.source_recovery import ReadDeferred, SourceRecovery
from server.source_sync import SourceSync


URL = "https://example.org/CA/123?unit=205&utm_source=mail&unit=2#east"
DETAIL = {"address": "123 First St", "spaces": [{"name": "205", "monthly": 1350}],
          "photo_urls": ["https://example.org/123/photo1.jpg"]}


class SourceSyncTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.path = Path(folder) / "cache.sqlite3"
        self.now = 1000
        self.clock = lambda: self.now
        self.cache = SourceSync(self.path, clock=self.clock)

    def policy(self, cache=None, observer=None):
        reads = SourceReads(SharedPacing(False, clock=self.clock, wall_clock=self.clock),
                            clock=self.clock, persistent_cache=cache, observer=observer)
        return SourceRecovery(clock=self.clock, scheduler=reads, delays=(60,))

    def read(self, policy, op, key=detail_key(URL)):
        return policy.scheduled("cbre", op, lambda: False, cache_key=key)

    def finish(self, reader):
        with self.assertRaises(StopIteration) as done:
            next(reader)
        return done.exception.value

    def test_tracking_only_normalized_and_source_and_units_distinct(self):
        self.cache.save("cbre", URL, DETAIL)
        clean = "https://EXAMPLE.ORG/CA/123?unit=205&unit=2#east"
        self.assertEqual(self.cache.get("cbre", clean), DETAIL)
        self.assertIsNone(self.cache.get("crexi", clean))
        for changed in (clean.replace("205", "206"), clean.replace("east", "west"),
                        clean.replace("CA", "ca"), clean.replace("unit=205&unit=2", "unit=2&unit=205")):
            self.assertIsNone(self.cache.get("cbre", changed))
        self.assertNotIn(b"unit=205", self.path.read_bytes())

    def test_persists_without_extending_ttl_or_retaining_mutations(self):
        fetch = Mock(return_value=DETAIL)
        self.finish(self.read(self.policy(self.cache), fetch))
        self.now += 299
        second = SourceSync(self.path, clock=self.clock)
        observer = Mock()
        policy = self.policy(second, observer)
        hit = self.finish(self.read(policy, fetch))
        observer.assert_called_once_with("cbre", detail_key(URL), DETAIL, 0, True)
        hit["spaces"].clear()
        self.assertEqual(second.get("cbre", URL), DETAIL)
        fetch.assert_called_once()
        self.now += 1
        fetch.return_value = {"status": "fail", "address": "123 First St"}
        self.assertEqual(self.finish(self.read(policy, fetch))["status"], "fail")
        self.assertIsNone(second.get("cbre", URL))
        self.assertEqual(fetch.call_count, 2)

    def test_dedup_and_change_history(self):
        self.cache.save("cbre", URL, DETAIL)
        self.now += 400
        self.cache.save("cbre", URL, dict(reversed(DETAIL.items())))
        self.now += 400
        self.cache.save("cbre", URL, dict(DETAIL, price="$1400"))
        self.now += 400
        self.cache.save("cbre", URL, dict(DETAIL, price="$1400"))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT first_seen,last_seen,last_changed FROM details").fetchall(),
                             [(1000., 2200., 1800.)])
        self.assertEqual(self.cache.snapshot(), dict(hits=0, misses=0, new=1, changed=1, unchanged=2, errors=0))

    def test_does_not_persist_partial_denied_private_or_local_results(self):
        for fields in ({"address": ""}, {"spaces": []}, {"photo_urls": []}, {"status": "fail"},
                       {"http_status": 403}, {"blocked": True}, {"auth_required": True},
                       {"unverified_address": True}, {"identity_conflict": True},
                       {"spaces_incomplete": True}, {"conclusion": "通过"}, {"screenshot": "private.png"},
                       {"price": object()}, {"headers": {"Cookie": "secret"}},
                       {"contacts": [{"api_key": "wat"}]}, {"photo_urls": ["https://site/a?token=bad"]},
                       {"profile_url": "https://name:secret@site/"}, {"photo_urls": ["D:/private.jpg"]}):
            with self.subTest(fields=fields):
                self.cache.save("cbre", URL, dict(DETAIL, **fields))
                self.assertIsNone(self.cache.get("cbre", URL))
        self.assertEqual(self.cache.snapshot()["new"], 0)

    def test_page_and_profile_stay_in_memory(self):
        for key, value in [(("page", "CA", 1), {"status": "pass", "candidates": [DETAIL]}),
                           (("profile", URL), {"agent": "Example Name", "phone": "1234"})]:
            fetch = Mock(return_value=value)
            observer = Mock()
            policy = self.policy(self.cache, observer)
            self.finish(self.read(policy, fetch, key))
            self.finish(self.read(policy, fetch, key))
            self.assertEqual([call.args[-1] for call in observer.call_args_list], [False, True])
            self.finish(self.read(self.policy(self.cache), fetch, key))
            self.assertEqual(fetch.call_count, 2)
        self.assertFalse(self.path.exists())

    def test_private_urls_in_nested_payload_are_never_written(self):
        for n, suffix in enumerate(("#access_token=sample", "?key=sample", "?x=token%3Dsample",
                                    "/secret/sample", "/%73ecret/sample", "?x=%2573ig%253Dsample",
                                    "?q=https%3A%2F%2Fa%3Ab%40site.com", "#/KEY/sample",
                                    "?x=%252525252525252573ig", "?x=%FF")):
            with self.subTest(case=n):
                url = "https://site.com/image" + suffix
                self.cache.save("cbre", URL, dict(DETAIL, photo_urls=[url]))
                self.cache.save("cbre", URL, dict(DETAIL, contacts=[{"link": url}]))
                self.cache.save("cbre", url, DETAIL)
        for field in ("key", "sig"):
            self.cache.save("cbre", URL, dict(DETAIL, contacts=[{field: "sample"}]))
        self.assertFalse(self.path.exists())
        self.cache.save("cbre", URL, dict(DETAIL, photo_urls=["https://site.com/a.jpg?w=500&quality=80"]))
        self.assertEqual(self.cache.snapshot()["new"], 1)
        self.assertNotIn(b"sample", self.path.read_bytes())

    def test_late_photos_can_recover_and_browser_objects_never_break_reads(self):
        class BrowserObject:
            def __deepcopy__(self, memo):
                raise TypeError("browser object")
        policy = self.policy(self.cache)
        fetch = Mock(side_effect=[dict(DETAIL, photo_urls=[]), dict(DETAIL, browser=BrowserObject()), DETAIL])
        self.assertFalse(self.finish(self.read(policy, fetch))["photo_urls"])
        self.now += 10
        self.assertIn("browser", self.finish(self.read(policy, fetch)))
        self.now += 10
        self.assertEqual(self.finish(self.read(policy, fetch)), DETAIL)
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(self.cache.snapshot()["new"], 1)

    def test_eviction_and_bad_json_fall_back_to_source(self):
        cache = SourceSync(self.path, clock=self.clock, max_entries=1)
        cache.save("crexi", URL, DETAIL)
        cache.save("cbre", URL, DETAIL)
        self.assertIsNone(cache.get("crexi", URL))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE details SET payload='{'")
        fetch = Mock(return_value=DETAIL)
        self.assertEqual(self.finish(self.read(self.policy(cache), fetch)), DETAIL)
        fetch.assert_called_once()
        self.assertEqual(cache.snapshot()["errors"], 1)
        self.assertEqual(cache.get("cbre", URL), DETAIL)

    def test_locked_or_corrupt_db_cannot_prevent_network_result(self):
        fetch = Mock(return_value=DETAIL)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("BEGIN EXCLUSIVE")
            self.assertEqual(self.finish(self.read(self.policy(self.cache), fetch)), DETAIL)
        self.path.write_bytes(b"not sqlite")
        self.assertEqual(self.finish(self.read(self.policy(self.cache), fetch)), DETAIL)
        self.assertEqual(fetch.call_count, 2)
        self.assertGreaterEqual(self.cache.snapshot()["errors"], 4)

    def test_injected_cache_failure_does_not_replace_result_or_original_exception(self):
        broken = Mock()
        broken.get.side_effect = RuntimeError("cache read error")
        broken.save.side_effect = RuntimeError("cache write error")
        fetch = Mock(return_value=DETAIL)
        self.assertEqual(self.finish(self.read(self.policy(broken), fetch)), DETAIL)
        fetch.assert_called_once()
        broken.get.assert_called_once()
        broken.save.assert_called_once()
        with self.assertRaisesRegex(TimeoutError, "read timed out"):
            self.finish(self.read(self.policy(broken), Mock(side_effect=TimeoutError("read timed out"))))

    def test_observe_each_retry_not_wait_or_scheduling(self):
        events = []
        policy = self.policy(self.cache, lambda *args: events.append(args))
        fetch = Mock(side_effect=[ReadDeferred(1), {"http_status": 429}, DETAIL])
        reader = self.read(policy, fetch)
        self.now = next(reader).resume_at
        self.assertEqual(events, [])
        for _ in range(3):
            if events:
                break
            self.now = next(reader).resume_at
        self.assertEqual(len(events), 1)
        self.assertEqual(self.finish(reader), DETAIL)
        self.assertEqual([event[2] for event in events], [{"http_status": 429}, DETAIL])
        self.assertEqual(self.cache.snapshot()["misses"], 1)

    def test_observer_errors_are_isolated_and_exception_text_is_private(self):
        observer = Mock(side_effect=OSError("disk full"))
        policy = self.policy(observer=observer)
        def op():
            self.now += .25
            raise TimeoutError("net::ERR_TIMED_OUT https://user:secret@site/")
        with self.assertRaises(TimeoutError):
            self.finish(self.read(policy, op))
        observer.assert_called_once_with("cbre", detail_key(URL), {
            "error_type": "TimeoutError", "status": "fail", "network_code": "ERR_TIMED_OUT",
        }, 250, False)
        self.now += 10
        self.assertEqual(self.finish(self.read(policy, lambda: DETAIL)), DETAIL)
