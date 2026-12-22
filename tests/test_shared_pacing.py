"""共享节流只使用临时目录，不打开浏览器或访问外网。"""
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import tests
from server import config
from server.shared_pacing import SharedPacing


_CHILD = """
import os, sys, tests
from server.shared_pacing import SharedPacing
pacing = SharedPacing(directory=sys.argv[1])
with pacing.try_acquire(sys.argv[2], 0) as slot:
    if not slot.shared:
        sys.exit(11)
    if not slot.acquired:
        sys.exit(12 if slot.cooling else 13)
    if sys.argv[3] == 'crash':
        slot.cooldown(60)
        os._exit(14)
"""


class SharedPacingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now, self.wall = 10.0, 1_700_000_000.0

    def pacing(self, directory):
        return SharedPacing(directory, clock=lambda: self.now, wall_clock=lambda: self.wall)

    def child(self, site, action=""):
        result = subprocess.run([sys.executable, "-B", "-c", _CHILD, str(self.root), site, action],
                                cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=12)
        self.assertIn(result.returncode, (0, 12, 13, 14), result.stderr)
        return result.returncode

    def test_other_process_cannot_overlap_but_can_use_other_site(self):
        pacing = SharedPacing(directory=self.root)
        with pacing.try_acquire("crexi", 0) as held:
            self.assertTrue(held.acquired and held.shared)
            self.assertEqual(self.child("crexi"), 13)
            self.assertEqual(self.child("cbre"), 0)
        self.assertEqual(self.child("crexi"), 0)
        with pacing.try_acquire("loopnet", 60):
            pass
        self.assertEqual(self.child("loopnet"), 13)

    def test_crash_releases_lock_and_retains_cooldown(self):
        self.assertEqual(self.child("cityfeet", "crash"), 14)
        with SharedPacing(self.root).try_acquire("cityfeet", 0) as slot:
            self.assertFalse(slot.acquired)
            self.assertTrue(slot.cooling and slot.shared)
            self.assertTrue(0 < slot.wait <= 60)

    def test_gap_measured_from_start_only_and_no_write_when_denied(self):
        first, second = self.pacing(self.root), self.pacing(self.root)
        with first.try_acquire("cbre", 3) as slot:
            self.assertTrue(slot.acquired)
            self.now += 1
            with second.try_acquire("cbre", 0) as busy:
                self.assertFalse(busy.acquired)
                self.assertGreater(busy.wait, 0)
        with patch("server.shared_pacing.os.write") as write:
            with second.try_acquire("cbre", 0) as wait:
                self.assertFalse(wait.acquired or wait.cooling)
                self.assertEqual(wait.wait, 2)
            write.assert_not_called()
        self.now += 2
        with first.try_acquire("cbre", 3) as again:
            self.assertTrue(again.acquired)
            self.now += 6
        with second.try_acquire("cbre", 4) as long_read:
            self.assertTrue(long_read.acquired)

    def test_independent_instances_and_bounded_cooldown_on_wall_time_jump(self):
        with patch.object(config, "DB_PATH", ":memory:"), patch("server.shared_pacing._open_locked") as opened:
            first, second = SharedPacing(), self.pacing(False)
            with first.try_acquire("crexi", 0) as a, second.try_acquire("crexi", 0) as b:
                self.assertTrue(a.acquired and b.acquired)
                self.assertFalse(a.shared or b.shared)
                b.cooldown(1200)
                b.cooldown(10)
            opened.assert_not_called()
        with self.assertRaises(RuntimeError):
            b.cooldown(2)
        self.wall -= 3600
        self.now += 5
        with second.try_acquire("crexi", 0) as wait:
            self.assertTrue(wait.cooling)
            self.assertEqual(wait.wait, 895)
        self.now += 895
        with second.try_acquire("crexi", 0) as ready:
            self.assertTrue(ready.acquired)

    def test_io_failure_reports_degraded_and_preserves_same_process_lock(self):
        first, second = self.pacing(self.root), self.pacing(self.root)
        with patch("server.shared_pacing._open_locked", side_effect=PermissionError), \
                self.assertLogs("server.shared_pacing", level="WARNING") as logs:
            with first.try_acquire("commercialsearch", 1) as slot:
                self.assertTrue(slot.acquired)
                self.assertFalse(slot.shared)
                with second.try_acquire("commercialsearch", 1) as busy:
                    self.assertFalse(busy.acquired)
            with first.try_acquire("commercialsearch", 1) as pending:
                self.assertFalse(pending.acquired)
                self.assertEqual(pending.wait, 1)
        self.assertEqual(len(logs.output), 1)

    def test_operation_exception_releases_and_invalid_source_never_opens_file(self):
        pacing = self.pacing(self.root)
        with self.assertRaisesRegex(OSError, "operation"):
            with pacing.try_acquire("officespace", 0):
                raise OSError("operation")
        with pacing.try_acquire("officespace", 0) as next_slot:
            self.assertTrue(next_slot.acquired)
        with self.assertRaises(KeyError):
            with pacing.try_acquire("../other", 0):
                self.fail("invalid source")

    def test_remote_deadline_does_not_move_with_local_wall_clock(self):
        path = self.root / "source_pacing" / "commercialcafe.lock"
        path.parent.mkdir()
        path.write_bytes(struct.pack("!ddd", self.wall, self.wall + 1, self.wall + 7200))
        pacing = self.pacing(self.root)
        with pacing.try_acquire("commercialcafe", 2) as wait:
            self.assertTrue(wait.cooling)
            self.assertEqual(wait.wait, 900)
        self.wall -= 86400
        self.now += 900
        with pacing.try_acquire("commercialcafe", 2) as ready:
            self.assertTrue(ready.acquired)

    def test_write_failure_never_replays_operation_or_drops_local_cooldown(self):
        pacing = self.pacing(self.root)
        with patch("server.shared_pacing.os.write", side_effect=OSError), \
                self.assertLogs("server.shared_pacing", level="WARNING"):
            with pacing.try_acquire("crexi", 0) as slot:
                self.assertTrue(slot.acquired)
                self.assertFalse(slot.shared)
                slot.cooldown(15)
        with pacing.try_acquire("crexi", 0) as wait:
            self.assertTrue(wait.cooling)
            self.assertEqual(wait.wait, 15)


if __name__ == "__main__":
    unittest.main()
