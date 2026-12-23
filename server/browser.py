"""Playwright 浏览器共享层：持久化 Chrome 配置 + 截图 + 重试导航。

使用系统 Chrome（channel="chrome"）和持久化配置保留各站登录状态。
挂牌/查重配置按工人隔离；Maps 使用手动登录的专用配置，由采集入口全程串行。
"""
import ctypes
import os
import queue
import re
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import sync_playwright

from . import config, loaded_photos, proxy_runtime

# 每个线程各自持有 Playwright 驱动与 context：
#   Playwright Sync API 的对象绑定创建它的线程，跨线程用会直接报错；
#   而 Chrome 同一个 user-data-dir 不能同时被两个实例打开（实测报
#   "Opening in existing browser session"）。所以：
#   - 首个建上下文的线程用主配置目录（保留 LoopNet/Crexi 登录态）；
#   - 其余辅助查询线程用独立的 _aux 目录；Maps 另用固定专用目录逐次独占。
_tls = threading.local()
_lock = threading.Lock()
_aux = {"lanes": {}}    # 工人池：每个工人命名空间一条独立辅助线程（lane → (thread, queue)）

VIEWPORT = {"width": 1440, "height": 900}
_driver_lock = threading.Lock()


def _start_background_playwright():
    """Windows 只给当前工人的 Playwright 驱动分配私有桌面，保留真实有头渲染。"""
    if sys.platform != "win32":
        return sync_playwright().start()
    try:
        from playwright._impl import transport
    except ImportError:  # Playwright 旧版的管道模块名
        from playwright._impl import _transport as transport

    # Playwright 没有公开的 lpDesktop 参数。只在启动驱动的短窗口替换其路径解析器，
    # 其他线程（人工登录等）仍走原实现。锁不覆盖浏览器启动或页面导航。
    owner = threading.current_thread()
    selected = False
    with _driver_lock:
        original = transport.compute_driver_executable
        previous_owner = os.environ.get("PROPERTY_BROWSER_OWNER_PID")
        os.environ["PROPERTY_BROWSER_OWNER_PID"] = str(os.getpid())

        def command():
            nonlocal selected
            if threading.current_thread() is owner:
                selected = True
                return sys.executable, str(Path(__file__).with_name("browser_driver.py"))
            return original()

        transport.compute_driver_executable = command
        try:
            pw = sync_playwright().start()
        finally:
            transport.compute_driver_executable = original
            if previous_owner is None:
                os.environ.pop("PROPERTY_BROWSER_OWNER_PID", None)
            else:
                os.environ["PROPERTY_BROWSER_OWNER_PID"] = previous_owner
    if not selected:
        pw.stop()
        raise RuntimeError("当前 Playwright 未使用独立桌面启动器，已停止以免弹出浏览器")
    pw._private_desktop = True
    return pw


def _private_desktop():
    return getattr(getattr(_tls, "pw", None), "_private_desktop", False) is True


def _minimize_chrome_window(pids):
    """按进程号集合压制本程序启动的 Chrome 窗口（任务栏无图标 + 不接焦点）。

    pids：属于本程序启动的 Chrome 进程号集合（见 _profile_pids）。
    只按 pid 精确匹配，禁止"找不到 PID 就压所有 Chrome 窗口"的兜底——
    那会把用户自己开着的浏览器一并压下去。
    """
    if not hasattr(ctypes, "windll") or not pids:
        return
    user32 = ctypes.windll.user32
    hwnds = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def callback(hwnd, _):
        found_pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(found_pid))
        if found_pid.value in pids:
            cls = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, cls, 64)
            if cls.value == "Chrome_WidgetWin_1":
                hwnds.append(hwnd)
        return True

    user32.EnumWindows(callback, 0)
    _suppress_windows(hwnds)


# ---- 窗口压制常量与底层实现（供 pid 路径和"新进程实时路径"共用）----
_SWP_NOACTIVATE, _SWP_NOZORDER, _SWP_NOSIZE = 0x0010, 0x0004, 0x0001
_SWP_FRAMECHANGED, _SWP_HIDEWINDOW = 0x0020, 0x0080
_HWND_BOTTOM = 1
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080    # 工具窗口：不出现在任务栏
_WS_EX_APPWINDOW = 0x00040000    # 应用窗口：强制显示任务栏按钮
_WS_EX_NOACTIVATE = 0x08000000    # 不接收键盘焦点（点它也不抢）
_BACKGROUND_WINDOW_ARGUMENT = "--window-position=-32000,-32000"
_BACKGROUND_WINDOW_PATTERN = (r'(?:^|\s)(?:"' + _BACKGROUND_WINDOW_ARGUMENT
                              + r'"|' + _BACKGROUND_WINDOW_ARGUMENT + r')(?=\s|$)')


def _suppress_windows(hwnds) -> None:
    """把一组顶层窗口压成「任务栏无图标 + 系统层面不接焦点 + 彻底隐藏」。

    * TOOLWINDOW + 清除 APPWINDOW：任务栏按钮彻底消失（只加 TOOLWINDOW
      不清 APPWINDOW 时 Chrome 的按钮仍会残留）；
    * SetWindowPos 带 FRAMECHANGED|HIDEWINDOW：样式立即生效、任务栏立即
      移除按钮，窗口同时移出屏幕（不改变 Z 序、不抢焦点）；
    * SW_HIDE 兜底：配合"禁用后台渲染节流"参数，隐藏后街景照常渲染。
    """
    if not hasattr(ctypes, "windll"):
        return
    user32 = ctypes.windll.user32
    for hwnd in hwnds:
        # Shell 必须在原来的 APPWINDOW 样式下收到隐藏通知，否则旧按钮可能残留。
        try:
            user32.ShowWindow(hwnd, 0)
        except Exception:
            pass
        try:
            info = _FlashWindowInfo(ctypes.sizeof(_FlashWindowInfo), hwnd, 0, 0, 0)
            user32.FlashWindowEx(ctypes.byref(info))  # FLASHW_STOP：清除红色闪烁请求。
        except Exception:
            pass
        try:
            ex = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
            user32.SetWindowLongW(
                hwnd, _GWL_EXSTYLE,
                (ex & ~_WS_EX_APPWINDOW) | _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE)
        except Exception:
            pass
        try:
            user32.SetWindowPos(hwnd, _HWND_BOTTOM, -32000, -32000, 0, 0,
                                _SWP_NOACTIVATE | _SWP_NOZORDER | _SWP_NOSIZE |
                                _SWP_FRAMECHANGED | _SWP_HIDEWINDOW)
        except Exception:
            pass
        try:
            user32.ShowWindow(hwnd, 0)
        except Exception:
            pass


class _FlashWindowInfo(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("hwnd", ctypes.c_void_p),
                ("dwFlags", ctypes.c_uint), ("uCount", ctypes.c_uint),
                ("dwTimeout", ctypes.c_uint)]


