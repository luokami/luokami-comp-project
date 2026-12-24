"""在真实 Python 子进程中替换采图函数，不启动 Chrome，不接触线上任务或网络。"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from server import maps_capture_process as maps


_FAKE_WORKER = """
from server import maps_capture_worker as worker, config
from server.steps import streetview as sv
from server import proxy_runtime
import subprocess, sys, time
from pathlib import Path

def fake(address, tag, photos=None, *, max_views=3):
    assert "server.store" not in sys.modules and "server.pipeline" not in sys.modules
    assert address not in str(sys.argv)
    if tag == 'sweep':
        assert max_views == 8
        return ["sweep.png"]
    if tag == 'neighbors':
        assert max_views == 6
        return ["neighbor.png"]
    if tag == 'main':
        return {"status": "pass", "screenshot": "main.png"}
    if tag == 'paths':
        return [str(config.CHROME_PROFILE_DIR), str(config.SHOTS_DIR)]
    if tag == 'profile':
        raise RuntimeError("Google Maps 专用会话正被占用 secret-password")
    if tag in ('hang', 'partial'):
        sv._capture_phase("canvas_wait")
        if tag == 'partial':
            sv._capture_checkpoint(["front.png"])
            sv._MAPS_COOLDOWNS[None] = (time.monotonic()+120, {"kind": "challenge"})
            sv._capture_checkpoint()
        child = subprocess.Popen([sys.executable, '-c',
            'import os, sys, time; from pathlib import Path; '
            'Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(20)', address])
        time.sleep(20)
    if tag == 'route':
        options = {"args": []}
        proxy_runtime.configure_browser(options)
        return options
    sv._MAPS_COOLDOWNS[None] = (time.monotonic()+60, {"kind":"limited_view"})
    return [address, *photos]

