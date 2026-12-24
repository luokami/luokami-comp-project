"""服务入口：uvicorn 启动 FastAPI（端口 8000）。

    .venv\\Scripts\\python.exe run.py

接口：
  GET  /                      前端页面
  GET  /api/records           核查记录列表（?conclusion=通过&keyword=xxx 可筛选）
  POST /api/records           手动新增核查记录
  PUT  /api/records/{id}      修改核查记录（字段可部分更新；改为"通过"自动写入收录表）
  DELETE /api/records/{id}    删除核查记录
  GET  /api/known             收录地址表
  POST /api/known             批量导入收录地址（{addresses:[...]} 或 {text:"一行一个"}）
  POST /api/tasks             新建核查任务 → {task_id}
  GET  /api/tasks/{id}/events SSE 任务日志（含截图事件）
  POST /api/tasks/{id}/stop   终止任务
  GET  /api/screenshot?path=  读取 data/screenshots 下的截图
  GET  /api/export?conclusion=导出核查结果 Excel（默认"通过"，12 列内嵌截图）
"""
import asyncio
import re
import threading
import time
import uuid
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Annotated, Literal

import uvicorn
from fastapi import FastAPI, Header, HTTPException, UploadFile, File
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from server import store, task_start_guard
from server import email_pool, blind_review, manual_street
from server import excel_export
from server.image_cache import screenshot_response
from server import address_evidence, batch_retry, proxy_runtime, record_retry
from server.steps import smarty
from server.steps.contact_quality import direct_links
from server.steps import opencorporates
from server.pipeline import FEEDS, RUNNERS, start_task, task_running, active_task

BASE = Path(__file__).resolve().parent
SHOTS = Path(store.config.SHOTS_DIR).resolve()

@asynccontextmanager
async def lifespan(app):
    email_pool.start()
    try:
        yield
    finally:
        await asyncio.to_thread(email_pool.stop)


app = FastAPI(title="地址核查自动化", lifespan=lifespan)
app.include_router(email_pool.router)
app.include_router(blind_review.router)
_task_start_lock = task_start_guard.start_lock


# ---------- 页面 ----------

@app.get("/")
def index():
    return FileResponse(BASE / "static" / "index.html")


# ---------- 核查记录 ----------

@app.get("/api/sources")
def api_sources():
    """页面只显示当前运行进程已加载的来源，更新代码不影响正在进行的任务。"""
    return {"sources": [{"key": key, "label": label, "domain": domain}
                        for key, (_, label, domain) in FEEDS.items()]}

_EDITABLE_FIELDS = ("address", "price", "area", "agent", "phone", "email", "listing_url", "notes")
_CONCLUSIONS = ("通过", "不通过", "待重试", "核查中")


def _record_presentation(row):
    row["direct_links"] = direct_links(row.get("agent"), row.get("phone"), row.get("email"))
    row["street_views"] = excel_export.street_view_choices(row)
    return row


@app.get("/api/records")
def api_records(conclusion: str = "", keyword: str = "", source: str = "",
                date: str = "", direct_only: bool = False, visible: int = 0, offset: int = 0):
    rows = store.list_records(conclusion=conclusion.strip(), keyword=keyword.strip(),
                              source=source.strip().lower(), date=date.strip(), direct_only=direct_only,
                              include_trace=True, visible=visible, offset=offset)
    for row in rows:
        if "screenshots" in row:
            _record_presentation(row)
        elif row["conclusion"] == "通过":
            row["direct_links"] = direct_links(row["agent"], row["phone"], row["email"])
    return rows


_STREET_SUSPECT = re.compile(r"AI\s*判定\s*[=＝:：]\s*suspect(?![a-z0-9_])", re.I)
_WEAK_STREET = re.compile(r"街景证据不足|无法确认同楼|不能确认同楼|街景未核实门牌|无可核实的挂牌原图|低置信|置信度(?:过低|较低|不足|低于)")


def _street_review_reason(row):
    if manual_street.photo_shortage(row):
        return "shortage"
    step = (row["step3"] or "").strip()
    note = (row["notes"] or "").strip()
    if row["conclusion"] != "不通过" or re.search(r"调用失败|连接失败|访问失败|技术问题|超时|未配置|未取得可用室外街景", step + note):
        return ""
    if re.search(r"门牌与目标地址不一致|查重公司数超标|明确为非独立办公|首层有营业铺面|街景与房源外观有冲突", step + note):
        return ""
    if note in (manual_street.USE_INCOMPLETE, manual_street.USE_UNVERIFIED):
        if not manual_street.use_pending(row):
            return ""
        return "use_pending" if note == manual_street.USE_INCOMPLETE else "use"
    if "仍缺独立办公室用途" in note:
        return ""
    # 历史记录可能只保存了文字结论。不能用经营核查分数代替同楼置信度。
    if note and not (re.search(r"街景|同楼|楼体|挂牌原图", note) or
                     (step and re.match(r"^(?:AI 判定|低置信|置信度)", note))):
        return ""
    if note and not (_WEAK_STREET.search(note) or _STREET_SUSPECT.search(note)):
        return ""
    if _STREET_SUSPECT.search(step) or _STREET_SUSPECT.search(note):
        return "ai"
    if re.search(r"低置信|置信度(?:过低|较低|不足|低于)", step + note):
        return "ai"
    return "missing" if _WEAK_STREET.search(step + note) else ""


@app.get("/api/records/street-suspects")
@app.get("/api/records/street-suspects/rejected")
def api_street_suspects():
    """列出未人工判定的街景存疑记录及同楼已匹配但缺图的待重试记录。"""
    with closing(store._con()) as con:
        rows = con.execute("""SELECT id,created_at,source,address,conclusion,step3,notes,step4,
                              CASE WHEN notes IN (?, ?) THEN quality END AS quality
                              FROM records WHERE (conclusion='不通过' OR
                              (conclusion='待重试' AND notes LIKE '合格图片不足%')) AND COALESCE(reviewed,0)=0
                              AND (step3!='' OR notes!='')
                              ORDER BY created_at DESC, id DESC""",
                           (manual_street.USE_INCOMPLETE, manual_street.USE_UNVERIFIED))
        result = []
        for raw in rows:
            row = dict(raw)
            if reason := _street_review_reason(row):
                if reason in ("ai", "missing"):
                    row["quality"] = con.execute("SELECT quality FROM records WHERE id=?", (row["id"],)).fetchone()[0]
                    if manual_street.use_pending(row):
                        row["street_reason"] = reason
                        reason = "use"
                row.pop("quality")
                row.pop("step4")
                result.append(dict(row, review_reason=reason))
        return result


@app.get("/api/records/dates")
def api_record_dates(keyword: str = "", source: str = "", direct_only: bool = False):
    """有记录的日期清单（倒序）+ 每天条数（记录页日期筛选下拉用）。"""
    return store.record_dates(keyword=keyword.strip(), source=source.strip().lower(), direct_only=direct_only)