def _chrome_windows() -> list:
    """枚举所有 Chrome 主窗口（类名 Chrome_WidgetWin_1），纯 Win32、微秒级。"""
    if not hasattr(ctypes, "windll"):
        return []
    user32 = ctypes.windll.user32
    out = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def cb(hwnd, _):
        cls = ctypes.create_unicode_buffer(64)
        try:
            user32.GetClassNameW(hwnd, cls, 64)
            if cls.value == "Chrome_WidgetWin_1":
                out.append(hwnd)
        except Exception:
            pass
        return True

    user32.EnumWindows(cb, 0)
    return out


_kernel32 = getattr(ctypes, "windll", None) and ctypes.windll.kernel32
_proc_born_cache: dict = {}


def _proc_create_time(pid: int) -> float:
    """进程创建时间（epoch 秒）：Win32 API 直查，微秒级。

    PowerShell 查一条命令行要 ~1s——这正是窗口"空窗期"的长度；用
    GetProcessTimes 则毫秒级完成，是消除空窗期的关键。
    """
    if not _kernel32 or not pid:
        return 0.0
    if pid in _proc_born_cache:
        return _proc_born_cache[pid]
    h = _kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return 0.0
    try:
        ct, et, kt, ut = (ctypes.c_ulonglong() for _ in range(4))
        ok = _kernel32.GetProcessTimes(h, ctypes.byref(ct), ctypes.byref(et),
                                       ctypes.byref(kt), ctypes.byref(ut))
        t = ((ct.value - 116444736000000000) / 10_000_000) if ok else 0.0
        _proc_born_cache[pid] = t
        return t
    finally:
        _kernel32.CloseHandle(h)


def _profile_pattern(profile_dir):
    """完整参数边界，避免主目录匹配 _w2 或 _p_cbre 等并行配置。"""
    path = re.escape(str(profile_dir))
    return (r'(?:^|\s)(?:"--user-data-dir=' + path + r'"|--user-data-dir="'
            + path + r'"|--user-data-dir=' + path + r')(?=\s|$)')


def _kill_stale_profile_chrome(profile_dir: str) -> None:
    """杀掉仍占用该配置目录的残留 Chrome/Chromium 进程。

    场景：上次任务异常终止后，Chrome 进程还活着并锁着 user-data-dir，
    下次启动报 "Opening in existing browser session"。只按命令行里的
    配置目录路径精确匹配，不影响用户自己开着的浏览器。"""
    if not hasattr(subprocess, "run"):
        return
    d = _profile_pattern(profile_dir).replace("'", "''")
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
          f"Where-Object {{ $_.CommandLine -match '{d}' -and "
          f"$_.CommandLine -match '{_BACKGROUND_WINDOW_PATTERN}' }} | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, timeout=25,
                       creationflags=subprocess.CREATE_NO_WINDOW)
        time.sleep(1.5)          # 等文件锁释放
    except Exception:
        pass


def _is_profile_locked_error(e: Exception) -> bool:
    s = str(e)
    return "Opening in existing browser session" in s or "user data directory is already in use" in s


def _profile_pids(profile_dir: str) -> set:
    """按命令行里的 --user-data-dir 找出本配置目录的 Chrome 进程号。

    Playwright 的 Browser 对象不暴露 pid（实测 context.browser.pid 直接
    AttributeError，异常被吞后 pid 恒为 None，看护线程一直在空转）——
    所以只能从进程命令行反查：Chrome 主进程必带 --user-data-dir 参数。
    每个 context 只查一次（结果缓存在 context._our_pids 上）。
    """
    d = _profile_pattern(profile_dir).replace("'", "''")
    ps = ("Get-CimInstance Win32_Process -ErrorAction Stop -Filter \"Name='chrome.exe' OR Name='msedge.exe'\" | "
          f"Where-Object {{ $_.CommandLine -match '{d}' -and "
          f"$_.CommandLine -match '{_BACKGROUND_WINDOW_PATTERN}' }} | "
          "Select-Object -ExpandProperty ProcessId")
    try:
        result = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                             capture_output=True, encoding="utf-8", errors="replace", timeout=30,
                             creationflags=subprocess.CREATE_NO_WINDOW)
        if isinstance(getattr(result, "returncode", None), int) and result.returncode:
            return set()
        out = result.stdout
        return {int(x) for x in out.split() if x.strip().isdigit()}
    except Exception:
        return set()


def _all_profile_pids() -> dict:
    """一条 PowerShell 查出所有 chrome.exe 的 pid+命令行，按配置目录分组。

    旧版 _pid_refresh_loop 每个目录发一条 PowerShell、10s 轮流刷新：目录一多，
    一轮要十几秒，新开窗口长时间没人压——任务栏图标反复出现、焦点被抢的
    窗口期就是这么来的。改成一次查全部、按命令行里的 user-data-dir 完整参数归组，
    3s 一轮，任何新窗口最多 3s 内被压住。查询失败抛异常、由调用方保留旧缓存。
    """
    with _watchdog_lock:
        dirs = [str(d) for d in _profile_registry]
    if not dirs:
        return {}
    # Windows PowerShell 默认输出编码随系统语言变化。两端约定 UTF-8，保留中文路径。
    ps = ("[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
          "Get-CimInstance Win32_Process -ErrorAction Stop -Filter \"Name='chrome.exe' OR Name='msedge.exe'\" | "
          "ForEach-Object { $_.ProcessId.ToString() + '|' + $_.CommandLine }")
    result = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                         capture_output=True, encoding="utf-8", errors="replace", timeout=30,
                         creationflags=subprocess.CREATE_NO_WINDOW)
    if isinstance(getattr(result, "returncode", None), int) and result.returncode:
        raise RuntimeError("browser process scan failed")
    out = result.stdout
    mapping: dict = {}
    for line in out.splitlines():
        if "|" not in line:
            continue
        pid_s, cmd = line.split("|", 1)
        # 人工登录工具也会使用同一 profile，只有后台窗口参数才加入隐藏看护。
        if not re.search(_BACKGROUND_WINDOW_PATTERN, cmd):
            continue
        try:
            pid = int(pid_s.strip())
        except ValueError:
            continue
        for d in dirs:
            if re.search(_profile_pattern(d), cmd, re.I):
                mapping.setdefault(d, set()).add(pid)
                break
    return mapping


# ---------- 全局常驻看护 ----------
# 单次 context 只看护 ~20s：Aux 道浏览器可能在任务开始几分钟后才首次启动、
# Chrome 崩溃后自愈重启、页内弹窗晚出现——这些"晚到的窗口"没人压，实测
# 仍会抢焦点。改为：登记配置目录，已识别窗口由常驻线程每 0.4s 巡检，
# 新进程号另行查询，工具窗口 + 不激活 + 隐藏。
_profile_registry: set = set()
_active_edge: set = set()
_watchdog_lock = threading.Lock()
_watchdog_started = False


