"""请求诊断只使用临时文件及模拟响应，不启动浏览器。"""
import io
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import tests
from server import config, request_log as log
from server.steps import streetview as sv


class RequestLogTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=root, DB_PATH=root / "app.db"))
        self.path = root / "request_events.jsonl"

    def test_error_layer_and_http_priority(self):
        for status, expected in ((401, "auth401"), (403, "forbidden403"), (404, "not_found404"),
                                 (407, "proxy_auth407"), (429, "rate_limited429"), (503, "server5xx")):
            self.assertEqual(log.classify_error(result={"http_status": status, "blocked": True,
                                                        "message": "timeout"}), expected)
        for exc, expected in ((sv.httpx.ProxyError("403 Unsupported target"), "proxy_connect_403"),
                              (RuntimeError("CONNECT 403"), "proxy_connect_403"),
                              (RuntimeError("net::ERR_TUNNEL_CONNECTION_FAILED"), "proxy_connection"),
                              (sv.httpx.ProxyError("407 authentication required"), "proxy_auth407"),
                              (sv.httpx.ConnectError("getaddrinfo failed"), "dns"),
                              (sv.httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]"), "tls"),
                              (sv.PlaywrightTimeout("https://example.org/403"), "timeout"),
                              (sv.httpx.ReadError("reset"), "transport")):
            self.assertEqual(log.classify_error(exception=exc), expected)

    def test_safe_source_exception_fields_and_cache_flag(self):
        for name, code, expected in (
                ("ProxyError", "", "proxy_connection"), ("ConnectionError", "", "transport"),
                ("TimeoutError", "", "timeout"), ("ReadTimeout", "", "timeout"),
                ("SSLError", "", "tls"), ("gaierror", "", "dns"),
                ("Error", "ERR_NAME_NOT_RESOLVED", "dns"),
                ("Error", "ERR_TIMED_OUT", "timeout"),
                ("Error", "ERR_SSL_PROTOCOL_ERROR", "tls"),
                ("Error", "ERR_TUNNEL_CONNECTION_FAILED", "proxy_connection"),
                ("Error", "net::ERR_CONNECTION_RESET", "transport"),
                ("Error", "ERR_unsafe private", "source_error")):
            with self.subTest(name=name, code=code):
                result = {"status": "fail", "error_type": name, "network_code": code}
                event = log.record_event(stage="detail", result=result, from_cache=False)
                self.assertEqual(event["error_kind"], expected)
                self.assertFalse(event["from_cache"])
                self.assertNotIn("error_type", event)
                self.assertNotIn("network_code", event)
                self.assertEqual(log.classify_error(status=403, result=result), "forbidden403")
        self.assertTrue(log.record_event(stage="detail", from_cache=True)["from_cache"])

    def test_no_raw_secrets_in_log_or_observer(self):
        seen = []
        with log.context("task12", "cbre", 2736, seen.append):
            event = log.record_event(stage="detail", url="https://private:pw@www.cbre.com/token/private"
                                     "?auth=private#private", exception=ValueError("private"),
                                     result={"message": "private", "headers": {"secret": "private"}},
                                     unknown_field="private")
        self.assertEqual(seen, [event])
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), event)
        self.assertNotIn("private", json.dumps(event))
        self.assertRegex(event["sanitized_url"], r"^https://www\.cbre\.com/[0-9a-f]{16}$")
        self.assertEqual(log.record_event(stage="other")["task_id"], "")

    def test_concurrent_workers_and_bounded_rotation(self):
        def write(i):
            with log.context(f"task{i}", "crexi", i):
                log.record_event(stage="page", candidate_count=2)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(write, range(16)))
        rows = [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual({(r["task_id"], r["record_id"]) for r in rows},
                         {(f"task{i}", i) for i in range(16)})
        with patch.object(log, "_MAX_BYTES", 1):
            for n in range(4):
                write(n)
        self.assertEqual(len(list(self.path.parent.glob("request_events*"))), 3)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["record_id"], 3)

    def test_observer_and_disk_failure_are_isolated(self):
        observer = Mock(side_effect=RuntimeError("diskless"))
        with log.context(observer=observer), patch.object(log, "_write", side_effect=OSError("disk full")):
            result = log.record_event(stage="detail", result={"requires_verification": True,
                                      "http_status": 403}, url="https://[invalid-host/path")
        observer.assert_called_once()
        self.assertEqual(result["error_kind"], "forbidden403")
        self.assertTrue(result["requires_verification"])
        self.assertEqual(result["sanitized_url"], "")