@app.get("/api/records/stats")
def api_records_stats(keyword: str = "", source: str = "", date: str = "", direct_only: bool = False):
    """记录计数：各结论条数 + 总数 + 已人工复核数（不受结论筛选影响）。"""
    return store.records_stats(keyword=keyword.strip(), source=source.strip().lower(),
                               date=date.strip(), direct_only=direct_only)


def _guard_record_ids():
    # 删除会重排物理 ID，不能让在途的核查结果落到另一条记录。
    if task_running() or _email_record_lock.locked():
        raise HTTPException(409, "核查或邮箱补查正在运行，完成后再删除或清空记录")


@app.post("/api/records/delete-batch")
def api_records_delete_batch(body: dict):
    """批量删除勾选的核查记录（{ids:[...]} 或 {id_expr:"1-100", conclusion:"..."}）。

    id_expr 里填的是「显示 ID」——所选结论列表内的独立序号（从 1 开始，
    删除后大 ID 自动递补），不是物理主键。conclusion 缺省表示全部记录范围。
    """
    expr = str(body.get("id_expr") or "").strip()
    conclusion = str(body.get("conclusion") or "").strip()
    if expr:
        try:
            ids = store.resolve_record_ids(expr, conclusion=conclusion)
        except ValueError as e:
            raise HTTPException(400, str(e))
    else:
        ids = body.get("ids") or []
    with _task_start_lock:
        _guard_record_ids()
        n = store.delete_records(ids)
    if not n:
        raise HTTPException(400, "没有可删除的记录（请先勾选）")
    return {"ok": True, "deleted": n}


_email_record_lock = threading.Lock()  # 三个手动入口共用，整批结束前不重复启动。
_email_job_lock = threading.Lock()
_email_stop = threading.Event()
_email_expected_fields = ("created_at", "agent", "address", "phone", "listing_url")


@app.post("/api/address-evidence/start")
def api_address_evidence_start(body: dict):
    address = body.get("address")
    if not isinstance(address, str) or not address.strip():
        raise HTTPException(400, "请输入一个美国地址")
    address = address.strip()
    if len(address) > 300 or not address.isprintable():
        raise HTTPException(400, "请输入单行地址，最多 300 个字符")
    force_refresh = body.get("force_refresh", False)
    if not isinstance(force_refresh, bool):
        raise HTTPException(400, "force_refresh 必须是布尔值")
    with _task_start_lock:
        if task_running() or _email_record_lock.locked():
            raise HTTPException(409, "核查或邮箱补查正在运行，请完成后再取证")
        job = address_evidence.start(address, force_refresh=force_refresh)
        if job is None:
            raise HTTPException(409, "已有地址正在取证，请先等待完成")
        return job


@app.get("/api/address-evidence/status")
def api_address_evidence_status():
    return address_evidence.status()


def _claim_email():
    """在任务启动锁内检查是否可以补查，并占用邮箱处理锁。"""
    if address_evidence.running():
        return "地址取证正在运行，请完成后再补查邮箱"
    _, current = active_task()
    params = getattr(current, "params", {}) or {}
    if params.get("_retry_items"):
        return "批量重试正在运行，请结束后再补查邮箱"
    if params.get("_retry_ticket"):
        return "单条重试正在运行，请结束后再补查邮箱"
    if not _email_record_lock.acquire(blocking=False):
        return "已有邮箱正在补查，请稍后再试"
    return ""


def _new_email_job(total=0):
    return dict(ok=True, job_id=uuid.uuid4().hex if total else "", running=bool(total),
                stopping=False, stopped=False, total=total, completed=0, hits=0,
                phones=0, failed=0, current_id=None, error="", interrupted_id=None,
                stage="", counts={}, last_id=None, last_status="", network="")


_email_job = _new_email_job()


def _validate_email_options(body):
    if (body.get("dry_run") is not False or body.get("allow_paid") is not True
            or body.get("serper_only_paid") is not True or body.get("allow_paid_fallback") is not False
            or type(body.get("refresh_miss", False)) is not bool):
        raise HTTPException(400, "请确认仅使用 Serper 付费查询")


def _email_target(item):
    if not isinstance(item, dict):
        raise HTTPException(400, "请选择有效记录")
    rid, expected = item.get("record_id"), item.get("expected")
    if (type(rid) is not int or not 0 < rid < 2**63 or not isinstance(expected, dict)
            or not all(k in expected and (expected[k] is None or isinstance(expected[k], str))
                       for k in _email_expected_fields)):
        raise HTTPException(400, "请提供有效记录及其原始信息")
    return rid, {k: expected[k] for k in _email_expected_fields}


def _check_email_record(rid, expected, refresh, network=None):
    from server.email_enrich import enrich_record, is_missing
    row = store.get_record(rid)
    if (not row or row["conclusion"] != "通过" or not is_missing(row["email"])
            or is_missing(row["agent"]) or any(expected[k] != row[k] for k in _email_expected_fields)):
        return {"status": "changed"}
    if not store.config.EMAIL_ENRICH_ENABLED:
        return {"error": "邮箱补全已关闭"}
    if network:
        if not network():
            return {"error": "网络检测未通过，本批已中断。请在新建核查任务页重新检测网络"}
        # 检测期间可能发生编辑，不能用旧联系人继续付费查询。
        current = store.get_record(rid)
        if (not current or current["conclusion"] != "通过" or not is_missing(current["email"])
                or any(expected[k] != current[k] for k in _email_expected_fields)):
            return {"status": "changed"}
        row = current
    elif not proxy_runtime.check_once():
        return {"error": proxy_runtime.status()["message"] or "网络未就绪"}
    return enrich_record(row, allow_paid=True, allow_paid_fallback=False,
                         serper_only_paid=True, refresh_miss=refresh)


@app.post("/api/email-enrich/record")
def api_email_record(body: dict):
    """保留旧版同步入口，和后台任务使用相同的目标核对和权限。"""
    _validate_email_options(body)
    rid, expected = _email_target(body)
    with _task_start_lock:
        if error := _claim_email():
            return {"ok": False, "error": error}
    try:
        result = _check_email_record(rid, expected, body.get("refresh_miss", False))
        if result.get("error"):
            return {"ok": False, "error": result["error"]}
        if result["status"] == "changed":
            return {"ok": False, "error": "记录已变化或不符合补查条件，请刷新"}
        return {"ok": True, "done": [{"id": rid, **result}]}
    finally:
        _email_record_lock.release()