def _note_profile(profile_dir) -> None:
    global _watchdog_started
    with _watchdog_lock:
        _profile_registry.add(str(profile_dir))
        if not _watchdog_started:
            _watchdog_started = True
            threading.Thread(target=_watchdog_loop, daemon=True,
                             name="chrome-focus-watchdog").start()
            threading.Thread(target=_pid_refresh_loop, daemon=True,
                             name="chrome-pid-refresher").start()


# dir → 该配置目录当前的全部 Chrome 进程号（快循环只读，慢循环写）
_pid_cache: dict = {}


def _watchdog_loop():
    """快循环：纯 Win32 压制，0.4s 一轮，**绝不在循环里跑 PowerShell**。

    旧版把 PowerShell 进程号刷新和压制串在一个循环里：6 个浏览器实例时
    光刷新就要 5~10s，新窗口长时间没人压——实测这正是任务栏图标反复出现、
    焦点被反复抢走的元凶。现在压制用缓存进程号（毫秒级），进程号由
    _pid_refresh_loop 每 3s 单独刷新。
    """
    while True:
        with _watchdog_lock:
            snapshot = {d: p for d, p in _pid_cache.items() if p}
        for _d, pids in snapshot.items():
            try:
                _minimize_chrome_window(pids)
            except Exception:
                pass
        time.sleep(0.4)


def _pid_refresh_loop():
    """慢循环：每 3s 用一条 PowerShell 刷新所有配置目录的 Chrome 进程号。

    查询失败（PowerShell 偶发超时/被杀）时保留上一轮缓存，不中断压制——
    宁可压着旧 pid，也不能让看护空转漏掉新窗口。
    """
    while True:
        try:
            _refresh_profile_pids()
        except Exception:
            pass
        time.sleep(3)


def _refresh_profile_pids():
    # 查询期间可能启动了新 context。只替换未被启动线程更新过的旧缓存。
    with _watchdog_lock:
        before = {d: _pid_cache.get(d) for d in _profile_registry}
    mapping = _all_profile_pids()
    with _watchdog_lock:
        for d, previous in before.items():
            if _pid_cache.get(d) is previous:
                _pid_cache[d] = mapping.get(d, set())


def _minimize_context(context, profile_dir=None):
    """只看护该 context 的完整配置目录，不按启动时间推断窗口归属。"""
    if _private_desktop():
        return
    pids = getattr(context, "_our_pids", None)
    with _watchdog_lock:
        previous = _pid_cache.get(str(profile_dir)) if profile_dir else None
    if not pids and profile_dir:
        pids = _profile_pids(str(profile_dir))
        try:
            context._our_pids = pids
        except Exception:
            pass
    if profile_dir:
        _note_profile(profile_dir)
        with _watchdog_lock:
            if pids and (not _pid_cache.get(str(profile_dir)) or _pid_cache.get(str(profile_dir)) is previous):
                _pid_cache[str(profile_dir)] = pids
            pids = _pid_cache.get(str(profile_dir), pids)
    _minimize_chrome_window(pids)

    # 弹出的新标签/新窗口也立即压住（popup 会开新 OS 窗口并抢前台）。
    # 每个 context 只注册一次，避免 new_page 反复叠加监听。
    if not getattr(context, "_popup_hook", False):
        try:
            context._popup_hook = True
            def hide_page(_page):
                with _watchdog_lock:
                    current = _pid_cache.get(str(profile_dir), pids)
                _minimize_chrome_window(current)
            context.on("page", hide_page)
        except Exception:
            pass


def _state():
    if not hasattr(_tls, "pw"):
        _tls.pw = None
        _tls.context = None
    return _tls


def _profile_dir():
    """按线程命名空间取配置目录：主配置保留 LoopNet/Crexi 登录态，
    辅助线程用 _aux，工人池每个工人再用 _wN 后缀隔离。

    同一个 user-data-dir 不允许两个 Chrome 实例同时打开
    （实测报 "Opening in existing browser session"），所以必须分开目录。
    """
    name = config.CHROME_PROFILE_DIR.name
    ns = getattr(_tls, "ns", "") or ""
    if getattr(_tls, "role", "main") == "aux":
        return config.CHROME_PROFILE_DIR.parent / f"{name}{ns}_aux"
    return config.CHROME_PROFILE_DIR.parent / f"{name}{ns}"


def set_worker_ns(ns: str):
    """为当前线程设置工人命名空间（工人池配置目录隔离用）。

    "" = 工人1（沿用主配置 chrome_profile，带 Crexi 登录态）；
    "_w2"/"_w3"… = 后续工人，各自用 chrome_profile_wN / chrome_profile_wN_aux
    等独立目录，绝不允许两个 Chrome 同时打开同一个 user-data-dir。
    """
    _tls.ns = ns or ""


def _stop_pw():
    """停掉本线程的 Playwright 驱动（node 子进程），失败也不抛。"""
    st = _state()
    if st.pw is None:
        return
    try:
        st.pw.stop()
    except Exception:
        pass
    st.pw = None


def _launch(profile_dir, **extra):
    try:
        ctx = _state().pw.chromium.launch_persistent_context(str(profile_dir), **extra)
        _harden_context(ctx)
        return ctx
    except Exception as e:
        if _is_profile_locked_error(e):
            # 上次任务残留的 Chrome 还锁着配置目录 → 精确清理后重试一次
            _kill_stale_profile_chrome(str(profile_dir))
            ctx = _state().pw.chromium.launch_persistent_context(str(profile_dir), **extra)
            _harden_context(ctx)
            return ctx
        raise


def _launch_watching_new_windows(launch, profile_dir):
    """启动阶段也只压制完整配置目录匹配的项目进程，禁止按出生时间猜测。"""
    if _private_desktop():
        # 任务中断时仍需要按目录定位并清理；不用在当前桌面轮询其他窗口。
        with _watchdog_lock:
            _profile_registry.add(str(profile_dir))
        return launch()
    _note_profile(profile_dir)
    stop = threading.Event()

    def pre():
        if not hasattr(ctypes, "windll"):
            return
        while not stop.is_set():
            try:
                with _watchdog_lock:
                    previous = _pid_cache.get(str(profile_dir))
                pids = _profile_pids(profile_dir)
                if pids:
                    with _watchdog_lock:
                        if stop.is_set():
                            return
                        if not _pid_cache.get(str(profile_dir)) or _pid_cache.get(str(profile_dir)) is previous:
                            _pid_cache[str(profile_dir)] = pids
                        else:
                            pids = _pid_cache.get(str(profile_dir), set())
                    _minimize_chrome_window(pids)
            except Exception:
                pass
            stop.wait(0.15)

    threading.Thread(target=pre, daemon=True).start()
    try:
        return launch()
    finally:
        stop.set()


def _launch_hidden(profile_dir, **extra):
    """后台启动，并按已验证的项目配置目录看护窗口。"""
    return _launch_watching_new_windows(lambda: _launch(profile_dir, **extra), profile_dir)


def _forget_maps_profile(profile_dir):
    """仅在 Maps context 已关闭（或未启动成功）后解除该目录的看护。"""
    with _watchdog_lock:
        _profile_registry.discard(str(profile_dir))
        _pid_cache.pop(str(profile_dir), None)


