"""本机代理候选发现。仅查询操作系统，候选必须经上层 HTTPS 验证后才能使用。"""
import ctypes
import ipaddress
import json
import os
import re
import socket
import struct
import subprocess
import sys
from urllib.parse import urlsplit


def _local_proxy(value: str) -> str:
    """系统代理只接受显式回环地址，不解析任意主机名或转发凭据。"""
    try:
        parsed = urlsplit(value if "://" in value else "http://" + value)
        if (parsed.scheme not in {"http", "https"} or not parsed.port
                or parsed.username is not None or parsed.path not in ("", "/")
                or parsed.query or parsed.fragment):
            return ""
        host = parsed.hostname
        if host == "localhost":
            host = "127.0.0.1"
        ip = ipaddress.ip_address(host)
        if not ip.is_loopback or "%" in host:
            return ""
        return f"{parsed.scheme}://{'[' + str(ip) + ']' if ip.version == 6 else ip}:{parsed.port}"
    except (ValueError, TypeError):
        return ""


def _parse_servers(raw: str) -> list[str]:
    entries = {}
    for part in raw.split(";"):
        key, sep, value = part.partition("=")
        if not sep:
            key, value = "all", part
        endpoint = _local_proxy(value.strip())
        if endpoint:
            entries[key.strip().lower()] = endpoint
    # https= 代表访问 HTTPS 站点时使用此代理，代理协议本身通常仍为 HTTP。
    return [entries[k] for k in ("https", "all", "http") if k in entries]


def _system_proxies() -> list[str]:
    import winreg

    try:
        path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            if winreg.QueryValueEx(key, "ProxyEnable")[0] == 1:
                raw = winreg.QueryValueEx(key, "ProxyServer")[0]
                if isinstance(raw, str):
                    return _parse_servers(raw)
    except OSError:
        pass
    return []


# Windows SDK ifmib.h 的 MIB_IFROW。仅需网卡索引、启用/运行状态和驱动描述。
_DWORD = ctypes.c_uint32


class _IfRow(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_wchar * 256), ("index", _DWORD),
        ("type_mtu_speed_addrlen", _DWORD * 4), ("physical", ctypes.c_ubyte * 8),
        ("admin", _DWORD), ("status", _DWORD), ("counters", _DWORD * 13),
        ("description_len", _DWORD), ("description", ctypes.c_char * 256),
    ]


_TUN_DRIVER = re.compile(
    r"wintun|wireguard|sing[ -]?(?:tun|box)|mihomo|clash|v2ray|hiddify|tun2socks|"
    r"openvpn|tap-windows|nekoray|nekobox|(?:^|[ _-])tun\d*(?:$|[ _-])", re.I,
)


def _route_interface(ip: str) -> int:
    addr = _DWORD.from_buffer_copy(socket.inet_aton(ip))
    index = _DWORD()
    if ctypes.windll.iphlpapi.GetBestInterface(addr, ctypes.byref(index)) == 0:
        return index.value
    return 0


def _active_tunnel(index: int) -> bool:
    api = ctypes.windll.iphlpapi
    row = _IfRow(index=index)
    if api.GetIfEntry(ctypes.byref(row)) or row.admin != 1 or row.status != 5:
        return False
    if _TUN_DRIVER.search(row.description.decode("ascii", "ignore")):
        return True
    # 一些客户端只自定义连接名称，驱动仍然显示通用 Tunnel。
    luid, alias = ctypes.c_uint64(), ctypes.create_unicode_buffer(257)
    return (not api.ConvertInterfaceIndexToLuid(index, ctypes.byref(luid))
            and not api.ConvertInterfaceLuidToAlias(ctypes.byref(luid), alias, len(alias))
            and bool(_TUN_DRIVER.search(alias.value)))


def tun_active() -> bool:
    """只查路由表，不发探测包。两半 IPv4 空间需同经活动隧道，防止残留网卡误识别。"""
    if sys.platform != "win32":
        return False
    try:
        index = _route_interface("104.16.0.1")
        return bool(index and index == _route_interface("151.101.1.1") and _active_tunnel(index))
    except (OSError, AttributeError):
        return False


# 固定的只读命令，不拼接配置或用户输入。只查已知客户端进程。
_OWNERS = r"""
$names = 'mihomo','verge-mihomo','verge-mihomo-alpha','clash','clash-win64','clash-win32',
    'clash-meta','clash.meta','clash-windows-amd64','clash.meta-windows-amd64','FlClashCore',
    'xray','v2ray','v2rayN','sing-box','sing_box','hiddify-core','nekoray_core','nekobox_core',
    'sslocal','shadowsocks','privoxy','gost','naive','hysteria','hysteria2'
$running = @(Get-Process -Name $names -ErrorAction SilentlyContinue)
$running | Select-Object Id,ProcessName | ConvertTo-Json -Compress
"""


def _owners() -> dict[int, str]:
    shell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                         r"System32\WindowsPowerShell\v1.0\powershell.exe")
    try:
        out = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", _OWNERS],
            capture_output=True, timeout=3, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        rows = json.loads(out.stdout or b"[]")
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    rows = rows if isinstance(rows, list) else [rows]
    return {row["Id"]: row["ProcessName"] for row in rows
            if isinstance(row, dict) and isinstance(row.get("Id"), int)
            and isinstance(row.get("ProcessName"), str) and row["ProcessName"]}


def _listeners(family, owners):
    # IP Helper 无需 CIM 权限。只读取 LISTENER 表，按进程号过滤，不连接任何端口。
    # tcpmib.h 中 MIB_TCP[6]ROW_OWNER_PID 的本地地址、端口、所有者。
    layout = struct.Struct("=4x4sI8xI" if family == socket.AF_INET else "=16s4xI28xI")
    size = _DWORD()
    data = None
    for _ in range(3):
        rc = ctypes.windll.iphlpapi.GetExtendedTcpTable(
            data, ctypes.byref(size), False, family, 3, 0)  # TCP_TABLE_OWNER_PID_LISTENER
        if rc == 122:  # ERROR_INSUFFICIENT_BUFFER，系统监听数量可能刚发生变化。
            data = ctypes.create_string_buffer(size.value)
            continue
        if rc or data is None:
            return
        count = _DWORD.from_buffer(data).value
        for n in range(count):
            addr, port, pid = layout.unpack_from(data, 4 + n * layout.size)
            if pid in owners:
                yield owners[pid], socket.inet_ntop(family, addr), socket.ntohs(port & 0xffff)
        return


def _software_proxies() -> list[tuple[str, str]]:
    owners = _owners()
    if not owners:
        return []
    candidates = []
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            rows = list(_listeners(family, owners))
        except (OSError, AttributeError, struct.error):
            continue
        for name, ip, port in rows:
            # 监听所有网卡时仍只访问回环地址。管理 API、SOCKS 等由上层 CONNECT 验证淘汰。
            if ip in ("::", "::1"):
                ip = "[::1]"
            elif ip == "0.0.0.0":
                ip = "127.0.0.1"
            url = _local_proxy(f"{ip}:{port}")
            if url:
                candidates.append((f"本机代理软件 {name}", url))
    return candidates


def discover() -> list[tuple[str, str]]:
    """按优先级返回 (来源, 代理 URL 或 tun)，不改系统和项目配置。"""
    if sys.platform != "win32":
        return []
    found = {url: "Windows 系统代理" for url in _system_proxies()}
    if tun_active():
        found["tun"] = "Windows TUN 路由"
    for source, url in _software_proxies():
        found.setdefault(url, source)
    return [(source, url) for url, source in found.items()]