def _run_email_job(targets, refresh):
    """在服务进程内串行执行。停止只阻止下一条发起，不丢弃已计费的结果。"""
    job = _email_job
    error = ""
    validated = False

    def stage(name):
        with _email_job_lock:
            job["stage"] = name

    def network():
        nonlocal validated
        for attempt in range(3):
            if job["stopping"]:
                return False
            stage(f"检测网络（第 {attempt+1}/3 次）")
            ready = proxy_runtime.check_once(reuse_ready=validated, timeout=15, stop_event=_email_stop)
            info = proxy_runtime.status()
            with _email_job_lock:
                job["network"] = (info["source"] or "网络已就绪") if ready else info["message"]
            if job["stopping"]:
                return False
            if ready:
                validated = True
                stage("核对经纪人身份")
                return True
            validated = False
            if attempt < 2:
                stage("等待网络恢复，3 秒后重试")
                if _email_stop.wait(3):
                    return False
        return False

    try:
        from server.email_enrich import contact_batch
        with contact_batch(progress=stage) as cache:
            for rid, expected in targets:
                with _email_job_lock:
                    if job["stopping"]:
                        break
                    job.update(current_id=rid, stage="检查补查条件")
                result = _check_email_record(rid, expected, refresh, network)
                if result.get("error"):
                    if not job["stopping"]:
                        error = result["error"]
                    break
                status = result["status"]
                if status in {"api_error", "page_unavailable", "directory_unavailable"}:
                    validated = False
                    cache.discard_unavailable()
                with _email_job_lock:
                    job.update(last_id=rid, last_status=status,
                               counts={**job["counts"], status: job["counts"].get(status, 0) + 1})
                    job["completed"] += 1
                    job["hits"] += int(status == "hit")
                    job["phones"] += int(status == "phone_only")
                    job["failed"] += int(status in {"changed", "api_error", "page_unavailable",
                                                    "directory_unavailable", "cooldown", "no_key"})
                    job["current_id"] = None
    except Exception:
        error = "后台补查异常中止，已完成的记录予以保留"
    finally:
        with _email_job_lock:
            stopped = job["stopping"] and job["completed"] < job["total"] and not error
            job.update(running=False, stopping=False, stopped=stopped, stage="",
                       interrupted_id=job["current_id"] if error else None, current_id=None, error=error)
            _email_record_lock.release()


@app.post("/api/email-enrich/start")
def api_email_start(body: dict):
    _validate_email_options(body)
    records = body.get("records")
    if not isinstance(records, list) or not records:
        raise HTTPException(400, "请至少选择一条补查记录")
    targets = [_email_target(item) for item in records]
    if len({rid for rid, _ in targets}) != len(targets):
        raise HTTPException(400, "补查记录不能重复")
    with _task_start_lock, _email_job_lock:
        if not store.config.EMAIL_ENRICH_ENABLED:
            return dict(_email_job, ok=False, error="邮箱补全已关闭")
        if error := _claim_email():
            return dict(_email_job, ok=False, error=error)
        try:
            _email_stop.clear()
            _email_job.update(_new_email_job(len(targets)))
            threading.Thread(target=_run_email_job, args=(targets, body.get("refresh_miss", False)),
                             name="email-enrich", daemon=True).start()
        except Exception:
            _email_record_lock.release()
            _email_job.update(running=False, error="无法启动后台补查")
            return dict(_email_job, ok=False)
        return dict(_email_job)


@app.get("/api/email-enrich/status")
def api_email_status():
    with _email_job_lock:
        return dict(_email_job)


@app.post("/api/email-enrich/stop")
def api_email_stop(body: dict):
    with _email_job_lock:
        if not _email_job["job_id"] or body.get("job_id") != _email_job["job_id"]:
            return dict(_email_job, ok=False, error="补查任务已变更，请刷新进度")
        if _email_job["running"]:
            _email_job["stopping"] = True
            _email_stop.set()
        return dict(_email_job)


@app.post("/api/email-enrich")
def api_email_enrich(body: dict):
    with _task_start_lock:
        if error := _claim_email():
            return {"ok": False, "error": error}
    try:
        return _email_enrich_batch(body)
    finally:
        _email_record_lock.release()


def _email_enrich_batch(body: dict):
    """历史通过记录按免费优先补全。默认演练不调用付费接口，不写库。"""
    from server.email_enrich import enrich_record, is_missing
    from server.steps.broker_directory import BrokerCache

    limit = body.get("limit", 50)
    min_conf = body.get("min_conf", store.config.EMAIL_ENRICH_MIN_CONF)
    dry_run = body.get("dry_run", True)
    allow_paid = body.get("allow_paid", not dry_run)
    allow_paid_fallback = body.get("allow_paid_fallback", False)
    if (type(limit) is not int or limit < 1 or type(min_conf) is not int or not 0 <= min_conf <= 100
            or type(dry_run) is not bool or type(allow_paid) is not bool
            or type(allow_paid_fallback) is not bool):
        raise HTTPException(400, "请检查处理条数、分数和付费选项")
    if not store.config.EMAIL_ENRICH_ENABLED:
        return {"ok": False, "error": "邮箱补全已关闭"}
    recs = store.list_records(conclusion="通过")
    todo = [r for r in recs if is_missing(r.get("email")) and (r.get("agent") or "").strip()]
    todo.sort(key=lambda r: r["id"])
    if todo and not proxy_runtime.check_once():
        return {"ok": False, "error": proxy_runtime.status()["message"]}

    hit = miss = skip = phone_only = 0
    done, cache = [], BrokerCache(limit=max(64, min(limit, len(todo))))
    for r in todo[:limit]:
        result = enrich_record(r, dry_run=dry_run, cache=cache, min_conf=min_conf, allow_paid=allow_paid,
                               allow_paid_fallback=allow_paid_fallback)
        if result["status"] == "hit":
            hit += 1
        elif result["status"] == "phone_only":
            phone_only += 1
        elif result["status"] in ("miss", "free_miss"):
            miss += 1
        else:
            skip += 1
        done.append({"id": r["id"], "agent": r["agent"], "email": None, "phone": result.get("phone") or "",
                     "score": 0, **result})
    return {"ok": True, "pending": len(todo), "hit": hit, "phone_only": phone_only, "miss": miss,
            "skip": skip, "dry_run": dry_run, "done": done}


@app.post("/api/records")
def api_record_create(body: dict):
    raise HTTPException(410, "人工录入和判定功能已移除，请使用自动核查")


@app.get("/api/records/{record_id}")
def api_record_get(record_id: int):
    row = store.get_record(record_id, include_trace=True)
    if row is None:
        raise HTTPException(404, "记录不存在")
    if not row.get("reviewed") and _street_review_reason(row):
        row["street_review_revision"] = manual_street.revision(row)
        row["street_can_reject"] = True
        row["street_review_blocker"] = manual_street.blocker(row)
        from server.shot_paths import other_listing_photos
        with closing(store._con()) as con:
            row["other_listing_photos"] = other_listing_photos(con, row, store.config.SHOTS_DIR)
    return _record_presentation(row)


@app.post("/api/records/{record_id}/approve-street")
def api_approve_street(record_id: int, body: dict):
    return _decide_street(record_id, body, approve=True)


@app.post("/api/records/{record_id}/reject-street")
def api_reject_street(record_id: int, body: dict):
    return _decide_street(record_id, body, approve=False)


