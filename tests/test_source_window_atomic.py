"""窗口名额竞争的确定性回放；不联网、不接触业务库。"""
import threading
import unittest
import tests
from server.shared_pacing import SharedPacing
from server.source_reads import SourceReads
from server.source_recovery import SourceRecovery


class WindowAtomicTests(unittest.TestCase):
    def test_waiting_detail_gets_released_vendor_quota_before_next_list_page(self):
        from unittest.mock import Mock
        now = [100.]
        reads = SourceReads(SharedPacing(False, clock=lambda: now[0]),
            clock=lambda: now[0], gaps={"commercialsearch": 0, "commercialcafe": 0},
            vendor_gaps={}, window_limits={"yardi": (600, 1)})
        policy = SourceRecovery(clock=lambda: now[0], scheduler=reads)
        def finish(reader):
            with self.assertRaises(StopIteration) as done:
                next(reader)
            return done.exception.value
        finish(policy.scheduled("commercialsearch", lambda: {"status": "pass"}, lambda: False))
        detail = policy.scheduled("commercialcafe", lambda: {"address": "Example"}, lambda: False,
                                  cache_key=("detail", "exact-listing"))
        self.assertEqual(next(detail).resume_at, 700)
        now[0] = 700
        fetch = Mock(return_value={"status": "pass"})
        page = policy.scheduled("commercialsearch", fetch, lambda: False)
        pause = next(page)
        self.assertEqual(pause.reason, "优先读取已派发详情")
        fetch.assert_not_called()
        self.assertEqual(finish(detail)["address"], "Example")
        now[0] = pause.resume_at
        self.assertEqual(next(page).reason, "窗口限流")
        fetch.assert_not_called()
        page.close()

    def test_quota_wait_is_announced_and_recovers_without_restarting(self):
        from unittest.mock import Mock
        for race in (False, True):
            with self.subTest(race=race):
                now = [100.]
                reads = SourceReads(SharedPacing(False, clock=lambda: now[0]),
                    clock=lambda: now[0], gaps={"crexi": 0},
                    window_limits={"crexi": (600, 1)})
                policy = SourceRecovery(clock=lambda: now[0], scheduler=reads)
                fetch, notice = Mock(return_value={"address": "Example"}), Mock()
                def finish(reader):
                    with self.assertRaises(StopIteration) as done:
                        next(reader)
                    return done.exception.value
                finish(policy.scheduled("crexi", fetch, lambda: False))
                if race:
                    reads._window_wait = lambda *args: 0
                reader = policy.scheduled("crexi", fetch, lambda: False, on_wait=notice)
                pause = next(reader)
                self.assertEqual(pause.reason, "窗口限流")
                self.assertEqual(pause.resume_at, 700)
                notice.assert_called_once_with(pause)
                fetch.assert_called_once()
                now[0] = pause.resume_at
                self.assertEqual(finish(reader)["address"], "Example")
                self.assertEqual(fetch.call_count, 2)

    def test_stale_fast_checks_cannot_spend_the_last_slot_twice(self):
        now = [100.0]
        reads = SourceReads(SharedPacing(False, clock=lambda: now[0]), clock=lambda: now[0],
                            gaps={"crexi": 5}, window_limits={"crexi": (600, 1)})
        policy = SourceRecovery(clock=lambda: now[0], scheduler=reads)
        original = reads._window_wait
        barrier, first_done = threading.Barrier(2), threading.Event()
        calls, results, errors = [], {}, []

        def wait(bucket, when):
            result = original(bucket, when)
            barrier.wait(timeout=2)
            if threading.current_thread().name == "second":
                if not first_done.wait(2):
                    raise RuntimeError("first request did not finish")
            return result

        reads._window_wait = wait

        def fetch():
            calls.append(1)
            now[0] += 10
            return {"address": "Example"}

        def run():
            name = threading.current_thread().name
            reader = policy.scheduled("crexi", fetch, lambda: False)
            try:
                try:
                    results[name] = next(reader)
                except StopIteration:
                    results[name] = "sent"
            except Exception as exc:
                errors.append(exc)
            finally:
                reader.close()
                if name == "first":
                    first_done.set()

        threads = [threading.Thread(target=run, name=n) for n in ("first", "second")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(3)
        self.assertEqual(errors, [])
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(calls, [1])
        self.assertEqual(results["second"].reason, "窗口限流")
        self.assertEqual(results["second"].resume_at, 700)
        with reads._pacing.try_acquire("crexi", 0) as slot:
            self.assertFalse(slot.acquired)  # 有明确间隔，未留下互斥锁。
        now[0] += 10
        with reads._pacing.try_acquire("crexi", 0) as slot:
            self.assertTrue(slot.acquired)
