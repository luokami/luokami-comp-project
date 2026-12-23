"""单记录重试计划。只读取保存的证据，不发请求或改变记录。"""
import json
import math
import time
import hashlib
import re
from urllib.parse import urlsplit

from . import addrutil
from .feed_sites import DOMAINS


MISSING_IDENTITY = "缺少可核对的原挂牌链接或城市州，不能自动重试"
LEGACY_FULL_REVIEW = "legacy_full_review"
_STATE_CODES = frozenset(("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT "
                          "NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC").split())


def _object(value):
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def location_context(row):
    """优先使用挂牌地址。仅重读原挂牌时可使用与短地址绑定的搜索范围。"""
    address = row.get("address")
    if not isinstance(address, str) or not address.strip():
        return None
    location = addrutil.CITY_STATE_ZIP.search(address)
    if location:
        return location[1], location[2].upper()
    context = _object(_object(row.get("quality")).get("retry_context"))
    scope = _object(context.get("search_scope"))
    if any(not row.get(k) or scope.get(k) != row[k] for k in ("source", "listing_url", "address")):
        return None
    city, state = scope.get("city"), scope.get("state")
    if not isinstance(city, str) or not isinstance(state, str):
        return None
    city, state = city.strip(), state.strip().upper()
    if state not in _STATE_CODES or not re.fullmatch(r"[A-Za-z][A-Za-z .’'-]{0,99}", city):
        return None
    return city, state


def valid_budget(value):
    return (isinstance(value, (list, tuple)) and len(value) == 2
            and all(_finite(n) for n in value)
            and 0 <= value[0] < value[1])


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _passed(value):
    return str(value or "").startswith(("pass：", "pass:"))


def _positive(value):
    return _finite(value) and value > 0


def company_count(text):
    match = re.search(r"\bFound\s+([\d,]+)\s+compan|找到\s*([\d,]+)\s*家", str(text or ""), re.I)
    try:
        return int((match[1] or match[2]).replace(",", "")) if match else None
    except ValueError:
        return None


def revision(row):
    """页面打开后记录发生任何业务变化，就不能沿用旧的重试确认。"""
    fields = {k: row.get(k) for k in ("id", "created_at", "address", "source", "listing_url", "conclusion",
              "notes", "price", "area", "agent", "phone", "email", "reviewed", "step1", "step2", "step3", "step4",
              "price_check", "quality", "screenshots", "price_history")}
    return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _smarty_hold_reason(row, *, respect_completed=True):
    """发送状态和冷却期优先于缺资料归档，不能通过编辑绕过。"""
    if respect_completed and _passed(row.get("step2")):
        return ""
    quality = _object(row.get("quality"))
    checks = quality.get("smarty_checks") or []
    last = checks[-1] if isinstance(checks, list) and checks and isinstance(checks[-1], dict) else {}
    context = _object(quality.get("retry_context"))
    if last.get("kind") == "uncertain_delivery" or context.get("smarty_delivery_uncertain"):
        return "Smarty请求发送状态不明，不能自动重复计费"
    retry_at = _object(_object(row.get("price_check")).get("smarty_resume")).get("after")
    stored_wait = context.get("smarty_retry_after")
    retry_at = max(v for v in (retry_at, stored_wait, 0) if _finite(v))
    if _positive(retry_at) and retry_at > time.time():
        return "Smarty仍在规定冷却期内，请到期后重试"
    return ""


def saved_rejection(row):
    """只返回已保存证据的否决原因，不把旧报价或联系人用于修改后的挂牌。"""
    quality = _object(row.get("quality"))
    for key in ("terms", "listing", "business"):
        if quality.get(key) is not None and not isinstance(quality[key], dict):
            return "保存的核查证据结构无效，请重新核对记录"
    terms = quality.get("terms") or {}
    business = quality.get("business") or {}
    if terms.get("office_status") not in (None, "office", "review", "unknown", "exclude"):
        return "保存的办公用途状态无效，不复用该核查证据"
    unit = str(quality.get("unit") or "").strip().casefold()
    address_unit = addrutil.unit_key(row.get("address") or "").casefold()
    if unit and address_unit and unit != address_unit:
        return "保存的挂牌套间与记录地址存在明确冲突"
    count = company_count(row.get("step4"))
    if business.get("status") == "fail" or (count is not None and count > 5):
        return "已保存的经营核查失败或同址公司数超过5家，不重试放行"
    if quality.get("conflicts") or any(str(row.get(k) or "").startswith(("fail：", "fail:"))
                                       for k in ("step3", "step4")):
        return "记录包含明确冲突或核查失败，不自动重试"
    if (terms.get("conflicts") or terms.get("term_conflicts")
            or terms.get("availability") == "unavailable" or terms.get("office_status") == "exclude"):
        return "保存的挂牌报价、可租状态或用途存在明确问题，不能续查放行"
    return ""