def new_maps_page():
    """在用户手动登录的 Maps 专用会话中开页；调用方须全程串行并关闭。

    Maps 不复用 listing context，不改网站 API/自动化标记，不强制 GPU 后端。
    每次采集独占同一个固定目录，关闭整个 context 后才把它交给下一工人。
    目录占用时不杀浏览器、不重试，也不退回其他浏览器或未登录配置。
    """
    profile_dir = config.CHROME_PROFILE_DIR.parent / "chrome_profile_maps_manual"
    if not profile_dir.is_dir():
        raise RuntimeError("Google Maps 专用会话尚未准备，请先在项目专用 Chrome 完成手动登录")
    options = dict(
        channel="chrome", headless=False, viewport=VIEWPORT, locale="en-US", timeout=20000,
        args=[_BACKGROUND_WINDOW_ARGUMENT,
              "--disable-background-timer-throttling",
              "--disable-backgrounding-occluded-windows",
              "--disable-renderer-backgrounding",
              "--disable-features=CalculateNativeWinOcclusion"],
    )
    remaining = _read_remaining()
    if remaining is not None:
        options["timeout"] = max(1, min(20000, int(remaining * 1000)))
    proxy_runtime.configure_browser(options)
    st = _state()
    if st.pw is None:
        st.pw = _start_background_playwright()
    ctx = None
    try:
        ctx = _launch_watching_new_windows(
            lambda: st.pw.chromium.launch_persistent_context(str(profile_dir), **options),
            profile_dir,
        )
        _minimize_context(ctx, profile_dir)
        page = ctx.new_page()
        # 持久会话可能已有 Maps 离线 worker；仅 service_workers="block"
        # 仍实测返回 fromServiceWorker 的缓存离线页。只旁路本页的 worker，
        # 不删除登录资料、缓存或注册，不改网站脚本/自动化标记。
        cdp = ctx.new_cdp_session(page)
        cdp.send("Network.enable")
        cdp.send("Network.setBypassServiceWorker", {"bypass": True})
        page._maps_cdp = cdp
        page._maps_owned_context = ctx
        page._maps_profile_dir = profile_dir
        return page
    except Exception as exc:
        if ctx is not None:
            try:
                ctx.close()
            except Exception as close_error:
                # 关闭失败时保留看护登记，不能假装磁盘会话已释放。
                raise RuntimeError("Google Maps 页面准备失败，且专用浏览器关闭失败，未继续采集") from close_error
        _forget_maps_profile(profile_dir)
        locked = _is_profile_locked_error(exc) or any(
            marker in str(exc).lower() for marker in ("processsingleton", "singletonlock")
        )
        if locked:
            raise RuntimeError("Google Maps 专用会话正被占用，请先关闭 Maps 专用 Chrome 窗口后重试；程序不会关闭人工窗口") from exc
        raise


def close_maps_page(page):
    """只关闭该 Maps 页独占的 context；失败向上传播，不影响 listing/驱动。"""
    ctx = getattr(page, "_maps_owned_context", None)
    if ctx is None:
        return
    ctx.close()
    page._maps_cdp = None
    page._maps_owned_context = None
    _forget_maps_profile(page._maps_profile_dir)


def _harden_context(ctx):
    """页面级防弹窗 + 防抢焦点：中和一切会新开窗口/弹对话框/抢焦点的 API。

    商业地产站（CommercialCafe/CommercialSearch/CityFeet 家族）广告弹窗很多，
    每个弹窗 = 一个新 OS 窗口 = 抢一次前台 + 任务栏闪烁。在页面脚本层直接：
    * window.open / window.focus / window.blur 废掉（弹窗不产生、页面不抢焦点）；
    * alert / confirm / prompt / print 废掉（原生模态对话框一弹就抢键盘焦点、
      阻塞执行，是"任务一跑就打不了字"的主因之一）；
    * 兜底：若仍有绕过脚本层的原生 dialog，Playwright 层自动 accept 关掉。
    我们的页面全部用 page.goto 导航，不受影响。"""
    try:
        ctx.add_init_script(
            "window.open = function(){return null;};\n"
            "window.focus = function(){};\n"
            "window.blur = function(){};\n"
            "window.alert = function(){};\n"
            "window.confirm = function(){return true;};\n"
            "window.prompt = function(){return null;};\n"
            "window.print = function(){};\n"
            # Playwright 驱动会留下 navigator.webdriver=true 痕迹，OpenCorporates /
            # Cloudflare 的"确认你是有真人浏览器"闸门会因此不放行。这里抹掉它
            # （只影响检测标记，不改变任何页面行为）。
            "try{Object.defineProperty(navigator,'webdriver',{get:()=>undefined});}catch(e){}")
        ctx.on("dialog", lambda d: (d.accept() if d.type != "beforeunload"
                                    else d.dismiss()))
    except Exception:
        pass


def _alive() -> bool:
    """探测本线程连接是否存活：事件循环已关闭或 dispatcher fiber 已死 → 必断。"""
    ctx = _state().context
    if ctx is None:
        return False
    try:
        if ctx._loop.is_closed() or ctx._dispatcher_fiber.dead:
            return False
        return True
    except Exception:
        return False


def _reset():
    """丢弃本线程失效的 context 与驱动，回到干净状态。

    必须连 st.extra（其它配置目录的 Chrome）一起清掉：pw.stop() 会连带杀掉
    这些浏览器，Python 侧的 ctx 对象就变成僵尸——再用它 new_page() 会抛
    "Event loop is closed! Is Playwright already stopped?"（实测任务中途崩过）。
    """
    st = _state()
    for ctx in list((getattr(st, "extra", {}) or {}).values()):
        try:
            ctx.close()
        except Exception:
            pass
    st.extra = {}
    if st.context is not None:
        try:
            st.context.close()
        except Exception:
            pass
        st.context = None
    _stop_pw()