def _decide_street(record_id, body, *, approve):
    with _task_start_lock:
        if task_start_guard.legacy_running():
            raise HTTPException(409, "历史专项复核正在运行，请稍后再确认")
        current = store.get_record(record_id)
        if (not current or current.get("reviewed") or not _street_review_reason(current)
                or body.get("revision") != manual_street.revision(current)):
            raise HTTPException(409, "记录已变化或不属于街景存疑列表，请刷新")
        if body.get("confirmed") is not True:
            raise HTTPException(400, "请确认所选街景属于目标楼，且未发现首层营业铺面" if approve else "请确认人工不通过")
        try:
            if not approve:
                store.reject_street_review(current)
                return {"ok": True, "id": record_id, "conclusion": "不通过"}
            quality, message = manual_street.prepare(
                current, body.get("views"), independent_office=body.get("independent_office"),
                no_storefront=body.get("no_storefront"))
            store.approve_street_review(current, quality, message)
        except store.ManualReviewPreserved as exc:
            raise HTTPException(409, str(exc)) from exc
        except (ValueError, OSError) as exc:
            raise HTTPException(422, str(exc) if isinstance(exc, ValueError) else "图片读取失败") from exc
    return {"ok": True, "id": record_id, "conclusion": "通过"}


@app.get("/api/records/{record_id}/retry")
def api_record_retry_plan(record_id: int):
    row = store.get_record(record_id)
    if row is None:
        raise HTTPException(404, "记录不存在")
    return {**record_retry.plan(row), "expected_created_at": row["created_at"],
            "expected_revision": record_retry.revision(row), "address": row["address"]}


def _check_retry_available():
    if task_running() or address_evidence.running() or _email_record_lock.locked():
        raise HTTPException(409, "已有核查、地址取证或邮箱任务在运行，请结束后再重试")


@app.post("/api/retries/plan")
def api_retries_plan(body: dict):
    try:
        return batch_retry.plan(body.get("ids"))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/retries")
def api_retries(body: dict):
    with _task_start_lock:
        _check_retry_available()
        try:
            params, accepted, skipped = batch_retry.prepare(body.get("items"))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not accepted:
            return JSONResponse(status_code=409, content=dict(
                ok=False, detail="没有可重试的记录", accepted=[], skipped=skipped))
        tid = uuid.uuid4().hex[:8]
        start_task(tid, params)
        return dict(ok=True, task_id=tid, accepted=accepted, skipped=skipped,
                    workers=params["workers"], target=params["target"])


@app.post("/api/legacy-reviews/plan")
def api_legacy_reviews_plan(body: dict):
    """显式历史完整复核预览；不领取、不请求外部证据、不写入记录。"""
    from server import legacy_review
    try:
        return legacy_review.plan(body.get("ids"), [body.get("price_min"), body.get("price_max")])
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _check_legacy_available():
    _check_retry_available()
    if (excel_export.backfill_status().get("running")
            or _addr_correct_snapshot().get("running") or blind_review._busy.locked()):
        raise HTTPException(409, "补图、地址纠正或图片复核仍在运行，请全部空闲后再开始历史复核")


@app.post("/api/legacy-reviews")
def api_legacy_reviews(body: dict):
    """仅服务器验证后的历史快照进入完整流程，复用主任务互斥锁。"""
    from server import legacy_review
    with _task_start_lock:
        _check_legacy_available()
        try:
            params, accepted, skipped = legacy_review.prepare(
                body.get("items"), [body.get("price_min"), body.get("price_max")])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not accepted:
            return JSONResponse(status_code=409, content=dict(
                ok=False, detail="没有可完整复核的历史记录", accepted=[], skipped=skipped))
        tid = uuid.uuid4().hex[:8]
        start_task(tid, params)
        return dict(ok=True, task_id=tid, accepted=accepted, skipped=skipped,
                    workers=params["workers"], target=params["target"], mode="legacy_full_review")


@app.post("/api/records/{record_id}/retry")
def api_record_retry(record_id: int, body: dict):
    with _task_start_lock:
        _check_retry_available()
        row = store.get_record(record_id)
        if row is None:
            raise HTTPException(404, "记录不存在")
        if not body.get("expected_created_at") or not body.get("expected_revision"):
            raise HTTPException(400, "请重新打开重试确认，缺少记录版本")
        if (body["expected_created_at"] != row["created_at"]
                or body["expected_revision"] != record_retry.revision(row)):
            raise HTTPException(409, "该记录已变化，请刷新后重新确认重试")
        supplied = "price_min" in body or "price_max" in body
        budget = [body.get("price_min"), body.get("price_max")] if supplied else None
        if supplied and not record_retry.valid_budget(budget):
            raise HTTPException(400, "请填写有效预算，0≤最低月租<最高月租")
        decision = record_retry.plan(row, budget)
        if not decision["eligible"]:
            raise HTTPException(409, decision["reason"])
        if decision["requires_budget"]:
            raise HTTPException(400, "历史记录缺少原预算，请明确填写最低和最高月租")
        prepared = record_retry.prepare(row, budget)
        tid = uuid.uuid4().hex[:8]
        start_task(tid, prepared["params"])
        return {"ok": True, "task_id": tid, "phase": decision["phase"], "budget": decision["budget"]}


@app.put("/api/records/{record_id}")
def api_record_update(record_id: int, body: dict):
    old = store.get_record(record_id)
    if old is None:
        raise HTTPException(404, "记录不存在")
    if any(k in body for k in ("conclusion", "reviewed", "manual_review")):
        raise HTTPException(410, "人工判定功能已移除，结论由自动核查生成")
    fields = {}
    for k in _EDITABLE_FIELDS:
        if k in body:
            v = body[k]
            if v is None:
                v = ""
            v = str(v).strip() if k != "reviewed" else int(bool(v))
            fields[k] = v
    if old["conclusion"] == "核查中":
        raise HTTPException(409, "该记录正在核查，请结束后再编辑资料")
    addr = fields.get("address", old.get("address", ""))
    if "address" in fields and not addr:
        raise HTTPException(400, "地址不能为空")
    if not fields:
        raise HTTPException(400, "没有可更新的字段")
    # 手动改地址/链接时也要守楼栋级唯一：排除自己后仍命中别条就拒绝，
    # 否则编辑一条旧记录就能造出同一栋楼的第二个核查记录。
    if "address" in fields or "listing_url" in fields:
        url = str(fields.get("listing_url", old.get("listing_url", "")) or "").strip()
        if store.has_record_for_address(addr, url, exclude_id=record_id):
            raise HTTPException(409, "库内已有该地址/该链接的核查记录，不重复保存")
    if any(k in fields and fields[k] != old.get(k) for k in
           ("address", "price", "area", "agent", "phone", "email", "listing_url", "source")):
        fields["quality"] = {}  # 手工改过字段，不能沿用旧的核价及来源。
        # 编辑地址不会重拍截图。连续编辑（包括改电话等）仍要记住原图属于哪个地址。
        quality = old.get("quality") or {}
        if (addr != old.get("address") or "evidence_address" in quality
                or (quality and old.get("step2") and old.get("screenshots"))):
            fields["quality"]["evidence_address"] = quality.get("evidence_address", old.get("address"))
            if "street_export" in quality and all(fields.get(k, old.get(k)) == old.get(k)
                                                   for k in ("address", "listing_url")):
                fields["quality"]["street_export"] = quality["street_export"]
    if not store.update_record(record_id, expected_record=old, **fields):
        raise HTTPException(409, "该记录已变化，请刷新后重新编辑")
    return {"ok": True}