sv._read_maps_serial = sv._capture_address_main_serial = fake
worker.main()
"""


def _alive(pid):
    if os.name == "nt":
        kernel = maps._windows_api()
        handle = kernel.OpenProcess(0x00100000, False, pid)
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) == 258
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        status = Path(f"/proc/{pid}/stat")
        return not status.exists() or status.read_text().split()[2] != "Z"
    except ProcessLookupError:
        return False


class MapsProcessTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.marker = self.base / "child.pid"
        self.enterContext(patch.object(maps.config, "DATA_DIR", self.base))
        runtime = maps.proxy_runtime._Runtime()
        runtime.route = ("direct", "offline", "local", "")
        runtime.info.update(state="ready")
        self.enterContext(patch.object(maps.proxy_runtime, "_runtime", runtime))
        self.command = self.enterContext(patch.object(
            maps, "_command", side_effect=lambda path: [sys.executable, "-c", _FAKE_WORKER, str(path)]))

    def test_result_keeps_global_restriction_even_with_valid_shots(self):
        result, event = maps.capture("地图测试地址", "views", ["listing.png"])
        self.assertEqual(result, ["地图测试地址", "listing.png"])
        self.assertEqual(event, {"kind": "limited_view"})
        self.assertEqual([p.name for p in self.base.iterdir()], ["maps_timings.jsonl"])
        raw = (self.base / "maps_timings.jsonl").read_text(encoding="utf8")
        self.assertNotIn("地图测试地址", json.dumps(json.loads(raw), ensure_ascii=False))
        self.assertNotIn("listing.png", raw)
        self.assertEqual(json.loads(raw)["stages"][-1]["name"], "finish")
        self.assertEqual(json.loads(raw)["restriction"], "limited_view")

    def test_main_only_uses_single_view_entry_point(self):
        result, event = maps.capture("mock street", "main", [], max_views=1)
        self.assertEqual(result["screenshot"], "main.png")
        self.assertIsNone(event)

    def test_sweep_mode_reaches_serial_capture_in_worker(self):
        result, event = maps.capture("mock street", "sweep", [], max_views=8)
        self.assertEqual(result, ["sweep.png"])
        self.assertIsNone(event)

    def test_neighbor_mode_reaches_serial_capture_in_worker(self):
        result, event = maps.capture("mock street", "neighbors", [], max_views=6)
        self.assertEqual(result, ["neighbor.png"])
        self.assertIsNone(event)

    def test_direct_tun_and_selected_proxy_are_inherited_without_a_probe(self):
        for mode in ("direct", "tun", "auto"):
            with self.subTest(mode=mode):
                url = "http://127.0.0.1:17077" if mode == "auto" else ""
                maps.proxy_runtime._runtime.route = (mode, "offline", "local", url)
                result, _ = maps.capture("mock street", "route", [])
                if url:
                    self.assertEqual(result["proxy"]["server"], url)
                else:
                    self.assertEqual(result["args"], ["--no-proxy-server"])

    def test_profile_error_is_blocked_and_redacted(self):
        result, _ = maps.capture("mock street", "profile", [])
        self.assertTrue(result["blocked"])
        self.assertIn("专用会话正被占用", result["message"])
        self.assertNotIn("secret", str(result))

    def test_preserves_callers_profile_and_redirected_screenshot_directory(self):
        profile, shots = self.base / "chrome_profile", self.base / "截图隔离"
        with patch.object(maps.config, "CHROME_PROFILE_DIR", profile), patch.object(
                maps.config, "SHOTS_DIR", shots):
            result, _ = maps.capture("mock street", "paths", [])
        self.assertEqual(result, [str(profile.resolve()), str(shots.resolve())])

    def test_cancel_before_spawn(self):
        result, _ = maps.capture("mock street", "hang", [], cancelled=lambda: True)
        self.command.assert_not_called()
        self.assertEqual(result["maps_access"]["kind"], "stopped")

    def assert_child_exited(self):
        self.assertTrue(self.marker.exists())
        pid = int(self.marker.read_text())
        deadline = time.monotonic() + 2
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertFalse(_alive(pid))

    def test_cancel_kills_own_descendants_and_withholds_partial_shots(self):
        result, event = maps.capture(str(self.marker), "partial", [], timeout=8,
                                     cancelled=self.marker.exists)
        self.assertTrue(result["blocked"])
        self.assertEqual(result["maps_access"]["kind"], "stopped")
        self.assertEqual(event["kind"], "challenge")
        self.assert_child_exited()

    def test_hard_timeout_reaps_descendants_and_keeps_completed_angles(self):
        updates = []
        result, event = maps.capture(str(self.marker), "partial", [], timeout=3, progress=updates.append)
        self.assertEqual(result, ["front.png"])
        self.assertEqual(event["kind"], "challenge")
        self.assertIn("保留", updates[-1])
        event = json.loads((self.base / "maps_timings.jsonl").read_text())
        self.assertEqual(event["outcome"], "capture_timeout")
        self.assertEqual(event["shots"], 1)
        self.assertEqual(event["stages"][-1]["name"], "canvas_wait")
        self.assertAlmostEqual(sum(s["duration_s"] for s in event["stages"]), event["total_s"])
        self.assert_child_exited()

    def test_hard_timeout_blocks_empty_capture(self):
        result, _ = maps.capture(str(self.marker), "hang", [], timeout=.2)
        self.assertEqual(result["maps_access"]["kind"], "capture_timeout")
        self.assertTrue(result["blocked"])

    def test_abrupt_parent_exit_reaps_descendants(self):
        code = """
import os, sys
from pathlib import Path
from server import maps_capture_process as maps
marker = Path(sys.argv[1])
maps.config.DATA_DIR = marker.parent
maps.proxy_runtime._runtime.info.update(state='ready')
maps.proxy_runtime._runtime.route = ('direct', 'offline', 'local', '')
maps._command = lambda output: [sys.executable, '-c', sys.argv[2], str(output)]
def exit_after_child_started():
    if marker.exists() and marker.stat().st_size:
        os._exit(42)
maps.capture(str(marker), 'hang', [], timeout=8, cancelled=exit_after_child_started)
"""
        parent = subprocess.run([sys.executable, "-c", code, str(self.marker), _FAKE_WORKER],
                                timeout=15, cwd=maps.config.BASE_DIR)
        self.assertEqual(parent.returncode, 42)
        self.assert_child_exited()


if __name__ == "__main__":
    unittest.main()