def _launch_kw(background=False, **extra):
    """统一的启动参数（有头 + 关自动翻译 + 关自动化标记）。

    Windows 采集任务运行在独立桌面，保留真实浏览器、Cookie 和截图。
    人工登录工具不传 background，仍会正常显示窗口。

    Translate* 必须关掉：Crexi / CityFeet 等站会被 Chrome 自动翻译成中文，
    页面文案变成「每平方英尺/月 x 美元」，所有英文标签/价格正则都会失效。
    """
    args = ["--disable-blink-features=AutomationControlled",
            "--lang=en-US",
            # ChromeWhatsNew：关"Chrome 新功能"弹页；Translate* 关自动翻译
            # （Crexi/CityFeet 被翻译后英文标签/价格正则全部失效）
            "--disable-features=Translate,TranslateUI,ChromeWhatsNew",
            "--disable-translate",
            "--enable-gpu",
            "--ignore-gpu-blocklist",
            "--use-angle=d3d11",
            # 防焦点窃取：工人池为每个工人/生产者开全新配置目录，Chrome
            # 首次启动的欢迎页、崩溃恢复气泡、默认浏览器询问都会把自己弹到
            # 前台抢走键盘焦点——全部关掉（实测抢焦点主因）
            "--no-first-run",
            "--no-default-browser-check",
            "--hide-crash-restore-bubble",
            "--disable-session-crashed-bubble",
            "--disable-crash-reporter"]
    if background:
        # 保留有头渲染以支持 Google Maps/WebGL。后台参数也用于区分人工登录窗口。
        args.extend([_BACKGROUND_WINDOW_ARGUMENT,
                     # 窗口隐藏/移出屏幕后 Chrome 会判定"被遮挡/后台"而暂停
                     # 渲染与定时器（街景 WebGL 会停 → 截图黑屏）。禁用这些
                     # 节流/遮挡检测，让隐藏窗口照常渲染，彻底隐藏也不黑屏。
                     "--disable-background-timer-throttling",
                     "--disable-backgrounding-occluded-windows",
                     "--disable-renderer-backgrounding",
                     "--disable-features=CalculateNativeWinOcclusion"])
    kw = dict(headless=False, viewport=VIEWPORT, locale="en-US", args=args)
    remaining = _read_remaining()
    if remaining is not None:
        kw["timeout"] = max(1, min(20000, int(remaining * 1000)))
    proxy_runtime.configure_browser(kw)
    kw.update(extra)
    return kw


MAX_READ_ATTEMPTS = 3
DETAIL_READ_SECONDS = 90.0
LOCK_WAIT_SECONDS = 360.0


class ReadDeadlineExceeded(RuntimeError):
    pass


class NetworkRecoveryFailed(RuntimeError):
    """连接故障且网络未能恢复。仅保留安全的错误码，不转发浏览器原文。"""

    def __init__(self, error=None):
        super().__init__("网络连接失败，未能完成读取")
        self.network_code = next((code for code in proxy_runtime._NETWORK_ERRORS
                                  if code in str(error)), None)


def _read_remaining():
    scope = getattr(_tls, "read_scope", None)
    if not scope or scope.get("paused"):
        return None
    remaining = scope["deadline"] - time.monotonic()
    if remaining <= 0:
        raise ReadDeadlineExceeded("详情补抓超过时间预算，保留为待重试")
    return remaining


def report_read_phase(message):
    scope = getattr(_tls, "read_scope", None)
    if scope and scope.get("report"):
        scope["report"](message)


@contextmanager
def read_scope(report, timeout=DETAIL_READ_SECONDS):
    """同线程读取预算；不重放写库/AI调用。合法站点冷却单独计时。"""
    previous = getattr(_tls, "read_scope", None)
    scope = {"deadline": time.monotonic() + timeout, "clock": time.monotonic,
             "report": report, "paused": False}
    _tls.read_scope = scope
    try:
        yield scope
    finally:
        _tls.read_scope = previous


@contextmanager
def read_wait(label, seconds, *, announce=True):
    scope = getattr(_tls, "read_scope", None)
    if not scope:
        yield
        return
    _read_remaining()
    start = time.monotonic()
    paused = scope.get("paused", False)
    scope.update(paused=True, wait_label=label, wait_until=start + seconds)
    if announce:
        report_read_phase(f"{label}，剩余约 {seconds:.0f} 秒（保留站点限速）")
    try:
        yield
    finally:
        scope["deadline"] += time.monotonic() - start
        scope["paused"] = paused
        scope.pop("wait_label", None)
        scope.pop("wait_until", None)


@contextmanager
def cooperative_lock(lock, label, cancelled=None, *, timeout=None):
    limit = LOCK_WAIT_SECONDS if timeout is None else timeout
    end = time.monotonic() + limit
    acquired = False
    next_notice = 0.0
    # 排队与实际读取分开计时；不会因另一工人的合法限流耗掉本工人的读取预算。
    with read_wait(label, limit, announce=False):
        while not acquired:
            if (cancelled and cancelled()) or (not cancelled and stop_requested()):
                raise RuntimeError("任务已停止，结束等待")
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise ReadDeadlineExceeded("详情请求排队超时，保留为待重试")
            acquired = lock.acquire(timeout=min(0.2, remaining))
            if not acquired and time.monotonic() >= next_notice:
                report_read_phase(f"{label}，已等待 {limit - max(0, end - time.monotonic()):.0f} 秒")
                next_notice = time.monotonic() + 5
    try:
        if (cancelled and cancelled()) or (not cancelled and stop_requested()):
            raise RuntimeError("任务已停止，结束等待")
        _read_remaining()
        yield
    finally:
        lock.release()


def navigation_timeout(requested=25000):
    remaining = _read_remaining()
    return requested if remaining is None else max(1, min(requested, 25000, int(remaining * 1000)))


def _sync_route():
    """只由所属线程关闭旧会话，持久化目录和登录态不变。"""
    remaining = _read_remaining()
    report_read_phase("等待网络就绪（本次最多60秒）")
    ready = proxy_runtime.wait_ready() if remaining is None else proxy_runtime.wait_ready(timeout=min(remaining, 60))
    if not ready:
        raise RuntimeError("网络恢复超时或任务已停止，当前读取未完成")
    st = _state()
    version = proxy_runtime.generation()
    if getattr(st, "route_version", version) != version:
        close_current()
    st.route_version = version
    return version


def note_navigation_error(exc):
    if proxy_runtime.network_error(exc):
        _tls.navigation_error = exc
        return True
    return False


def read_with_recovery(read):
    """只重放当前页面的读取，不重放入库、计费或整条候选处理。"""
    retried_version = None
    attempts = 0
    while True:
        _read_remaining()
        attempts += 1
        report_read_phase(f"读取详情内容（第 {attempts}/{MAX_READ_ATTEMPTS} 次）")
        version = _sync_route()
        _tls.navigation_error = None
        try:
            result = read()
        except Exception as exc:
            if not proxy_runtime.network_error(exc):
                raise
            result = None
            _tls.navigation_error = exc
        error = _tls.navigation_error
        if isinstance(result, dict) and (result.get("blocked")
                                        or re.search(r"\bHTTP\s*(401|403|429)\b", str(result.get("message", "")))):
            return result
        _read_remaining()
        if isinstance(result, dict) and result.get("status") == "pass":
            return result
        if isinstance(result, list) and result:
            return result
        if not error and isinstance(result, dict) and result.get("status") != "pass":
            error = result.get("message")
        if not error or not proxy_runtime.network_error(error):
            return result
        if attempts >= MAX_READ_ATTEMPTS or retried_version == version:
            if isinstance(result, dict) and result.get("status") == "fail":
                code = re.search(r"\bnet::ERR_[A-Z_]+\b", str(result.get("message", "")))
                if code:
                    return {**result, "retryable": False, "message": f"站点连接失败（{code[0]}）"}
            raise RuntimeError("读取重试预算已用尽，当前页面待重试")
        remaining = _read_remaining()
        recovered = (proxy_runtime.recover(error, version) if remaining is None
                     else proxy_runtime.recover(error, version, timeout=remaining))
        if not recovered:
            if result is not None and not _tls.navigation_error:
                return result
            raise NetworkRecoveryFailed(error) from None
        # 同一路由只额外重读一次；路由变化也受总次数约束。
        if proxy_runtime.generation() == version:
            retried_version = version