@app.put("/api/records/{record_id}/street-views")
def api_street_views(record_id: int, body: dict):
    old = store.get_record(record_id)
    if old is None:
        raise HTTPException(404, "记录已删除")
    choices = body.get("choices")
    if not isinstance(choices, dict) or not choices or any(type(v) is not bool for v in choices.values()):
        raise HTTPException(400, "请选择本条记录的街景")
    # 请求只能给已归档的截图勾选或取消，不接受文件路径，也不能把地图错误页选为街景。
    available = {Path(p).name: Path(p) for p in old["screenshots"] if p
                 and excel_export.is_street_photo(Path(p).name)}
    if set(choices) != set(available) or body.get("previous") != old["quality"].get("street_export"):
        raise HTTPException(409, "街景或选图结果已变化，请重新打开复核页")
    for name, use in choices.items():
        if use and (available[name].resolve().parent != SHOTS or not available[name].is_file()):
            raise HTTPException(400, "勾选的街景原文件不可用，请取消勾选后再保存")
    if not store.save_street_export(record_id, old, choices):
        raise HTTPException(409, "记录已变化，请重新打开复核页")
    return {"ok": True}


@app.delete("/api/records/{record_id}")
def api_record_delete(record_id: int):
    with _task_start_lock:
        _guard_record_ids()
        if not store.delete_record(record_id):
            raise HTTPException(404, "记录不存在")
    return {"ok": True}


# ---------- 运行状态 / 补充核查 ----------

@app.get("/api/debug/last_task")
def api_debug_last_task(tid: str = "", keyword: str = "交叉"):
    """临时调试：返回任务日志历史（排查交叉查询/工人池用）。

    tid 空 = 列出全部任务摘要；keyword 为空返回全部日志尾部，否则只返回匹配行。"""
    if not tid:
        return {"tasks": [{"task_id": k, "done": v.done,
                           "history_len": len(v.history)} for k, v in RUNNERS.items()]}
    r = RUNNERS.get(tid)
    if r is None:
        raise HTTPException(404, "task not found")
    hist = r.history
    if keyword:
        hist = [e for e in hist if keyword in e.get("message", "")]
    return {"task_id": tid, "done": r.done, "stopped": r.stopped,
            "history_len": len(r.history), "matches": len(hist),
            "tail": hist[:60]}


@app.get("/api/state-cities/{state}")
def api_state_cities(state: str):
    """某州的全量城市清单（state_cities 缓存优先；缓存为空时前端已用内置短清单）。

    超级轮次的勾选框用它展示全部可跑城市，而不只是内置的几个大城市。"""
    from server import state_cities
    code = (state or "").strip().upper()
    if len(code) != 2 or not code.isalpha():
        raise HTTPException(400, "州缩写不合法")
    try:
        cities = state_cities.discover(code)
    except Exception:
        cities = []
    if not cities:
        raise HTTPException(503, "该州城市清单尚未缓存且现场发现失败，稍后再试")
    return {"state": code, "cities": cities}


@app.get("/api/proxy/status")
def api_proxy_status():
    return proxy_runtime.status()


@app.post("/api/proxy/recheck")
def api_proxy_recheck():
    proxy_runtime.request_recheck()
    return proxy_runtime.status()


@app.get("/api/status")
def api_status():
    """采集和重试共用主任务状态。旧版补充核查状态字段仅用于兼容。

    附带当前任务 id 与步骤：页面刷新后靠它恢复运行界面、重连 SSE。"""
    tid, runner = active_task()
    latest = next(reversed(RUNNERS.values()), None) if not runner else None
    last_progress = getattr(latest, "source_progress", None)
    return {**_task_snapshot(tid, runner), "task_running": task_running(),
            "last_pause_reason": getattr(latest, "pause_reason", "") if latest and latest.done else "",
            "last_remaining_cities": list(getattr(latest, "remaining_cities", ()) or ()) if latest and latest.done else [],
            "last_sources": last_progress.snapshot() if last_progress and latest.done else None,
            "last_collection_health": latest.collection_health() if latest and latest.done and callable(
                getattr(latest, "collection_health", None)) else None,
            "recheck_running": False,
            "recheck_record_id": None,
            "oc_breaker": opencorporates.breaker_status()}


@app.get("/api/collection-health")
def api_collection_health():
    """只读采集计数和本地告警；重启后仍可读取上次任务快照。"""
    _, runner = active_task()
    latest = runner or next(reversed(RUNNERS.values()), None)
    if latest and callable(getattr(latest, "collection_health", None)):
        return latest.collection_health()
    import json
    try:
        report = json.loads((store.config.DATA_DIR / "collection_health.json").read_text(encoding="utf-8"))
        return report if isinstance(report, dict) else {}
    except (OSError, ValueError):
        return {}


def _task_snapshot(tid, runner):
    """轮询与结束事件使用同一组计数。结束时必须读取原任务，不能查询下一个活动任务。"""
    p = (getattr(runner, "params", None) or {}) if runner else {}
    dispatch_status = getattr(runner, "dispatch_status", None)
    progress = getattr(runner, "source_progress", None)
    dispatch = dispatch_status() if callable(dispatch_status) else None
    workers = {str(k): dict(v) for k, v in dict(getattr(runner, "worker_stats", {}) or {}).items()}
    if dispatch and dispatch.get("wait_summary") and not runner.done and not runner.stopped:
        for wid in range(1, int(p.get("workers") or 0) + 1):
            workers.setdefault(str(wid), {})["waiting_reason"] = (
                "" if wid in dispatch["busy"] else dispatch["wait_summary"])
    return {"task_id": tid, "stopped": bool(getattr(runner, "stopped", False)),
            "schedule_id": p.get("schedule_id", ""), "stop_at": p.get("stop_at"),
            "deadline_stopped": bool(getattr(runner, "deadline_stopped", False)),
            "current_step": getattr(runner, "current_step", "") or "",
            # ---- 进度面板用：时间 + 计数 + 每个工人的实时状态 ----
            "started_at": getattr(runner, "started_at", 0.0) or 0.0,
            "approved": getattr(runner, "approved", 0) or 0,
            "processed": getattr(runner, "processed", 0) or 0,
            "target": int(p.get("target") or 0),
            "retry_batch": bool(p.get("_retry_items")),
            "workers_n": int(p.get("workers") or 0),
            "city": p.get("city") or "", "state": p.get("state") or "",
            "price_min": p.get("price_min") or 0, "price_max": p.get("price_max") or 0,
            # 全州模式（超级轮次）：城市维度进度
            "scope": p.get("scope") or "city",
            "city_index": int(getattr(runner, "city_index", 0) or 0),
            "city_total": int(getattr(runner, "city_total", 0) or 0),
            "city_name": getattr(runner, "city_name", "") or "",
            "pause_reason": getattr(runner, "pause_reason", "") or "",
            "remaining_cities": list(getattr(runner, "remaining_cities", ()) or ()),
            "dispatch": dispatch,
            "source_status": progress.snapshot() if progress else None,
            "collection_health": runner.collection_health() if runner and callable(
                getattr(runner, "collection_health", None)) else None,
            "workers": workers}


