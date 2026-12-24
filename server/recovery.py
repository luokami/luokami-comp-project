"""只在同城、同来源、同预算的后续自动任务中恢复新记录。"""
import json
import math
import re
import time
from datetime import datetime
from typing import NamedTuple
from urllib.parse import urlsplit

from . import record_retry, store
from .addrutil import listing_parts, matches_location, same_building
from .listing_quality import Evidence
from .shot_paths import listing_photos


class Ticket(NamedTuple):
    row: dict
    resume: dict | None
    explicit: bool = False
    mode: str = "retry"
    attempt_id: str = ""


def smarty_marker(report, budget, *, suite=False, resumed=False, photo_listing=True):
    """发送状态不明不重放。鉴权或额度恢复后可由用户另起任务重查。"""
    if report.get("kind") in {"auth", "quota"}:
        return {}
    if report.get("kind") in {"uncertain_delivery", "service"} or resumed:
        return {"smarty_hold": True}
    if report.get("kind") == "rate_limit" and not report.get("retryable"):
        return {"smarty_hold": True}
    if not report.get("retryable") or report.get("kind") not in {"network", "rate_limit"}:
        return {}
    now = time.time()
    wait = max(60, report.get("retry_after_s", 0))
    if wait >= 86400:
        return {"smarty_hold": True}
    return {"smarty_resume": dict(budget=list(budget), suite=suite, photo_listing=photo_listing,
                                  after=now + wait, expires=now + 86400)}


def due(city, state, budget, sources, domains, *, limit=20):
    """仅重用经过站点及城市核验的挂牌。无标记的历史记录不参加。"""
    now = time.time()
    count = 0
    for row in store.recovery_rows(city, sources):
        if not matches_location(row["address"], city, state):
            continue
        try:
            link = urlsplit(row["listing_url"] or "")
            domain = domains[row["source"]]
            if link.scheme != "https" or link.netloc.lower() not in (domain, "www." + domain):
                continue
            check = json.loads(row["price_check"])
            resume = check.get("smarty_resume")
            if resume:
                if (row["conclusion"] != "待重试" or resume["budget"] != list(budget)
                        or not resume["after"] <= now < resume["expires"]):
                    continue
                terms = row["quality"].get("terms", {})
                payable = max(terms.get("base_monthly") or 0, terms.get("known_monthly") or 0,
                              terms.get("quoted_total_monthly") or 0)
                if (not terms.get("base_monthly") or not terms.get("area_sf")
                        or not budget[0] <= payable <= budget[1]
                        or row["quality"].get("conflicts")):
                    continue
            else:
                # 已归档的旧待核查不再自动补证，也不改写历史结论。
                continue
        except (KeyError, TypeError, ValueError):
            continue
        yield Ticket(row, resume)
        count += 1
        if count >= limit:
            break


_DETAIL_TRANSIENT = re.compile(
    r"详情(?:补抓超过时间预算|页(?:正文或地址未就绪(?:（(?:正文未加载|地址解析失败|关键字段未稳定)）)?|"
    r"网络连接失败|连接失败（ERR_[A-Z_]+）|HTTP (?:408|500|502|503|504)|"
    r"[^，]{1,10}（(?:TimeoutError|TargetClosedError|正文未就绪)）))，待重试")
_LATE_TRANSIENT = re.compile(
    r"^(?:步骤3技术问题，本轮跳过|查重本轮未完成)[:：].*"
    r"(?:超时|网络连接失败|连接(?:关闭|中断|重置)|timeout|ERR_CONNECTION_|TargetClosedError)", re.I)
_HOLD = re.compile(
    r"限流|受限|封禁|验证码|限速|冷却|配额|额度|余额|鉴权|登录|发送状态|送达不明|请求状态不明|"
    r"未配置|未授权|验证挑战|人机验证|拒绝访问|未确定是否|地址冲突|地址不符|captcha|forbidden|access denied|"
    r"rate.limit|uncertain.delivery|(?:HTTP\s*|状态码[：: ]*)(?:401|402|403|429)(?!\d)", re.I)


def _held(row):
    return (re.search(r"(?<!\d)(?:401|402|403|429)(?!\d)", row.get("notes") or "")
            or _HOLD.search(" ".join(str(row.get(k) or "") for k in
                                     ("notes", "step1", "step2", "step3", "step4"))))


def technical_managed(row):
    """自动列表不能从头重开技术断点或绕过冷却、送达不确定及人工验证限制。"""
    if row.get("conclusion") != "待重试":
        return False
    try:
        note = row.get("notes") or ""
        context = row["quality"].get("retry_context") or {}
        return bool(_held(row) or _DETAIL_TRANSIENT.fullmatch(note) or _LATE_TRANSIENT.search(note)
                    or context.get("smarty_delivery_uncertain") or context.get("technical_retry_at")
                    or record_retry.saved_rejection(row))
    except (KeyError, TypeError, ValueError, AttributeError):
        return True