def new_listing_page():
    """LoopNet 和 CityFeet 使用项目独立的 Edge 会话，不读取个人浏览器数据。"""
    try:
        return new_page_in("edge_profile_listings", standard_edge=True)
    except Exception as exc:
        # 仅浏览器未安装时兼容原有部署。站点返回拒绝时不更换浏览器重试。
        if "distribution 'msedge' is not found" not in str(exc).lower():
            raise
        return new_page_in("chrome_profile_feeds")


def _hide_edge_context(context, profile_dir):
    """按项目完整配置路径定位 Edge，不按窗口标题或启动时间隐藏个人浏览器。"""
    if _private_desktop() or not profile_dir:
        return
    if getattr(context, "_hidden_profile", None) == str(profile_dir):
        with _watchdog_lock:
            context._hidden_pids = _pid_cache.get(str(profile_dir), context._hidden_pids)
        _minimize_chrome_window(context._hidden_pids)
        return
    context._hidden_profile = str(profile_dir)
    _note_profile(profile_dir)
    with _watchdog_lock:
        previous = _pid_cache.get(str(profile_dir))
    pids = _profile_pids(profile_dir)
    with _watchdog_lock:
        if pids and (not _pid_cache.get(str(profile_dir)) or _pid_cache.get(str(profile_dir)) is previous):
            _pid_cache[str(profile_dir)] = pids
        context._hidden_pids = _pid_cache.get(str(profile_dir), pids)
    pids = context._hidden_pids
    _minimize_chrome_window(pids)
    context.on("page", lambda page: _hide_edge_context(context, profile_dir))


def new_page_in(profile_name: str, *, standard_edge: bool = False):
    """在**指定配置目录**里开一个标签页（同线程可并存多个 Chrome 进程）。

    主配置 data/chrome_profile 带着 Crexi 登录态，其他数据源另用项目配置。
    同一 user-data-dir 不能被两个 Chrome 打开，因此每个配置目录单独一套。
    """
    _sync_route()
    st = _state()
    if st.pw is None:
        st.pw = _start_background_playwright()
    extra = getattr(st, "extra", None)
    if extra is None:
        extra = st.extra = {}
    ctx = extra.pop(profile_name, None)
    if ctx is not None:
        try:
            ctx.pages                  # 连接已断会抛
            if standard_edge:
                # 开新标签前先压住 Edge 窗口，避免切页时任务栏闪出浏览器。
                _hide_edge_context(ctx, getattr(ctx, "_hidden_profile", None))
            page = ctx.new_page()      # 驱动被 stop 会抛 Event loop is closed
            if not standard_edge:
                block_translate(page)
            else:
                _minimize_chrome_window(getattr(ctx, "_hidden_pids", set()))
            extra[profile_name] = ctx
            return loaded_photos.watch(page)
        except Exception:
            try:
                ctx.close()
            except Exception:
                pass
    # 走到这里：没有缓存 / 缓存已死 → 重建（驱动也可能已被 _reset 停掉）
    # 工人命名空间：feeds 等配置目录也按工人隔离（_w2 → chrome_profile_feeds_w2）
    d = config.CHROME_PROFILE_DIR.parent / (profile_name + (getattr(_tls, "ns", "") or ""))
    if standard_edge:
        # 使用浏览器默认页面行为。只设置语言、后台窗口位置和项目显式配置的代理。
        kw = dict(channel="msedge", headless=False, viewport=VIEWPORT, locale="en-US", timeout=20000,
                  args=[_BACKGROUND_WINDOW_ARGUMENT,
                        "--disable-background-timer-throttling",
                        "--disable-backgrounding-occluded-windows",
                        "--disable-renderer-backgrounding",
                        "--disable-features=CalculateNativeWinOcclusion"])
        proxy_runtime.configure_browser(kw)
        ctx = _launch_watching_new_windows(
            lambda: st.pw.chromium.launch_persistent_context(str(d), **kw), d)
        with _watchdog_lock:
            _active_edge.add(str(d))
        st.edge_dirs = getattr(st, "edge_dirs", set()) | {str(d)}
        _hide_edge_context(ctx, d)
        extra[profile_name] = ctx
        page = ctx.new_page()
        _minimize_chrome_window(getattr(ctx, "_hidden_pids", set()))
        return loaded_photos.watch(page)
    last = None
    for attempt in range(2):
        if st.pw is None:
            st.pw = _start_background_playwright()
        try:
            try:
                ctx = _launch_hidden(d, channel="chrome", **_launch_kw(background=True))
            except Exception as e:
                if _is_profile_locked_error(e):
                    _kill_stale_profile_chrome(str(d))
                    ctx = _launch_hidden(d, channel="chrome", **_launch_kw(background=True))
                else:
                    ctx = _launch_hidden(d, **_launch_kw(background=True))
            _harden_context(ctx)
            page = ctx.new_page()
            extra[profile_name] = ctx
            _minimize_context(ctx, d)
            block_translate(page)
            return loaded_photos.watch(page)
        except Exception as e:
            last = e
            _stop_pw()                 # 驱动大概率已死，重启后再试一次
    raise last


def _ensure_context():
    """本线程独享 st（threading.local），所以这里不加锁——
    启动 Chrome 要数秒，持锁会与 _profile_dir 互相等待（曾因此死锁卡死任务）。"""
    _sync_route()
    st = _state()
    if st.context is not None and _alive():
        return st.context
    # 只有「旧连接确实失效」才整体重置。首次创建主 context 时不能调 _reset()：
    # 那时 pw 往往已被 new_page_in() 启动（feeds 的 Chrome 正跑着），
    # pw.stop() 会把它一起杀掉，后续再开页就抛 "Event loop is closed"（实测任务中途崩）
    if st.context is not None:
        _reset()
    profile_dir = _profile_dir()
    if st.pw is None:
        st.pw = _start_background_playwright()
    launch_kw = _launch_kw(background=True)
    try:
        try:
            # 优先系统 Chrome（保留真实指纹特征）
            st.context = _launch_hidden(profile_dir, channel="chrome", **launch_kw)
        except Exception:
            # 未装 Chrome 时退回 Playwright 自带 Chromium
            _stop_pw()
            st.pw = _start_background_playwright()
            st.context = _launch_hidden(profile_dir, **launch_kw)
        _minimize_context(st.context, profile_dir)
    except Exception:
        # 彻底失败：清理驱动，下次任务从干净状态重试
        _stop_pw()
        raise
    return st.context