@app.post("/api/records/{record_id}/recheck34")
def api_record_recheck34(record_id: int):
    raise HTTPException(410, "人工补充核查入口已移除，请使用记录的重试入口")


# ---------- 历史清理 ----------

@app.get("/api/history/stats")
def api_history_stats():
    """各历史表条数（清空前确认）。"""
    return store.history_stats()


@app.post("/api/history/clear")
def api_history_clear(body: dict):
    """清空核查记录 + 失败档案；include_known/include_smarty_cache 可选。"""
    with _task_start_lock:
        _guard_record_ids()
        out = store.clear_history(
            include_known=bool(body.get("include_known")),
            include_smarty_cache=bool(body.get("include_smarty_cache")),
        )
    return {"ok": True, **out}


@app.post("/api/history/backfill-standard-addresses")
def api_history_backfill_standard_addresses():
    """把 Smarty 绿卡里已保存的 USPS 标准地址回填到「通过」记录（幂等，可重复执行）。"""
    return {"ok": True, **store.backfill_standard_addresses()}


# ---------- 批量纠正地址（调用 Smarty，后台任务） ----------

_addr_correct_lock = threading.Lock()
_addr_correct_job = {
    "running": False, "finished": False, "stop": False,
    "total": 0, "done": 0, "corrected": 0, "cached": 0, "failed": 0,
    "error": "", "samples": [],
}


def _addr_correct_snapshot() -> dict:
    with _addr_correct_lock:
        return {k: (list(v) if isinstance(v, list) else v)
                for k, v in _addr_correct_job.items()}


def _addr_correct_worker() -> None:
    """逐条调用 Smarty 拿 USPS 标准地址并写回「通过」记录的 address。

    只处理核查成功记录；保留 address_norm 原值，楼栋去重/缓存 key 不受影响；
    遇到 402/额度耗尽立即停，避免几百条记录继续白跑。
    """
    try:
        # 只纠正最终核查成功的记录（结论「通过」），不碰淘汰/未完成记录
        recs = store.list_records(conclusion="通过")
        if recs and not proxy_runtime.check_once():
            raise RuntimeError(proxy_runtime.status()["message"])
        with _addr_correct_lock:
            _addr_correct_job["total"] = len(recs)
        for rec in recs:
            with _addr_correct_lock:
                if _addr_correct_job["stop"]:
                    break
            res = smarty.standardize_address(rec.get("address") or "",
                                             tag=f"r{rec['id']}")
            if res.get("status") == "quota":
                with _addr_correct_lock:
                    _addr_correct_job["error"] = res.get("message") or "Smarty 额度/订阅不可用"
                break
            std = res.get("standard") or ""
            if std and std != (rec.get("address") or ""):
                store.set_record_display_address(rec["id"], std)
                with _addr_correct_lock:
                    _addr_correct_job["corrected"] += 1
                    if len(_addr_correct_job["samples"]) < 8:
                        _addr_correct_job["samples"].append(
                            {"id": rec["id"], "from": rec.get("address") or "", "to": std})
            elif res.get("cached"):
                with _addr_correct_lock:
                    _addr_correct_job["cached"] += 1
            else:
                with _addr_correct_lock:
                    _addr_correct_job["failed"] += 1
            with _addr_correct_lock:
                _addr_correct_job["done"] += 1
    except Exception as e:
        with _addr_correct_lock:
            _addr_correct_job["error"] = f"{type(e).__name__}: {e}"
    finally:
        with _addr_correct_lock:
            _addr_correct_job["running"] = False
            _addr_correct_job["finished"] = True


@app.post("/api/history/correct-addresses")
def api_history_correct_addresses():
    """启动一键纠正核查成功（通过）记录地址（后台任务，立即返回进度句柄）。"""
    with _task_start_lock:
        if task_start_guard.legacy_running():
            raise HTTPException(409, "历史专项复核正在运行，请结束后再纠正地址")
        with _addr_correct_lock:
            if _addr_correct_job["running"]:
                raise HTTPException(409, "地址纠正任务正在运行")
            _addr_correct_job.update({
                "running": True, "finished": False, "stop": False,
                "total": 0, "done": 0, "corrected": 0, "cached": 0, "failed": 0,
                "error": "", "samples": [],
            })
    # Publish the busy flag atomically with admission; launch outside both locks.
    threading.Thread(target=_addr_correct_worker, daemon=True,
                     name="address-correct").start()
    return _addr_correct_snapshot()


@app.get("/api/history/correct-addresses/status")
def api_history_correct_addresses_status():
    """查询一键纠正地址任务进度。"""
    return _addr_correct_snapshot()


@app.post("/api/history/correct-addresses/stop")
def api_history_correct_addresses_stop():
    """请求停止一键纠正地址任务（当前这条处理完后停）。"""
    with _addr_correct_lock:
        _addr_correct_job["stop"] = True
    return {"ok": True}


# ---------- 调试 ----------

@app.post("/api/debug/mine-suites")
def api_debug_mine_suites(body: dict):
    """调试：测试大楼房间号挖掘（Smarty API → 官网部件，调用生产函数）。"""
    address = (body.get("address") or "").strip()
    if not address:
        raise HTTPException(400, "address 必填")
    if not proxy_runtime.check_once():
        raise HTTPException(503, proxy_runtime.status()["message"])
    api = smarty.api_mine_suites(address, max_suites=6)
    if api is not None:
        return {"source": "api", "suites": api}
    suites = smarty.web_mine_suites(address, max_suites=6)
    return {"source": "web-widget", "suites": suites,
            "error": smarty._web_mine_last_error}


# ---------- 收录地址表 ----------

@app.get("/api/known")
def api_known():
    return store.list_known()


@app.get("/api/known/excluded")
def api_known_excluded():
    return store.list_known_excluded()


@app.post("/api/known")
def api_known_import(body: dict):
    items = list(body.get("addresses") or [])
    text = body.get("text") or ""
    if text:
        items += text.replace("\r", "").split("\n")
    items = [i.strip() for i in items if i and i.strip()]
    if not items:
        raise HTTPException(400, "没有可导入的地址")
    added = store.import_known_addresses(items, source="manual")
    return {"ok": True, "added": added}


@app.put("/api/known/{kid}")
def api_known_update(kid: int, body: dict):
    status = store.update_known_address(kid, body.get("address") or "")
    if status == "empty":
        raise HTTPException(400, "地址必填")
    if status == "duplicate":
        raise HTTPException(400, "该地址已存在于收录表（归一化后重复）")
    if status == "notfound":
        raise HTTPException(404, "收录地址不存在")
    return {"ok": True}


@app.delete("/api/known/{kid}")
def api_known_delete(kid: int):
    if not store.remove_known_by_id(kid):
        raise HTTPException(404, "收录地址不存在")
    return {"ok": True}


@app.post("/api/known/batch_delete")
def api_known_batch_delete(body: dict):
    deleted = store.remove_known_ids(body.get("ids") or [])
    if not deleted:
        raise HTTPException(400, "没有可删除的条目")
    return {"ok": True, "deleted": deleted}


