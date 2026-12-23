"""一轮街景只拥有自己的采图进程树；排队、业务状态和识图留在服务进程。"""
import ctypes
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from . import config, proxy_runtime


def _windows_api():
    from . import browser_driver as driver
    from ctypes import wintypes as w
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    driver._declare_api(kernel, ctypes.WinDLL("user32", use_last_error=True))
    kernel.OpenJobObjectW.argtypes = [w.DWORD, w.BOOL, w.LPCWSTR]
    kernel.OpenJobObjectW.restype = w.HANDLE
    kernel.IsProcessInJob.argtypes = [w.HANDLE, w.HANDLE, ctypes.POINTER(w.BOOL)]
    kernel.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
    kernel.QueryInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, w.LPVOID]
    return kernel


def _attach(kernel, job, process):
    from ctypes import wintypes as w
    inside = w.BOOL()
    if not kernel.IsProcessInJob(process, job, ctypes.byref(inside)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not inside and not kernel.AssignProcessToJobObject(job, process):
        raise ctypes.WinError(ctypes.get_last_error())


def _join_windows_job(name):
    # venv 启动器可能在父登记前已创建真正的 Python，后者也必须先确认归属。
    kernel = _windows_api()
    job = kernel.OpenJobObjectW(0x0001 | 0x0004, False, name)  # ASSIGN_PROCESS | QUERY
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        _attach(kernel, job, -1)  # GetCurrentProcess() 伪句柄
    finally:
        kernel.CloseHandle(job)  # 只有服务持续持有；服务退出时系统自动清理整棵树。


class _WindowsJob:
    def __init__(self):
        from . import browser_driver as driver
        self.kernel = kernel = _windows_api()
        self.name = "MapsCapture-" + uuid.uuid4().hex
        self.handle = kernel.CreateJobObjectW(None, self.name)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = driver._ExtendedLimit()
        limits.basic.flags = driver._KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(self.handle, driver._JOB_EXTENDED_LIMIT,
                                               ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            kernel.CloseHandle(self.handle)
            raise error

    def close(self, deadline):
        from ctypes import wintypes as w
        # 等到整个 Job 释放登录目录，不能只等 venv 启动器退出。
        class Accounting(ctypes.Structure):
            _fields_ = [("times", ctypes.c_int64 * 4), ("faults", w.DWORD),
                        ("total", w.DWORD), ("active", w.DWORD), ("terminated", w.DWORD)]
        try:
            self.kernel.TerminateJobObject(self.handle, 1)
            info = Accounting()
            while self.kernel.QueryInformationJobObject(
                    self.handle, 1, ctypes.byref(info), ctypes.sizeof(info), None):
                if not info.active or time.monotonic() >= deadline:
                    break
                time.sleep(.03)
        finally:
            self.kernel.CloseHandle(self.handle)


def _command(output):
    return [sys.executable, "-m", "server.maps_capture_worker", str(output)]


def _send(stream, request):
    try:
        with stream:
            stream.write(request)
    except OSError:
        pass  # 超时/取消时子进程可能已经退出。


def _run(output, request, deadline, cancelled, progress):
    job = _WindowsJob() if os.name == "nt" else None
    proc = None
    writer = None
    try:
        request.update(job=job.name if job else None, owner=os.getpid())
        payload = json.dumps(request, ensure_ascii=False, default=os.fspath).encode("utf-8")
        proc = subprocess.Popen(
            _command(output), cwd=config.BASE_DIR, stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=job is None, creationflags=subprocess.CREATE_NO_WINDOW if job else 0)
        if job:
            _attach(job.kernel, job.handle, proc._handle)
        # 发送前子进程只读 stdin。即使解释器启动卡住，写管道也不能阻塞看门线程。
        writer = threading.Thread(target=_send, args=(proc.stdin, payload), daemon=True)
        writer.start()
        start = time.monotonic()
        notice = start + 10
        while True:
            if cancelled():
                return "stopped"
            now = time.monotonic()
            if proc.poll() is not None:
                return "capture_error" if proc.returncode else None
            if now >= deadline:
                return "capture_timeout"
            if progress and now >= notice:
                progress(f"Google Maps 正在采图，已用 {now - start:.0f} 秒，剩余约 {deadline - now:.0f} 秒")
                notice = now + 10
            try:
                proc.wait(timeout=min(.15, deadline - now))
            except subprocess.TimeoutExpired:
                continue
    finally:
        cleanup = time.monotonic() + 5
        if job:
            job.close(cleanup)
        elif proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if proc is not None:
            if writer is None:
                proc.stdin.close()
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=max(0, cleanup - time.monotonic()))


def _failure(kind, photos, message):
    return dict(status="suspect", blocked=True, screenshot="", extra_shots=[], photos=photos,
                detail={}, maps_access=dict(kind=kind, retry_after_s=0),
                message=f"Google Maps 访问失败，{message}，未进行识图")


def _log_phases(tag, packet, started, kind):
    end = round(time.monotonic() - started, 3)
    phases = [["startup", 0], *packet.get("phases", []), ["end", end]]
    result = packet.get("result")
    outcome = kind or ((result.get("maps_access") or {}).get("kind") or result.get("status")
                       if isinstance(result, dict) else "ok" if result else "empty")
    error = next((code for code in proxy_runtime._NETWORK_ERRORS
                  if isinstance(result, dict) and code in result.get("message", "")), None)
    restriction = (packet.get("cooldown") or {}).get("kind")
    event = dict(ts=time.time(), record=tag if re.fullmatch(r"r[0-9]+", str(tag)) else "",
                 restriction=restriction if restriction in ("challenge", "limited_view") else None,
                 total_s=end, outcome=outcome, error=error, shots=len(packet.get("shots", [])),
                 stages=[dict(name=name, start_s=t, duration_s=round(stop-t, 3))
                         for (name, t), (_, stop) in zip(phases, phases[1:])])
    try:
        with (config.DATA_DIR / "maps_timings.jsonl").open("a", encoding="utf8") as log:
            log.write(json.dumps(event) + "\n")
    except OSError:
        pass


def capture(address, tag, photos, *, max_views=3, timeout=90, cancelled=lambda: False, progress=None):
    """返回 (串行采图结果, 受限事件)。超时保留已验收的图，取消不交给 AI。"""
    errors = {"stopped": "街景采图已取消", "capture_timeout": f"街景采图超过 {timeout:g} 秒",
              "capture_error": "街景采图进程未正常完成"}
    started = time.monotonic()
    deadline = started + timeout
    if cancelled() or timeout <= 0:
        kind = "capture_timeout" if timeout <= 0 else "stopped"
        return _failure(kind, photos, errors[kind]), None
    packet = {}
    kind = "capture_error"
    try:
        runtime = proxy_runtime._runtime
        with runtime.cv:
            route = runtime.route if runtime.info["state"] == "ready" else None
            if not route and runtime.info["state"] != "idle":
                return _failure(kind, photos, "网络路径尚未通过验证"), None
        with tempfile.TemporaryDirectory(prefix="maps-capture-", dir=config.DATA_DIR,
                                         ignore_cleanup_errors=True) as directory:
            output = Path(directory) / "result.json"
            request = dict(started=started, deadline=deadline, address=address, tag=tag, photos=photos, route=route, max_views=max_views,
                           shots_dir=str(Path(config.SHOTS_DIR).resolve()),
                           profile_dir=str(Path(config.CHROME_PROFILE_DIR).resolve()))
            kind = _run(output, request, deadline, cancelled, progress)
            if output.is_file():
                saved = json.loads(output.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    packet = saved
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        kind = kind or "capture_error"
    if kind != "stopped" and cancelled():
        kind = "stopped"
    _log_phases(tag, packet, started, kind)
    cooldown = packet.get("cooldown")
    result = packet.get("result")
    if kind == "capture_timeout" and packet.get("shots"):
        if progress:
            progress(f"Google Maps 采图到时，保留已完成的 {len(packet['shots'])} 个角度")
        result = packet["shots"]
        if max_views == 1:
            result = dict(status="pass", screenshot=result[0], message="采图到时，已保留目标主图")
        return result, cooldown
    if kind or not isinstance(result, (list, dict)):
        kind = kind or "capture_error"
        return _failure(kind, photos, errors[kind]), cooldown
    return result, cooldown