def force_kill_all():
    """强制杀掉本程序启动的所有 Chrome（按配置目录反查进程）。

    用途：任务终止时若有 Playwright 调用僵死（页面挂起、同步调用无超时），
    协作式终止会永远等不到收尾——杀掉浏览器后，卡死的调用立即抛
    TargetClosedError，工人线程几秒内退出，任务得以收尾。"""
    # 仅匹配本程序的自动化进程及完整目录。单次查询避免逐配置等待时误伤下一任务。
    with _watchdog_lock:
        dirs = _profile_registry | _active_edge
    if not dirs:
        return
    pattern = "|".join(_profile_pattern(d) for d in dirs).replace("'", "''")
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe' OR Name='msedge.exe'\" | "
          "Where-Object { $_.CommandLine -match '--remote-debugging-pipe' -and "
          f"$_.CommandLine -match '{_BACKGROUND_WINDOW_PATTERN}' -and "
          f"$_.CommandLine -match '{pattern}' }} | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception:
        pass


def close_current():
    """关闭当前线程的 context 与驱动（任务结束时调用，避免残留 Chrome 占住配置目录）。"""
    st = _state()
    for ctx in list((getattr(st, "extra", {}) or {}).values()):
        try:
            ctx.close()
        except Exception:
            pass
    if getattr(st, "extra", None):
        st.extra = {}
    with _watchdog_lock:
        _active_edge.difference_update(getattr(st, "edge_dirs", set()))
    st.edge_dirs = set()
    _reset()


_aux_jobs_lock = threading.Lock()
_aux_jobs = set()  # 仅保留已提交且尚未离开辅助线程的任务


def current_job_cancelled() -> bool:
    """仅查询当前辅助任务的取消信号，不改变整批任务的停止状态。"""
    token = getattr(_tls, "job_cancel", None)
    return token is not None and token.is_set()


def _aux_loop(q, lane: str):
    """常驻辅助线程：独占一个 Chrome（<主配置><lane>_aux 目录），专供并行步骤使用。

    lane 是工人命名空间（"" = 旧全局道，"_w2"… = 工人2…）：同一工人的街景/
    查重任务永远走同一条道、同一套配置目录，绝不和别的工人撞 user-data-dir。
    """
    _tls.role = "aux"
    _tls.ns = lane
    try:
        while True:
            try:
                job = q.get(timeout=60)
            except queue.Empty:
                # 空闲辅助浏览器释放进程，线程保留供后续任务复用。
                close_current()
                continue
            if job is None:
                break
            if len(job) == 3:  # 兼容旧的 (fn, box, event) 队列项
                fn, box, ev = job
                handle = _Job(box, ev)
            else:
                fn, handle = job
            _tls.job_cancel = handle._cancelled
            try:
                handle._execute(fn)
            finally:
                _tls.job_cancel = None
                with _aux_jobs_lock:
                    _aux_jobs.discard(handle)
                if stop_requested():
                    close_current()
    finally:
        close_current()


def _aux_queue(lane: str = ""):
    with _lock:
        lanes = _aux["lanes"]
        t = lanes.get(lane)
        if t is None or not t[0].is_alive():
            q = queue.Queue()
            t = threading.Thread(target=_aux_loop, args=(q, lane), daemon=True,
                                 name=f"browser-aux{lane or '-global'}")
            t.start()
            lanes[lane] = (t, q)
        return lanes[lane][1]


class _Job:
    def __init__(self, box, ev):
        self._box, self._ev = box, ev
        self._submitted_at = time.monotonic()
        self._cancelled = threading.Event()
        self._lock = threading.Lock()
        self._deadline = self._timer = None
        self._timed_out = False

    def _finish_locked(self, *, cancelled=False, timed_out=False):
        if self._ev.is_set():
            return False
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._timed_out = timed_out
        if cancelled or timed_out:
            self._cancelled.set()
        self._ev.set()
        return True

    def _expire(self):
        with self._lock:
            self._finish_locked(timed_out=True)

    def set_deadline(self, seconds):
        """按提交时间设定或收紧时限，调用方尚在并行查重时也能独立超时。"""
        with self._lock:
            deadline = self._submitted_at + seconds
            if self._ev.is_set() or (self._deadline is not None and deadline >= self._deadline):
                return
            self._deadline = deadline
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._finish_locked(timed_out=True)
                return
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(remaining, self._expire)
            self._timer.daemon = True
            self._timer.start()

    def cancel(self) -> bool:
        """唤醒等待者。已开始的操作由所属线程协作退出，不跨线程关闭浏览器。"""
        with self._lock:
            return self._finish_locked(cancelled=True)

    def _execute(self, fn):
        with self._lock:
            if self._ev.is_set():
                return
            if self._deadline is not None and time.monotonic() >= self._deadline:
                self._finish_locked(timed_out=True)
                return
        try:
            self._box["ok"] = fn()
        except Exception as e:
            self._box["err"] = e
        finally:
            with self._lock:
                # 线程繁忙时 Timer 的回调可能还未获调度，迟到的结果不能算成功。
                overdue = self._deadline is not None and time.monotonic() >= self._deadline
                self._finish_locked(timed_out=overdue)

    def result(self, timeout=None):
        # 从提交起计时，排队、并行查重、代理等待均不另加预算。
        deadline = None if timeout is None else self._submitted_at + timeout
        while not self._ev.is_set():
            now = time.monotonic()
            if stop_requested():
                deadline = now + 20 if deadline is None else min(deadline, now + 20)
            remaining = 0.25 if deadline is None else deadline - now
            if remaining <= 0:
                self._expire()
                break
            self._ev.wait(min(remaining, 0.25))
        if self._timed_out:
            raise TimeoutError("辅助浏览器线程执行超时")
        if self._cancelled.is_set():
            from concurrent.futures import CancelledError
            raise CancelledError("辅助浏览器任务已取消")
        if "err" in self._box:
            raise self._box["err"]
        return self._box.get("ok")


def submit(fn) -> _Job:
    """把 fn 丢给**当前工人命名空间**的常驻辅助线程执行，立即返回 Job。

    为什么不用普通 Thread：Playwright Sync API 的对象绑定创建它的线程，
    每开一个新线程就要重启一次 Chrome（数秒），且并发时配置目录容易冲突；
    常驻线程只启动一次，后续复用。

    工人池语义：调用线程带 _tls.ns（"_w2" 等）→ 任务进对应工人的专属道，
    用 <配置>_w2_aux 目录；主任务线程（无 ns）走旧的全局道。
    """
    q = _aux_queue(getattr(_tls, "ns", "") or "")
    job = _Job({}, threading.Event())
    with _aux_jobs_lock:
        if stop_requested():
            job.cancel()
        else:
            _aux_jobs.add(job)
            q.put((fn, job))
    return job


def run_async(fn, timeout=None):
    """同步版：在辅助线程执行并直接返回结果。"""
    return submit(fn).result(timeout)


_TRANSLATE_HOSTS = ("translate.goog", "translate-pa.googleapis")