@app.post("/api/known/batch_update")
def api_known_batch_update(body: dict):
    r = store.update_known_batch(body.get("items") or [])
    if r["ok"] == 0 and (r["duplicate"] or r["empty"] or r["notfound"]):
        detail = []
        if r["duplicate"]:
            detail.append(f"{r['duplicate']} 条与其他地址重复")
        if r["empty"]:
            detail.append(f"{r['empty']} 条地址为空")
        if r["notfound"]:
            detail.append(f"{r['notfound']} 条 ID 不存在")
        raise HTTPException(400, "；".join(detail))
    return {"ok": True, **r}


@app.post("/api/known/import_excel")
async def api_known_import_excel(file: UploadFile = File(...)):
    """导入 Excel 收录地址（.xlsx）。

    解析规则：逐行逐格扫描，凡是像地址的文本（含逗号或数字开头，长度 ≥8）
    都收进来；表头/备注等非地址文本会被过滤。与流水线同一套归一化去重。"""
    import io
    import re as _re
    import openpyxl

    data = await file.read()
    if not data:
        raise HTTPException(400, "文件为空")
    if len(data) > 4 and data[:4] != b"PK\x03\x04":
        raise HTTPException(400, "只支持 .xlsx 格式（旧版 .xls 请先另存为 .xlsx）")
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as e:
        raise HTTPException(400, f"Excel 读取失败: {type(e).__name__}")
    addrs = []
    try:
        for row in wb.active.iter_rows(values_only=True):
            for cell in row:
                if not isinstance(cell, str):
                    continue
                s = cell.strip()
                if len(s) < 8:
                    continue
                if _re.match(r"^\d", s) and ("," in s or " " in s):
                    addrs.append(s)
                elif _re.match(r"^[A-Z0-9]", s) and s.count(",") >= 2:
                    addrs.append(s)   # "Ste 302A, 1150 N State St, Chicago, IL" 类倒装
    finally:
        wb.close()
    if not addrs:
        raise HTTPException(400, "Excel 里没有解析到地址（需要一行一个地址的文本列）")
    added = store.import_known_addresses(addrs, source="excel")
    return {"ok": True, "total": len(addrs), "added": added}


