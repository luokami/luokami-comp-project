"""从本机只读查询来源状态，由使用者在正常浏览器里手工登录或验证。"""
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import subprocess
import sys
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from server.feed_sites import DOMAINS, LABELS


def service(path="/api/status"):
    """固定本机地址，不走系统代理、不跟随跳转。"""
    conn = HTTPConnection("127.0.0.1", 8000, timeout=3)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status == 200:
            result = json.loads(response.read(2_000_000))
            if isinstance(result, dict):
                return result
    except (OSError, ValueError, HTTPException):
        pass
    finally:
        conn.close()
    return {}


def idle(status):
    return (status.get("task_running") is False and status.get("recheck_running") is False
            and status.get("task_id") == "")


def describe(row):
    if not isinstance(row, dict):
        return "未启用"
    if row.get("manual_phase") in ("列表", "详情"):
        return row["manual_phase"] + "提示登录或验证"
    result = []
    for phase, issue, label in (("listing", "list_issue", "列表"), ("detail", "detail_issue", "详情")):
        state = str(row.get(phase, ""))
        note = str(row.get(issue, ""))
        if "冷却" in state:
            reason = "冷却中"
        elif "404" in note or "410" in note:
            reason = ("404" if "404" in note else "410") + " 页面不存在"
        elif "需要验证" in note or "登录" in note or "人工确认" in note:
            reason = "提示登录或验证"
        elif "访问受限" in state or "403" in note or "429" in note:
            reason = "访问受限，原因未确认"
        elif state in ("无结果", "近期已查", "未完成", "未核实", "索引未匹配"):
            reason = state
        else:
            continue
        result.append(label + reason)
    return "，".join(result) or "暂无验证提示"


def profile(key, phase):
    """与 pipeline 的列表生产线程、详情专属线程及 browser.new_listing_page 一致。"""
    if key not in DOMAINS or key in ("nai", "cimls") or phase not in ("d", "p", "s"):
        return None
    edge = key in ("loopnet", "cityfeet")
    base = "edge_profile_listings" if edge else "chrome_profile" if key == "crexi" else "chrome_profile_feeds"
    suffix = {"s": "_p", "p": "_p_" + key, "d": "" if key == "crexi" else "_d_" + key}[phase]
    return ("Edge" if edge else "Chrome"), ROOT / "data" / (base + suffix)


def executable(browser):
    app = ("Microsoft/Edge/Application/msedge.exe" if browser == "Edge"
           else "Google/Chrome/Application/chrome.exe")
    for name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if os.environ.get(name):
            path = Path(os.environ[name]) / app
            if path.is_file():
                return path
    return None


def available(directory):
    """只读进程检查，查询失败或项目配置不存在时不尝试启动该配置。"""
    if os.name != "nt" or not directory.is_dir() or directory.resolve() != directory:
        return False
    if any((directory / lock).exists() for lock in ("SingletonLock", "SingletonCookie", "lockfile")):
        return False
    cmd = r"""
    $ErrorActionPreference = 'Stop'
    $pattern = [regex]::Escape($env:VERIFY_PROFILE_NAME) + '(?=["\s/\\]|$)'
    foreach ($p in (Get-CimInstance Win32_Process -Filter "Name='chrome.exe' OR Name='msedge.exe'")) {
        if (!$p.CommandLine -or $p.CommandLine -match $pattern) {exit 1}
    }
    Write-Output 'FREE'
    """
    check = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd],
                           capture_output=True, timeout=12, creationflags=subprocess.CREATE_NO_WINDOW,
                           env=dict(os.environ, VERIFY_PROFILE_NAME=directory.name))
    return check.returncode == 0 and check.stdout.strip() == b"FREE"


def open_site(key, phase):
    url = "https://" + ("" if key == "nai" else "www.") + DOMAINS[key] + "/"
    selected = profile(key, phase)
    if selected:
        browser, directory = selected
        try:
            exe = executable(browser)
            if (exe and idle(service()) and available(directory)
                    and all(service(path).get("running") is False for path in (
                        "/api/address-evidence/status", "/api/photo-backfill-status",
                        "/api/history/correct-addresses/status")) and idle(service())):
                subprocess.Popen([str(exe), "--user-data-dir=" + str(directory), "--new-window", url])
                print(f"已请求用 {browser} 打开 {url}，配置 {directory.name}。")
                print("请自行在官网完成验证，再关闭该项目浏览器窗口后开始任务。验证结果由网站决定。")
                return
        except (OSError, subprocess.SubprocessError):
            pass
        print("任务运行中、配置占用或无法确认安全，未使用项目配置。")
    print("仅用普通浏览器查看官网，登录状态不会同步到采集任务。")
    if not webbrowser.open_new_tab(url):
        print("请在浏览器手动打开", url)


def main():
    sites = tuple(DOMAINS)
    while True:
        status = service()
        snapshot = status.get("last_sources" if idle(status) else "source_status")
        rows = snapshot.get("rows") if isinstance(snapshot, dict) else None
        print("\n人工验证 ·", "上一次任务" if idle(status) else "当前任务" if status else "未连接本机服务")
        for i, key in enumerate(sites, 1):
            note = describe(rows.get(key)) if isinstance(rows, dict) else "无任务状态"
            print(f"{i}. {LABELS[key]:20} {note}")
        value = input("选择站点编号打开官网，回车刷新，0 退出 > ").strip()
        if value == "0":
            return
        if value not in {str(i) for i in range(1, len(sites) + 1)}:
            continue
        key = sites[int(value) - 1]
        phase = "v"
        if key in ("nai", "cimls"):
            print("该来源通过公开接口读取，没有项目浏览器会话。")
        elif idle(status):
            print("仅选与采集相同的窗口。验证期间请勿开始任务。")
            phase = input("D 详情页，P 多来源多工人列表，S 单来源或单工人列表，V 普通查看，回车返回 > ").strip().lower()
            if phase not in ("d", "p", "s", "v"):
                continue
        else:
            print("服务状态未确认空闲，当前只能普通查看。需要项目登录时请在服务空闲后重新选择。")
        open_site(key, phase)


if __name__ == "__main__":
    try:
        main()
    except (EOFError, KeyboardInterrupt):
        pass