def technical_eligible(row, budget):
    """只在原预算下重试明确的临时故障。自动领取事务内再次检查同一条件。"""
    from .card_rescue import identity
    try:
        now = time.time()
        age = now - datetime.fromisoformat(row["created_at"]).timestamp()
        if not 1800 <= age <= 7 * 86400 or not record_retry.valid_budget(budget):
            return False
        q = row["quality"]
        context = q.get("retry_context") or {}
        attempted = context.get("technical_retry_at", 0)
        check = json.loads(row["price_check"] or "{}")
        if (not isinstance(check, dict) or check.get("manual") or check.get("smarty_hold")
                or "smarty_resume" in check or context.get("smarty_delivery_uncertain")
                or any(saved is not None and saved != list(budget)
                       for saved in (context.get("budget"), check.get("budget")))
                or context.get("review_mode") or q.get("known_archive")
                or type(attempted) not in (float, int) or not math.isfinite(attempted)
                or attempted and now - attempted < 86400):
            return False
        # 每次领取都会刷新 created_at。沿重试链回到首次故障，不能每日自动续期。
        if attempted:
            for snapshot in reversed(row["price_history"]):
                origin = datetime.fromisoformat(snapshot["created_at"]).timestamp()
                if not 0 <= now - origin <= 7 * 86400:
                    return False
                if not (snapshot["quality"].get("retry_context") or {}).get("technical_retry_at"):
                    break
            else:
                return False
        link, source, address = row["listing_url"], row["source"], row["address"]
        if not listing_parts(address) or not identity(source, link):
            return False
        listing = q.get("listing") or {}
        scope = context.get("search_scope") or {}
        if (not (listing or scope)
                or listing and (listing.get("url") != link or listing.get("source") != source)
                or scope and (scope.get("listing_url") != link or scope.get("source") != source
                              or not same_building(scope.get("address"), address)
                              or not scope.get("city") or not scope.get("state")
                              or not matches_location(address, scope["city"], scope["state"]))):
            return False
        note = row.get("notes") or ""
        if _held(row):
            return False
        decision = record_retry.plan(row)
        if not decision["eligible"] or decision["budget"] != list(budget):
            return False
        if _DETAIL_TRANSIENT.fullmatch(note):
            return decision["phase"] == "listing" and not any(row.get(k) for k in ("step2", "step3", "step4"))
        # 已通过 Smarty 的技术故障只走断点，不重复验证地址或重读原挂牌。
        return decision["phase"] == "verify34" and bool(_LATE_TRANSIENT.search(note))
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError):
        return False


def technical_due(city, state, budget, sources, *, limit=5):
    """不依赖列表页重新出现，且不使用人工重试的授权或合并行为。"""
    if limit <= 0 or not sources or not city or not state:
        return
    now = time.time()
    since, until = (datetime.fromtimestamp(now - delay).isoformat(timespec="seconds")
                    for delay in (7 * 86400, 1800))
    for row in store.technical_rows(city, sources, since, until):
        if (row.get("source") not in sources or not matches_location(row["address"], city, state)
                or not technical_eligible(row, budget)):
            continue
        try:
            address = store.retry_address(row)
            if (store.is_known_address(address) or store.is_failed_address(address)[0]
                    or store.retry_skip_reason(row)):
                continue
            resume = record_retry.prepare(row, budget)["ticket"].resume
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError):
            continue
        yield Ticket(row, resume, mode="technical")
        limit -= 1
        if limit <= 0:
            return


def restore(row):
    """重建步骤一核价证据，只恢复已归档的挂牌原图，绝不把街景回填为挂牌照片。"""
    q = row["quality"]
    card = {k: row[k] for k in ("address", "source", "listing_url", "price", "area", "agent", "phone", "email")}
    for key in ("spaces_total", "spaces_incomplete", "building_source", "building_sf"):
        card[key] = q.get(key)
    card.update(suite_no=q.get("unit", ""), shared_gallery=bool(q.get("shared_gallery") or q.get("building_source")))
    evidence = Evidence(card)
    for key in ("terms", "unit", "spaces", "broker_context", "detail_price",
                "attempts", "smarty_checks", "supplements", "business", "quote_warnings", "contact_warnings", "conflicts"):
        if key in q:
            setattr(evidence, key, q[key])
    evidence.origins = q.get("contacts", {})
    evidence.address_status = q.get("address_status", evidence.address_status)
    evidence.raw_card = q.get("card_price", "")
    photos = listing_photos(row["id"], row["screenshots"], q.get("archived_shots") or ())
    return card, evidence, photos