@app.get("/api/known/export")
def api_known_export():
    """导出收录地址表 Excel（编号 + 地址两列，按 ID 倒序与页面一致）。"""
    import io
    import urllib.parse
    import openpyxl

    items = store.list_known()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "收录地址表"
    ws.append(["编号", "地址"])
    for k in items:
        ws.append([k["id"], k["raw"]])
    ws.column_dimensions["A"].width = 8
    ws.column_dimensions["B"].width = 60
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = urllib.parse.quote("收录地址表.xlsx")
    return StreamingResponse(
        buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"})


# ---------- 任务 ----------

def _scheduled_stop(task_id, deadline):
    # 独立于外部调度器，按墙上时间检查，电脑从睡眠恢复也不会继续跑完整时段。
    while True:
        with _task_start_lock:
            runner = RUNNERS.get(task_id)
            if runner is None or runner.done or runner.stopped:
                return
            left = deadline - time.time()
            if left <= 0:
                runner.deadline_stopped = True
                runner.emit("本段采集已到计划停止时间，正在安全收尾")
                runner.stop()
                return
        time.sleep(min(10, left))


@app.post("/api/tasks")
def api_task_start(body: dict):
    # 数据源支持多选："loopnet" 或 "loopnet,crexi,..."（流水线按页轮询汇流）
    raw = str(body.get("source") or "loopnet")
    sel = [s.strip().lower() for s in raw.split(",") if s.strip()] or ["loopnet"]
    bad = [s for s in sel if s not in FEEDS]
    if bad:
        raise HTTPException(400, "未知数据源：" + ",".join(bad)
                            + "（可选：" + " / ".join(FEEDS.keys()) + "）")
    # 多城市轮次（scope=state）：城市由前端多选勾选，选几个跑几个；
    # 一个都不选时后端回退为自动发现全州城市。
    scope = str(body.get("scope") or "city").strip().lower()
    if scope not in ("city", "state"):
        raise HTTPException(400, "scope 只能是 city 或 state")
    cities_in = body.get("cities") or []
    if not isinstance(cities_in, list):
        cities_in = [c.strip() for c in str(cities_in).split(",") if c.strip()]
    cities_in = [str(c).strip() for c in cities_in if str(c).strip()][:400]
    if "business_search" in body:
        if type(body["business_search"]) is not bool:
            raise HTTPException(400, "同址商户检索必须为布尔值")
        if body["business_search"] and store.config.SERPER_API_KEY in ("", None, "test-api-key"):
            raise HTTPException(400, "未配置 Serper，请取消勾选同址商户检索或先配置密钥")
    params = {
        "business_search": body.get("business_search"),
        "city": (body.get("city") or "").strip(),
        "state": (body.get("state") or "").strip().upper(),
        "price_min": body.get("price_min") or 0,
        "price_max": body.get("price_max") or 2000,
        "target": min(int(body.get("target") or 3), 500),
        "workers": min(max(int(body.get("workers") or 6), 1), 6),
        "listing_urls": body.get("listing_urls") or "",
        "source": ",".join(sel),
        "scope": scope,
        "cities": cities_in,
        "max_hours": min(max(float(body.get("max_hours") or 24), 0.5), 240),
    }
    if "stop_at" in body:
        deadline = body["stop_at"]
        schedule_id = body.get("schedule_id")
        if (type(deadline) not in (int, float) or not time.time() < deadline <= time.time() + 86400
                or not isinstance(schedule_id, str) or len(schedule_id) != 32
                or any(c not in "0123456789abcdef" for c in schedule_id)):
            raise HTTPException(400, "请检查计划编号和停止时间")
        params.update(stop_at=deadline, schedule_id=schedule_id)
        group = body.get("recovery_group")
        if isinstance(group, str) and len(group) == 32 and all(c in "0123456789abcdef" for c in group):
            params["recovery_group"] = group
    # 普通任务重启也要沿用尚未人工完成的验证，不能把重启当作解除限制。
    holds = body.get("verification_holds")
    if isinstance(holds, list):
        params["verification_holds"] = [k for k in sel if k in holds]
    if scope == "state":
        if not params["state"]:
            raise HTTPException(400, "多城市轮次请选择州")
        params["city"] = ""      # 城市 = cities 清单（或自动发现兜底）
    elif not params["city"] or not params["state"]:
        raise HTTPException(400, "城市和州缩写必填")
    task_id = uuid.uuid4().hex[:8]
    # 同一进程内浏览器目录和网络暂停信号共用，避免第二个任务覆盖首个任务。
    with _task_start_lock:
        if address_evidence.running():
            raise HTTPException(409, "地址取证正在运行，请完成后再启动核查")
        if task_running():
            raise HTTPException(409, "已有任务正在运行，请等待完成或停止后再启动")
        start_task(task_id, params)
        if "stop_at" in params:
            threading.Thread(target=_scheduled_stop, args=(task_id, params["stop_at"]),
                             name=f"stop-{task_id}", daemon=True).start()
    return {"task_id": task_id}


@app.get("/api/tasks/last-evidence")
def api_last_evidence():
    from server.task_evidence import last_task
    return last_task()


@app.get("/api/tasks/{task_id}/events")
def api_task_events(task_id: str):
    runner = RUNNERS.get(task_id)
    if runner is None:
        raise HTTPException(404, "任务不存在")

    def done_event():
        return "event: done\ndata: " + _json(_task_snapshot(task_id, runner)) + "\n\n"

    def gen():
        # 基于日志历史的游标推送：新连接先回放 history（刷新页面后能看到
        # 之前的进度），再等新日志；任务完成且日志发完即结束。
        idx = 0
        while True:
            hist = runner.history
            while idx < len(hist):
                ev = hist[idx]
                idx += 1
                if ev.get("__done__"):
                    yield done_event()
                    return
                if "__evidence__" in ev:
                    yield "event: evidence\ndata: " + _json(ev["__evidence__"]) + "\n\n"
                    continue
                if "__screenshot__" in ev:
                    yield "event: screenshot\n" + "data: " + _json(ev["__screenshot__"]) + "\n\n"
                    continue
                yield "data: " + _json(ev) + "\n\n"
            if runner.done and idx >= len(runner.history):
                yield done_event()
                return
            time.sleep(0.4)   # 轮询日志历史，事件流低频足够

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@app.post("/api/tasks/{task_id}/stop")
def api_task_stop(task_id: str):
    with _task_start_lock:
        runner = RUNNERS.get(task_id)
        if runner is None:
            raise HTTPException(404, "任务不存在")
        # 与新任务启动原子互斥，旧页面不能停止后续地址取证。
        if not runner.done:
            runner.stop()
    return {"ok": True}


# ---------- 截图 ----------

@app.head("/api/screenshot", include_in_schema=False)
@app.get("/api/screenshot")
def api_screenshot(path: str, variant: Literal["original", "thumb", "preview"] = "original",
                   if_none_match: Annotated[str, Header()] = ""):
    return screenshot_response(path, SHOTS, store.config.DATA_DIR / "image_cache", variant, if_none_match)


# ---------- Excel 导出（SOP 输出物） ----------

@app.get("/api/export")
def api_export(conclusion: str = "通过", sheet: str = "", source: str = "",
               ids: str = "", date: str = "", id_scope: str = "", by: str = "",
               keyword: str = "", direct_only: bool = False, complete_only: bool = False,
               latest_only: bool = False, date_from: str = "", date_to: str = "",
               exclude_exported: bool = False):
    """导出核查结果 Excel（12 列 + 数据源列 + 内嵌 smarty/街景/查重截图）。

    by="display"（默认）：ids 是「显示 ID」（"1-100"），按 id_scope 指定的结论列表
    （通过/不通过/待人工，各自独立从1编号）解析；id_scope=all 时按全部记录编号；
    by="physical"：ids 是物理主键（行内单条导出按钮用，绕过显示ID翻译）；
    无 ids：按 conclusion/source/date 筛选导出。
    """
    try:
        picked = store.parse_id_expression(ids)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if picked:
        if (by or "display").strip().lower() == "physical":
            physical = picked
        else:
            scope = id_scope.strip() or conclusion
            if scope not in (*_CONCLUSIONS, "待人工", "待核查", "all"):
                scope = ""
            if scope and scope != "all":
                physical = store.resolve_record_ids(ids, conclusion=scope)
            else:
                physical = store.resolve_record_ids(ids)
        by_id = {r["id"]: r for r in store.list_records(direct_only=direct_only)}
        recs = [by_id[i] for i in physical if i in by_id]
        if not recs:
            raise HTTPException(404, "所选记录不存在（可能已被删除）")
        default_sheet = "核查记录" if len(recs) > 1 else "核查记录1条"
    else:
        src = source.strip().lower()
        d = date.strip()
        recs = [r for r in store.list_records(source=src, date=d, keyword=keyword.strip(), direct_only=direct_only)
                if r.get("conclusion") == conclusion]
        if not recs:
            who = {"crexi": "（Crexi 线）", "loopnet": "（LoopNet 线）"}.get(src, "")
            raise HTTPException(404, f"没有结论为「{conclusion}」的核查记录{who}"
                                     f"（{d}）" if d else
                                     f"没有结论为「{conclusion}」的核查记录{who}")
        recs.reverse()  # list_records 为倒序，导出按时间正序
        default_sheet = f"核查{conclusion}记录" + (f" {d}" if d else "")
    from server import export_history
    try:
        recs = export_history.select_dates(recs, latest_only=latest_only,
                                           date_from=date_from, date_to=date_to)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if not recs:
        raise HTTPException(404, "所选日期没有可导出的记录")
    if complete_only:
        recs = [r for r in recs if r["conclusion"] == "通过"
                and {"phone", "email"} <= direct_links(r["agent"], r["phone"], r["email"]).keys()]
        if not recs:
            raise HTTPException(404, "没有联系人、有效电话和邮箱齐全的通过记录")
    stats = {}
    try:
        path = excel_export.export_records(recs, sheet_name=sheet or default_sheet, export_stats=stats,
                                           exclude_exported=exclude_exported, track_export=True)
    except excel_export.NoExportablePhotos as exc:
        raise HTTPException(409, str(exc)) from None
    return FileResponse(path, filename=Path(path).name,
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"X-Export-Count": str(stats.get("exported", 0)),
                                 "X-Export-Skipped": str(len(stats.get("excluded_ids", []))),
                                 "X-Export-Duplicates": str(len(stats.get("duplicate_ids", []))),
                                 "X-Export-Previous": str(len(stats.get("previously_exported_ids", [])))})


@app.get("/api/photo-backfill-status")
def api_photo_backfill_status():
    """后台补图进度（导出时缺照片的记录在后台补，前端轮询提示用户）。"""
    return excel_export.backfill_status()


@app.post("/api/photo-backfill")
def api_photo_backfill(body: dict):
    """显式补图；普通导出不会自动启动街景识图。"""
    allow_streetview = body.get("allow_streetview", False)
    if type(allow_streetview) is not bool:
        raise HTTPException(400, "街景核实选项必须为布尔值")
    ids = body.get("ids")
    if ids is not None and (not isinstance(ids, list) or not ids
                           or any(type(i) is not int or not 0 < i < 2**63 for i in ids)):
        raise HTTPException(400, "请选择有效的物理记录ID")
    with _task_start_lock:
        if task_running() or address_evidence.running():
            raise HTTPException(409, "请先暂停当前采集或核查，再补图")
        records = store.list_records(conclusion="通过")
        if ids is not None:
            selected = set(ids)
            records = [r for r in records if r["id"] in selected]
        if not records:
            raise HTTPException(404, "没有可补图的通过记录")
        started = excel_export.start_photo_backfill_async(records, allow_streetview=allow_streetview)
    return dict(ok=started, status=excel_export.backfill_status())


def _json(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False)


app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="warning")