def block_translate(page) -> None:
    """拦截 Google 翻译请求，保证页面保持英文原文。

    为什么必须全局做：Crexi / OpenCorporates 都会按浏览器语言自动把页面翻成中文，
    翻完文案变成「每平方英尺每月 4 美元」「未找到任何公司」，
    所有英文正则（价格、Found N companies）全部失效（实测：查重步骤因此误判）。

    注意：**只能用域名窄匹配，不能用 page.route("**/*")**。全局 route 会让所有请求
    都走 Playwright 的 Fetch 拦截层，跨源资源（CBRE 的 mediaassets.cbre.com 上的
    CSS/主 JS）会被浏览器按 CORP 重新校验并拒收，报
    "ERR_BLOCKED_BY_RESPONSE.NotSameOrigin" —— 页面随即退化成只有文字的裸 HTML，
    SPA 不渲染、卡片和详情链接全都没有（实测 CBRE 列表页首次加载即如此）。
    """
    def _handler(route):
        try:
            route.abort()
        except Exception:
            pass

    for pat in ("**/*translate.goog/**", "**/translate-pa.googleapis.com/**",
                "**/translate.googleapis.com/**", "**/translate.google.com/**"):
        try:
            page.route(pat, _handler)
        except Exception:
            pass


_exit_ip_cache = {"t": 0.0, "v": ""}


def exit_ip() -> str:
    """当前代理出口 IP（10 分钟缓存）。

    反爬排查用：LoopNet 的 Akamai 认的是出口 IP，机房/脏 IP 会整段被封，
    把 IP+运营商打进日志，用户才知道该换哪个节点（而不是反复重试同一节点）。
    """
    now = time.time()
    if (_exit_ip_cache.get("version") == proxy_runtime.generation()
            and _exit_ip_cache["v"] and now - _exit_ip_cache["t"] < 600):
        return _exit_ip_cache["v"]
    info = ""
    try:
        resp = _ensure_context().request.get("https://ipinfo.io/json", timeout=15000)
        if resp.status == 200:
            d = resp.json()
            seg = [str(d.get("ip") or "?")]
            org = d.get("org") or d.get("isp") or ""
            city = d.get("city") or ""
            if org:
                seg.append(org)
            if city:
                seg.append(city)
            info = " · ".join(seg)
    except Exception:
        info = ""
    if info:
        _exit_ip_cache.update(t=now, v=info, version=proxy_runtime.generation())
    return info


def new_page():
    """新开一个标签页（调用方负责 close）。连接在检查后瞬断时重建并重试一次。"""
    try:
        context = _ensure_context()
        page = context.new_page()
    except Exception:
        _reset()
        context = _ensure_context()
        page = context.new_page()
    _minimize_context(context)
    block_translate(page)
    return loaded_photos.watch(page)


def safe_close(page) -> None:
    """关闭页面，失败不抛。连接已断时 finally 里裸 close() 会抛
    TargetClosedError，顶掉步骤原本的降级返回值、把整个任务带崩。"""
    loaded_photos.before_close(page)
    try:
        page.close()
    except Exception:
        pass


def shot(page, tag: str, *, pending_fonts: bool = False) -> str:
    """整页截图到 data/screenshots/{tag}_{ms}.png，失败返回空串。
    毫秒时间戳：多朝向连拍时避免同秒同名互相覆盖。
    失败必须打日志（2026-12-01：另一台设备步骤4截图成片缺失却无任何线索，
    本函数静默吞异常导致无从定位——现在打印具体原因）。"""
    try:
        from pathlib import Path
        p = Path(config.SHOTS_DIR) / f"{tag}_{int(time.time() * 1000)}.png"
        if pending_fonts and page.evaluate("() => document.fonts?.status") == "loading":
            # CityFeet 的第三方字体可能长时间未完成。直接截取当前可见视口。
            import base64
            session = page.context.new_cdp_session(page)
            try:
                data = session.send("Page.captureScreenshot", {"format": "png"})
                p.write_bytes(base64.b64decode(data["data"]))
            finally:
                session.detach()
        else:
            page.screenshot(path=str(p), full_page=False, timeout=20000)
        return str(p)
    except Exception as e:
        print(f"[截图失败] {tag}: {type(e).__name__}: {e}", flush=True)
        return ""


# 全局任务终止信号：可中断长 sleep、让浏览器操作快速失败。
# 长时间的请求间隔使用 interruptible_sleep，收到停止信号立即返回。
_stop_event = threading.Event()


def reset_stop() -> None:
    """新任务启动时清掉上次的终止标记。"""
    with _aux_jobs_lock:
        _stop_event.clear()


def request_stop() -> None:
    """置终止信号：所有 interruptible_sleep 立即返回，goto_retry 快速失败。"""
    with _aux_jobs_lock:
        _stop_event.set()
        # 新批次即使立即 reset_stop，也不会让旧任务重新开始采集。
        for job in _aux_jobs:
            job.cancel()
        _aux_jobs.clear()


def stop_requested() -> bool:
    return _stop_event.is_set()


def interruptible_sleep(seconds: float) -> None:
    """可被 request_stop() 立即打断的 sleep，代替 time.sleep 做长冷却。"""
    if seconds and seconds > 0:
        if not getattr(_tls, "read_scope", None):
            _stop_event.wait(seconds)
            return
        end, next_notice = time.monotonic() + seconds, 0.0
        while time.monotonic() < end and not stop_requested():
            remaining = _read_remaining()
            scope = getattr(_tls, "read_scope", None) or {}
            now = time.monotonic()
            if scope.get("wait_label") and now >= next_notice:
                report_read_phase(f"{scope['wait_label']}，剩余约 {max(0, end - now):.0f} 秒")
                next_notice = now + 5
            _stop_event.wait(min(1, end - now, remaining if remaining is not None else 1))


def goto_retry(page, url: str, timeout: int = 45000, wait: int = 4000, retries: int = 2,
               *, return_response: bool = False, wait_until: str = "domcontentloaded"):
    """带重试的导航：反爬/网络抖动时多试几次，成功后静置 wait 毫秒等渲染。
    任务终止后立即抛异常，不再把时间耗在无意义的重试上。"""
    last_exc = None
    if getattr(_tls, "read_scope", None):
        retries = min(retries, 1)
    for attempt in range(retries + 1):
        if stop_requested():
            raise RuntimeError("任务已终止，导航中止")
        try:
            remaining = _read_remaining()
            effective = timeout if remaining is None else max(1, min(timeout, 25000, int(remaining * 1000)))
            report_read_phase(f"正在打开详情页（第 {attempt + 1}/{retries + 1} 次）")
            response = page.goto(url, timeout=effective, wait_until=wait_until)
            if return_response and stop_requested():
                raise RuntimeError("任务已终止，导航中止")
            if wait and not (return_response and response and response.status >= 400):
                page.wait_for_timeout(wait)
            return response if return_response else page
        except Exception as e:
            last_exc = e
            if note_navigation_error(e):
                raise
            if stop_requested():
                raise
            if attempt < retries:
                interruptible_sleep(2)
    raise last_exc
