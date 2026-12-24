"""单次 Maps 采图入口。拒绝脱离父服务的进程树启动浏览器。"""
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time


def _watch_owner(owner):
    if os.getpgrp() != os.getpid() or os.getppid() != owner:
        raise RuntimeError("街景进程归属校验失败")

    def watch():
        while os.getppid() == owner:
            time.sleep(.25)
        os.killpg(os.getpid(), signal.SIGKILL)

    threading.Thread(target=watch, daemon=True).start()


def _capture(request, output):
    from . import browser, config, proxy_runtime
    from .maps_capture_process import _failure
    from .steps import streetview as sv

    # 沿用调用者指定的真实登录会话及截图目录，隔离测试只重定向后者。
    config.CHROME_PROFILE_DIR = Path(request["profile_dir"])
    config.SHOTS_DIR = Path(request["shots_dir"])
    photos = request["photos"]
    packet = {}

    def checkpoint(shots=None):
        if shots:
            packet["shots"] = list(shots)
        event = sv._MAPS_COOLDOWNS.get(None)
        if event:
            packet["cooldown"] = event[1]
        temporary = output.with_suffix(".tmp")
        temporary.write_text(json.dumps(packet, ensure_ascii=False), encoding="utf-8")
        temporary.replace(output)

    started = request.get("started", time.monotonic())
    # 旧版父服务仍可能按 90 秒启动，不能让新子进程自行延长这一轮。
    sv._worker_deadline = request.get("deadline", started + 90)

    def phase(name):
        packet.setdefault("phases", []).append([name, round(time.monotonic() - started, 3)])
        try:
            checkpoint()
        except OSError:
            pass  # 诊断写入失败不干扰正常采图。

    sv._capture_phase = phase
    sv._capture_checkpoint = checkpoint
    phase("network_ready_check")
    try:
        route = request["route"]
        if route:
            # 只在独立进程内使用父任务已检测的路径，不写项目配置。
            runtime = proxy_runtime._runtime
            with runtime.cv:
                runtime.route = tuple(route)
                runtime.info.update(state="ready", mode=route[0], source=route[1], address=route[2])
        elif not proxy_runtime.check_once(timeout=15):
            raise RuntimeError("网络路径尚未通过验证")
        address, tag = request["address"], request["tag"]
        if request["max_views"] == 1:
            result = sv._capture_address_main_serial(address, tag)
        elif request["max_views"] in (6, 8):
            result = sv._read_maps_serial(address, tag, photos, max_views=request["max_views"])
        else:
            result = sv._read_maps_serial(address, tag, photos)
        if isinstance(result, dict) and result.get("message", "").startswith("Google Maps 访问失败:"):
            raise RuntimeError(result["message"])
    except Exception as exc:
        # 禁止把 Playwright 调用日志、带认证的代理或页面原文写入结果。
        message = next((safe for safe in ("Google Maps 专用会话正被占用", "Google Maps 专用会话尚未准备",
                                          "网络路径尚未通过验证", *proxy_runtime._NETWORK_ERRORS)
                        if safe in str(exc)), f"采图异常（{type(exc).__name__}）")
        result = _failure("capture_error", photos, message)
    phase("finish")
    packet["result"] = result
    checkpoint()
    browser.close_current()


def main():
    request = json.load(sys.stdin.buffer)
    if os.name == "nt":
        from .maps_capture_process import _join_windows_job
        _join_windows_job(request["job"])
    else:
        _watch_owner(request["owner"])
    _capture(request, Path(sys.argv[1]))


if __name__ == "__main__":
    main()
