"""只用合成路由、进程与监听表，不依赖本机联网或代理配置。"""
import ctypes
import socket
import struct
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

from server import proxy_discovery as pd


@patch.object(sys, "platform", "win32")
class ProxyDiscoveryTests(unittest.TestCase):
    def test_system_per_protocol_and_single_server(self):
        self.assertEqual(pd._parse_servers("localhost:3210"), ["http://127.0.0.1:3210"])
        self.assertEqual(pd._parse_servers(
            "http=127.0.0.1:3210; https=[::1]:3211;socks=localhost:9001"),
            ["http://[::1]:3211", "http://127.0.0.1:3210"])

    def test_reject_external_or_invalid_and_no_credentials(self):
        for value in ("https://outside.invalid:3128", "192.168.0.1:5555",
                      "127.0.0.1:65536", "127.0.0.1:0", "localhost",
                      "http://name:pass@localhost:3128", "socks5://localhost:3128",
                      "http://localhost:80/pac", "[::1%lo]:1080", "[::1", "0.0.0.0:7890"):
            with self.subTest(value=value):
                self.assertEqual(pd._parse_servers(value), [])

    def test_disabled_system_proxy_does_not_use_stale_port(self):
        reg = MagicMock()
        with patch.dict(sys.modules, winreg=reg):
            reg.QueryValueEx.side_effect = [(0, 4), ("localhost:1234", 1)]
            self.assertEqual(pd._system_proxies(), [])
            self.assertEqual(reg.QueryValueEx.call_count, 1)
            reg.QueryValueEx.side_effect = [(1, 4), ("localhost:1234", 1)]
            self.assertEqual(pd._system_proxies(), ["http://127.0.0.1:1234"])
            reg.OpenKey.side_effect = PermissionError()
            self.assertEqual(pd._system_proxies(), [])

    def test_priority_and_deduplication(self):
        a, b = "http://127.0.0.1:3128", "http://127.0.0.1:7001"
        with patch.object(pd, "_system_proxies", return_value=[a, a]), \
                patch.object(pd, "tun_active", return_value=True), \
                patch.object(pd, "_software_proxies", return_value=[("X", a), ("Y", b)]):
            self.assertEqual(pd.discover(), [
                ("Windows 系统代理", a), ("Windows TUN 路由", "tun"), ("Y", b)])

    def test_tun_only_with_owner_lookup_timeout(self):
        with patch.object(pd, "_system_proxies", return_value=[]), \
                patch.object(pd, "tun_active", return_value=True), \
                patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("ps", 3)) as run:
            self.assertEqual(pd.discover(), [("Windows TUN 路由", "tun")])
            self.assertLessEqual(run.call_args.kwargs["timeout"], 5)

    def test_split_routes_and_no_default_route(self):
        with patch.object(pd, "_route_interface", side_effect=[11, 7, 0, OSError()]), \
                patch.object(pd, "_active_tunnel") as adapter:
            for _ in range(3):
                self.assertFalse(pd.tun_active())
            adapter.assert_not_called()

    def test_only_active_driver_or_alias(self):
        api = MagicMock()

        def load_row(pointer):
            row = ctypes.cast(pointer, ctypes.POINTER(pd._IfRow)).contents
            row.admin, row.status, row.description = 1, status, description
            return 0

        api.iphlpapi.GetIfEntry.side_effect = load_row
        api.iphlpapi.ConvertInterfaceIndexToLuid.return_value = 0
        api.iphlpapi.ConvertInterfaceLuidToAlias.side_effect = (
            lambda _, buf, size: setattr(buf, "value", alias) or 0)
        with patch.object(pd, "_route_interface", return_value=42), \
                patch.object(ctypes, "windll", api, create=True):
            for status, description, alias, expected in (
                    (5, b"sing-tun Tunnel", "default", True),
                    (5, b"WireGuard Tunnel", "VPN", True),
                    (5, b"Tunnel", "Mihomo", True),
                    (5, b"Tunnel", "tun0", True),
                    (1, b"Wintun Userspace Tunnel", "clash", False),
                    (5, b"Hyper-V Virtual Ethernet Adapter", "WSL", False)):
                with self.subTest(description=description, alias=alias):
                    self.assertEqual(pd.tun_active(), expected)

    def test_native_listener_owner_and_byte_order(self):
        api = MagicMock()

        def table(data, size, sort, family, kind, reserved):
            self.assertEqual(kind, 3)
            if data is None:
                ctypes.cast(size, ctypes.POINTER(pd._DWORD)).contents.value = 256
                return 122
            if family == socket.AF_INET:
                def row(ip, port, pid):
                    return struct.pack("=I4sIIII", 2, socket.inet_aton(ip),
                                       socket.htons(port), 0, 0, pid)
                result = [row("127.0.0.1", 123, 999), row("0.0.0.0", 8413, 88),
                          row("10.0.0.2", 8811, 88)]
            else:
                result = [struct.pack("=16sII16sIIII", bytes(16), 0, socket.htons(2201),
                                      bytes(16), 0, 0, 2, 88)]
            raw = struct.pack("=I", len(result)) + b"".join(result)
            data[:len(raw)] = raw
            return 0

        api.iphlpapi.GetExtendedTcpTable.side_effect = table
        command = subprocess.CompletedProcess([], 0, b'{"ProcessName":"xray","Id":88}')
        with patch.object(subprocess, "run", return_value=command), \
                patch.object(ctypes, "windll", api, create=True):
            self.assertEqual(pd._software_proxies(), [
                ("本机代理软件 xray", "http://127.0.0.1:8413"),
                ("本机代理软件 xray", "http://[::1]:2201")])
            api.iphlpapi.GetExtendedTcpTable.side_effect = None
            api.iphlpapi.GetExtendedTcpTable.return_value = 5
            self.assertEqual(pd._software_proxies(), [])

    def test_non_windows_no_local_discovery(self):
        with patch.object(sys, "platform", "linux"), patch.object(subprocess, "run") as run:
            self.assertEqual(pd.discover(), [])
            self.assertFalse(pd.tun_active())
            run.assert_not_called()
