"""单地址取证。仅保留最近一次任务进度，不写核查记录或上次采集任务。"""
from copy import deepcopy
import threading
import uuid

from . import address_evidence_cache, addrutil, browser, listing_quality, proxy_runtime, smarty_retry
from .steps import opencorporates, streetview


_lock = threading.Lock()
_names = ("smarty", "streetview", "opencorporates")


def _new_job(address="", force_refresh=False):
    return dict(job_id=uuid.uuid4().hex if address else "", address=address, standard_address="",
                running=bool(address), local_first=True, force_refresh=force_refresh, error="",
                stage=("network" if force_refresh else "local") if address else "",
                steps={name: dict(status="pending", message="", screenshot="") for name in _names})


_job = _new_job()


def status():
    with _lock:
        return deepcopy(_job)


def running():
    with _lock:
        return _job["running"]


def start(address, force_refresh=False):
    """调用者须持有任务启动锁，确认没有其他任务占用全局浏览器停止信号。"""
    global _job
    with _lock:
        if _job["running"]:
            return None
        _job = _new_job(address, force_refresh)
        try:
            threading.Thread(target=_run, args=(_job,), name="address-evidence", daemon=True).start()
        except Exception:
            _finish(_job, "无法启动地址取证，请稍后重试")
        return deepcopy(_job)


def _finish(job, error):
    # 持锁调用。清理完成后才释放运行标志，避免下一次任务抢占浏览器目录。
    for step in job["steps"].values():
        if step["status"] in ("pending", "running"):
            step.update(status="skipped", message=error)
    job.update(running=False, stage="error" if error else "done", error=error)


def _result(name, raw):
    state = raw["status"]
    if state not in ("pass", "fail", "suspect", "quota"):
        raise ValueError("未知取证状态")
    message = raw.get("message") or ""
    screenshot = raw.get("screenshot") or ""
    if name == "opencorporates" and state == "suspect":
        # 原始诊断可能包含页面正文、URL 或代理异常，不能直接回传。
        if "冷却中" in message:
            message = "OpenCorporates 暂在冷却中，请稍后再试"
        elif "人机校验" in message or "反爬验证" in message:
            message = "OpenCorporates 需要人机验证，未取得公司数"
        else:
            message = "OpenCorporates 未取得可靠的注册公司数，请稍后再试"
    if name == "smarty":
        message = message.replace("，按 SOP 直接淘汰", "").split("，任务停止")[0]
    if not screenshot and state in ("pass", "fail"):
        message += "（未能保存截图）"
    return dict(status=state, message=message, screenshot=screenshot)


def _run(job):
    error = ""
    online = False
    tag = "address_" + job["job_id"]
    try:
        # 仅跳过本功能的截图复用。手动重新生成时仍保留各服务已有的数据缓存。
        if not job["force_refresh"]:
            standard, steps = address_evidence_cache.lookup(job["address"])
            with _lock:
                job["steps"].update(steps)
                job["standard_address"] = standard
            if all(name in steps for name in _names):
                return
        with _lock:
            job["stage"] = "network"
        online = True
        browser.reset_stop()
        browser.set_worker_ns("address_evidence")
        if not proxy_runtime.check_once(timeout=15):
            error = "网络未就绪，请检查代理或网络连接后重试"
            return
        verified = bool(job["standard_address"])
        target = job["standard_address"] or job["address"]
        for name, capture in (("smarty", smarty_retry.verify_address),
                              ("streetview", streetview.capture_address_main),
                              ("opencorporates", opencorporates.check_duplicates)):
            if job["steps"][name].get("cached"):
                continue
            with _lock:
                job["stage"] = name
                job["steps"][name]["status"] = "running"
            try:
                raw = capture(target, tag=tag)
                step = _result(name, raw)
                if name == "opencorporates":
                    address_evidence_cache.mark_oc_cache(step)
                if name == "smarty" and step["status"] == "pass":
                    standard = (raw.get("standard_address") or "").strip()
                    if not standard:
                        step.update(status="suspect", message="Smarty 未返回标准地址，无法确认地址一致")
                    elif addrutil.listing_parts(target) and not listing_quality.standard_matches(target, standard):
                        step.update(status="suspect", message="Smarty 标准地址与输入的街址、地区或套间不一致，未采用")
                    else:
                        verified = True
                        target = standard
                        with _lock:
                            job["standard_address"] = standard
            except Exception:
                step = dict(status="error", message="本项取证异常，请稍后重试", screenshot="")
            if name != "smarty" and not verified:
                step["message"] = "原始输入地址，尚未通过验证。" + step["message"]
            with _lock:
                job["steps"][name] = step
        address_evidence_cache.save(job)
    except Exception:
        error = ("地址取证异常中断，请检查网络或浏览器后重试" if online else
                 "读取本地记录失败，本次未联网。请检查本地数据库后重试")
    finally:
        if online:
            try:
                browser.close_current()
            except Exception:
                error = error or "取证结束，浏览器清理异常"
        with _lock:
            _finish(job, error)