class PhotoRequestTests(unittest.TestCase):
    def setUp(self):
        self.page = Mock()
        self.get = self.page.context.request.get
        self.save = Mock(return_value="front.jpg")
        self.stop = Mock(return_value=False)
        self.events = []
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.multiple(sv, new_page=lambda: self.page, safe_close=Mock(),
                                        stop_requested=self.stop, _save_photo=self.save,
                                        dedupe_photos=lambda paths: list(dict.fromkeys(paths))))
        self.enterContext(patch.object(log, "_write", side_effect=OSError("no space")))
        self.enterContext(log.context("trial", "cbre", 2736, self.events.append))

    @staticmethod
    def response(status=200, size=9000):
        r = Mock(status=status)
        r.body.return_value = b"x" * size
        return r

    def test_retries_and_duplicate_assets_do_not_inflate_valid_count(self):
        # 404 只影响单个资产，403/429 必须停止，不能继续请求下一张。
        self.get.side_effect = [self.response(502), self.response(), self.response(404), self.response()]
        photos = sv.download_photo_urls(["a", "b", "b", "c"], "r2736")
        self.assertEqual(photos, ["front.jpg"])
        requests, summary = self.events[:-1], self.events[-1]
        self.assertEqual([(r["attempt"], r["http_status"]) for r in requests],
                         [(1, 502), (2, 200), (1, 404), (1, 200)])
        self.assertTrue(all(e["stage"] == "photo_request" and e["source"] == "cbre"
                            and e["task_id"] == "trial" and e["record_id"] == 2736 for e in requests))
        self.assertEqual(requests[1]["bytes"], 9000)
        self.assertEqual(summary["stage"], "photo_summary")
        self.assertEqual([summary[k] for k in ("extracted_count", "request_count", "saved_count",
                                               "valid_count", "outcome")], [4, 4, 2, 1, "partial"])

    def test_no_urls_and_denied_image_are_distinct(self):
        self.assertEqual(sv.download_photo_urls([], "r2736"), [])
        self.assertEqual(self.events[-1]["error_kind"], "no_urls")
        self.assertEqual(self.events[-1]["request_count"], 0)
        self.get.return_value = self.response(403)
        self.assertEqual(sv.download_photo_urls(["asset"], "r2736"), [])
        self.assertEqual(self.events[-1]["error_kind"], "forbidden403")
        self.assertEqual(self.events[-1]["request_count"], 1)
        self.assertEqual(self.events[-1]["saved_count"], 0)
        self.save.assert_not_called()

    def test_http_200_may_still_have_no_usable_image(self):
        self.get.side_effect = [self.response(size=700), self.response(), self.response()]
        self.save.side_effect = [None, OSError("disk full")]
        self.assertEqual(sv.download_photo_urls(["a", "b", "c"], "r2736"), [])
        self.assertEqual([r["error_kind"] for r in self.events[:-1]],
                         ["too_small", "invalid_image", "save_failure"])
        self.assertEqual(self.events[-1]["valid_count"], 0)

    def test_stop_during_request_does_not_retry_or_count_success(self):
        def interrupted(*args, **kwargs):
            self.stop.return_value = True
            raise sv.PlaywrightTimeout("expired")
        self.get.side_effect = interrupted
        self.assertEqual(sv.download_photo_urls(["a"], "r2736"), [])
        self.assertTrue(self.events[-1]["cancelled"])
        self.assertEqual(self.events[-1]["request_count"], 1)