def plan(row, budget=None):
    out = dict(ok=True, eligible=False, requires_budget=False, budget=None,
               phase="listing", label="重新读取原挂牌", reason="")
    if not row or row.get("conclusion") != "待重试":
        return dict(out, reason="仅重试状态的记录可以重试")
    if row.get("reviewed"):
        return dict(out, reason="保留历史人工决定，该记录不能自动重试")
    hold = _smarty_hold_reason(row)
    if hold:
        return dict(out, reason=hold)
    source = row.get("source")
    domain = DOMAINS.get(source)
    try:
        link = urlsplit(row.get("listing_url") or "")
        valid_link = (link.scheme == "https" and domain
                      and link.hostname in (domain, "www." + domain)
                      and link.username is None and link.password is None
                      and link.port in (None, 443))
    except (ValueError, TypeError):
        valid_link = False
    if not valid_link or not location_context(row):
        return dict(out, reason=MISSING_IDENTITY)
    rejection = saved_rejection(row)
    if rejection:
        return dict(out, reason=rejection)
    quality = _object(row.get("quality"))
    terms = quality.get("terms") or {}
    unit = str(quality.get("unit") or "").strip().casefold()
    price_check = _object(row.get("price_check"))
    saved = _object(quality.get("retry_context")).get("budget")
    if not valid_budget(saved):
        saved = price_check.get("budget")
    if not valid_budget(saved):
        saved = _object(price_check.get("smarty_resume")).get("budget")
    selected = budget if budget is not None else saved
    if selected is not None and not valid_budget(selected):
        return dict(out, reason="预算必须是有限数字，且0≤最低月租<最高月租")
    out.update(eligible=True, requires_budget=selected is None,
               budget=list(selected) if selected is not None else None)
    # 搜索范围不证明挂牌所在地，短地址必须重新读详情，不能从报价或 Smarty 断点放行。
    if selected is None or not addrutil.CITY_STATE_ZIP.search(row["address"]):
        return out
    listing = _object(quality.get("listing"))
    base, area = terms.get("base_monthly"), terms.get("area_sf")
    totals = [v for v in (base, terms.get("known_monthly"), terms.get("quoted_total_monthly")) if _positive(v)]
    proven_terms = (listing.get("source") == source and listing.get("url") == row.get("listing_url")
                    and _positive(base) and _positive(area) and totals
                    and selected[0] <= max(totals) <= selected[1]
                    and not terms.get("conflicts") and not terms.get("term_conflicts") and not terms.get("price_uncertain")
                    and not quality.get("evidence_address"))
    if proven_terms:
        verified = (quality.get("address_status") in ("套间已核验", "楼栋已核验")
                    and _passed(row.get("step2"))
                    and str(quality.get("unit") or "").casefold() == addrutil.unit_key(row["address"]).casefold())
        out.update(phase="verify34" if verified else "smarty",
                   label="补跑未完成的街景或查重" if verified else "续查Smarty及后续步骤")
    return out


def _saved_result(text):
    if not _passed(text):
        return None
    return {"status": "pass", "message": str(text)[5:].strip(), "screenshot": ""}


def prepare(row, budget=None):
    from . import recovery
    decision = plan(row, budget)
    if not decision["eligible"] or decision["requires_budget"]:
        raise ValueError(decision["reason"] or "历史记录缺少原预算，请明确填写后再重试")
    quality = _object(row.get("quality"))
    resume = None
    if decision["phase"] != "listing":
        saved_resume = _object(_object(row.get("price_check")).get("smarty_resume"))
        resume = dict(suite=saved_resume.get("suite") is True,
                      photo_listing=saved_resume.get("photo_listing") is not False,
                      skip_smarty=decision["phase"] == "verify34")
        if resume["skip_smarty"]:
            resume.update(reuse_r3=_saved_result(row.get("step3")), reuse_r4=_saved_result(row.get("step4")))
            if company_count(row.get("step4")) is None:
                resume["reuse_r4"] = None  # 不能仅凭旧pass推断公司数满足当前≤5规则。
            verification = _object(quality.get("verification"))
            saved_street = verification.get("street")
            same_evidence = (verification.get("address") == row.get("address")
                             and verification.get("listing_url") == row.get("listing_url"))
            verified_street = (same_evidence and isinstance(saved_street, dict)
                    and saved_street.get("status") == "pass"
                    and row.get("step3") == f"{saved_street['status']}：{saved_street.get('message', '')}")
            if verified_street:
                resume["reuse_r3"] = dict(saved_street)
            elif same_evidence:
                from .street_retry import for_record
                retry_views = for_record(row, verification)
                if retry_views:
                    resume["retry_views"] = retry_views
            if quality.get("photo_incomplete"):
                resume["refresh_photos"] = True
            if "verification" in quality or quality.get("photo_incomplete"):
                # 有结构化证据时只复用同地址、同链接且与当前步骤一致的结果。
                if not verified_street:
                    resume["reuse_r3"] = None
                duplicates = _object(verification.get("duplicates"))
                count = company_count(row.get("step4"))
                if (not same_evidence or duplicates.get("status") != "pass"
                        or row.get("step4") != f"pass：{duplicates.get('message', '')}"
                        or count is None or count > 5):
                    resume["reuse_r4"] = None
                else:
                    resume["reuse_r4"] = dict(duplicates)
            if resume["reuse_r3"]:
                resume["reuse_r3"].setdefault("business", quality.get("business"))
                # 这里只恢复实际保存的用途证据，不猜测AI未保存的判断。
                terms = _object(quality.get("terms"))
                resume["reuse_r3"].setdefault("detail", {
                    "listing_use": "office" if (terms.get("office_visual_verified")
                                                  or terms.get("office_status") == "office") else "unknown"})
    city, state = location_context(row)
    params = dict(city=city, state=state, source=row["source"],
                  price_min=decision["budget"][0], price_max=decision["budget"][1],
                  workers=1, target=1, scope="city", _retry_phase=decision["phase"],
                  _retry_ticket=recovery.Ticket(row, resume, explicit=True))
    return dict(ticket=params["_retry_ticket"], params=params, plan=decision)
