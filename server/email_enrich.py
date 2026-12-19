"""先核对公开具名名片，再按需调用已配置的付费接口。只处理缺失的个人工作邮箱。"""
import hashlib
import json
import re
import threading
import time
from pathlib import Path

import httpx

from . import config, proxy_runtime
from .addrutil import CITY_STATE_ZIP
from .steps import broker_directory as directory
from .steps import serper_enrich, sior_directory
from .steps.contact_quality import (_email_ok, _phone_key, _site, has_direct_contact, identity,
                                    personal_name, same_agent, is_missing_contact)


def is_missing(email):
    return is_missing_contact(email)


def _request(method, url, **kwargs):
    def send():
        with httpx.Client(timeout=httpx.Timeout(15, connect=5), proxy=proxy_runtime.url() or None,
                          trust_env=False, follow_redirects=False) as client:
            return client.request(method, url, **kwargs)
    try:
        # 付费旁路只发一次。网络异常不让整个采集任务进入等待恢复状态。
        return send() if proxy_runtime.wait_ready() else None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError):
        return None


def _http_get(url, params, *, headers=None):
    return _request("GET", url, params=params, headers=headers or {})


def _http_post(url, json_body, headers):
    return _request("POST", url, json=json_body, headers=headers)


def parse_agent(agent):
    name = directory._name(agent)
    if not personal_name(name) or len(name) > 100 or "," in name or "，" in name:
        return None
    parts = name.split()
    if len(parts) < 2 or any(len(x.strip(".")) < 2 for x in (parts[0], parts[-1])):
        return None
    m = re.fullmatch(r"[^（(]+[（(](.+)[）)]", str(agent or "").strip())
    return dict(first=parts[0], last=parts[-1], name=name, company=m[1].strip() if m else "")


def _company_key(value, city="", state=""):
    branch_state = directory.company_branch_state(value)
    if state and branch_state and state.upper() != branch_state:
        return ""
    firm = directory._company(value, city, state)
    if firm:
        return firm
    if not value or len(value) > 140 or re.search(r"[\r\n<>@/\\;]|://", value):
        return ""
    value = re.sub(r"(?i),?\s+(inc\.?|llc|ltd\.?|corporation)$", "", value).strip()
    if identity(value)[0] in {"the charles hawkins co", "charles hawkins co", "charles hawkins company"}:
        return "Charles Hawkins Co."
    if any(c in value for c in "（()）|,") or value.casefold() in ("unknown", "none", "private", "n/a"):
        return ""
    return value if re.search(r"[a-z]{2}", value, re.I) else ""


def _license_key(value):
    return re.sub(r"^(?:CA )?(?:DRE )?", "", str(value or "").strip().upper())


def _context(row, extra=None):
    agent = row.get("agent") or ""
    who = parse_agent(agent)
    if not who:
        return None
    q = dict(row)
    address = CITY_STATE_ZIP.search(q.get("address") or "")
    city = (address[1] if address else q.get("city") or "").strip()
    state = (address[2] if address else q.get("state") or "").strip().upper()
    context_companies = []
    for source in ((row.get("quality") or {}).get("broker_context") or {}, extra or {}):
        if source and directory._key(agent) == directory._key(source.get("agent")):
            if source.get("identity_conflict"):
                return None
            source_person = parse_agent(source.get("agent"))
            if source_person and source_person.get("company"):
                context_companies.append(source_person["company"])
            for field in ("brokerage", "company", "broker_url", "profile_url", "broker_license"):
                if source.get(field):
                    if q.get(field) and q[field] != source[field]:
                        matches = (directory.same_company(q[field], source[field], city, state)
                                   if field in ("brokerage", "company") else
                                   _license_key(q[field]) == _license_key(source[field])
                                   if field == "broker_license" else False)
                        if not matches:
                            return None
                    q[field] = source[field]
    if (address and ((q.get("city") and identity(q["city"])[0] != identity(city)[0])
                    or (q.get("state") and q["state"].strip().upper() != state))):
        return None
    companies = [x for x in (who["company"], q.get("company"), q.get("brokerage"), *context_companies) if x]
    official, _ = directory._official_url(q.get("broker_url") or q.get("profile_url"))
    if q.get("broker_url") and not official:
        return None
    if q.get("source") == "cbre" and _site(q.get("listing_url") or "") == "cbre":
        companies.append("CBRE")
    keys = [_company_key(x, city, state) for x in companies]
    if official:
        keys.append(official)
    if not keys or not all(keys) or len({s.casefold() for s in keys}) != 1:
        return None
    firm = keys[0]
    domain = directory._SITES.get(firm, ("", ""))[0]
    who.update(company=firm, domain=domain, city=city, state=state,
               phone=_phone_key(str(row.get("phone") or "")))
    q["email"] = ""
    return who, q


def _matches(email, who):
    # 姓名与公司域名只用于验证已公开或服务已验证的地址，不发送探测邮件。
    return bool(isinstance(email, str) and _email_ok(email)
                and has_direct_contact(who["name"], "", email)
                and (not who["domain"] or email.lower().endswith("@" + who["domain"]))
                and directory._email_matches_person(email, who["name"]))


def _known_contact(row, who, query=None):
    """免费按姓名、公司域名生成常见组合，只能用同电话的既有公开名片确认。"""
    if not row.get("id") or not who["phone"]:
        return {}
    from . import store
    first, last = [re.sub("[^a-z]", "", who[k].lower()) for k in ("first", "last")]
    if not first or not last:
        return {}
    locals_ = {a + sep + b for a, b in ((first, last), (first[0], last), (first, last[0]), (last, first))
               for sep in ("", ".", "_", "-")}
    matches = {}
    current_license = _license_key((query or {}).get("broker_license"))
    for peer in store.recent_broker_contacts(row["agent"]):
        context = _context(peer)
        if (not context or context[0]["company"].casefold() != who["company"].casefold()
                or identity(context[0]["name"])[0] != identity(who["name"])[0]
                or context[0]["state"] != who["state"]):
            continue
        if context[0]["phone"] != who["phone"]:
            continue
        other_license = _license_key(context[1].get("broker_license"))
        if current_license and other_license and current_license != other_license:
            return {"status": "conflict"}
        proof = (peer["quality"].get("contacts") or {}).get("email") or {}
        if proof.get("kind") not in ("挂牌", "挂牌详情", "经纪公司官网", "SIOR 会员名录", "CCIM 会员名录"):
            continue
        if identity(context[0]["city"])[0] != identity(who["city"])[0]:
            # 历史名片中的公用号码不能充当跨城市的个人身份锚点。
            if who["state"] not in _REGIONS.values() or store.shared_broker_phone(row["agent"], who["phone"]):
                return {"status": "conflict"}
        address = peer["email"].strip().lower()
        if _matches(address, who) and address.split("@")[0] in locals_:
            matches[address] = proof
    if len(matches) > 1:
        return {"status": "conflict"}
    if matches:
        address, proof = matches.popitem()
        return dict(status="hit", email=address, score=100, kind="同名同公司同电话公开名片",
                    source=proof.get("source", ""), url=proof.get("url", ""))
    return {}


def _paid_response(provider, who):
    params = {"first_name": who["first"], "last_name": who["last"]}
    if provider == "Apollo":
        params["organization_name"] = who["company"]
        if who["domain"]:
            params["domain"] = who["domain"]
        response = _http_post("https://api.apollo.io/v1/people/match", params,
                              {"X-Api-Key": config.APOLLO_API_KEY, "Content-Type": "application/json"})
    else:
        if who["domain"]:
            params["domain"] = who["domain"]
        else:
            params["company"] = who["company"]
        params["verification_status"] = "valid"
        response = _http_get("https://api.hunter.io/v2/email-finder", params,
                             headers={"X-API-KEY": config.HUNTER_API_KEY})
    if response is None or response.status_code != 200:
        return {"status": "api_error", "code": getattr(response, "status_code", None)}
    try:
        data = response.json()
    except ValueError:
        return {"status": "api_error"}
    field = "person" if provider == "Apollo" else "data"
    if not isinstance(data, dict) or field not in data or data.get("error") or data.get("errors"):
        return {"status": "api_error"}
    item = data[field]
    if item is None:
        return {"status": "miss"}
    if not isinstance(item, dict) or "email" not in item:
        return {"status": "api_error"}
    if not item["email"]:
        return {"status": "miss"}
    # 只缓存重新核对归属所需的最少字段，不存接口原文、令牌或整份人员资料。
    org = item.get("organization") or {}
    company = org.get("name") if provider == "Apollo" and isinstance(org, dict) else item.get("company")
    verification = item.get("verification")
    verified = (item.get("email_status") == "verified" if provider == "Apollo" else
                isinstance(verification, dict) and verification.get("status") == "valid"
                and item.get("accept_all") is not True)
    if not verified:
        return {"status": "unverified"}
    if not isinstance(item["email"], str):
        return {"status": "api_error"}
    candidate = {k: item[k] for k in ("first_name", "last_name", "name", "full_name", "middle_name",
                 "email", "city", "state", "phone_number", "state_code") if isinstance(item.get(k), str)}
    candidate["company"] = company if isinstance(company, str) else ""
    candidate["score"] = 90 if provider == "Apollo" else item.get("score")
    return {"status": "candidate", "item": candidate}


_REGIONS = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
    "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO",
    "montana": "MT", "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ",
    "new mexico": "NM", "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH",
    "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
    "district of columbia": "DC",
}


def _member_match(who, row, provider, response):
    """名录搜索会命中公司名、邻市和同姓人员。只认同一张完整且唯一的实名卡。"""
    status = response.get("status")
    if status == "ambiguous":
        return {"status": "conflict"}
    if status != "ok":
        return {"status": status}
    cards = [c for c in response.get("cards", [])
             if identity(directory._name(c.get("name")))[0] == identity(who["name"])[0]]
    if not cards:
        return {"status": "miss"}
    if len(cards) != 1:
        return {"status": "conflict"}
    c = cards[0]
    region = c.get("state", "").strip().casefold()
    company = _company_key(c.get("company"), who["city"], who["state"])
    if (c.get("ambiguous") or not company or company.casefold() != who["company"].casefold()
            or _REGIONS.get(region, region.upper()) != who["state"]):
        return {"status": "conflict"}
    numbers = {_phone_key(n) for n in [*(c.get("phones") or []), c.get("phone") or ""]} - {""}
    phone = c.get("phone") or ""
    email = (c.get("email") or "").lower()
    current = "" if is_missing(row.get("email")) else row["email"].strip().lower()
    if (who["phone"] and who["phone"] not in numbers or current and current != email
            or row.get("phone") and not who["phone"]):
        return {"status": "conflict"}
    if identity(c.get("city"))[0] != identity(who["city"])[0]:
        if (not who["phone"] or who["phone"] != _phone_key(phone)
                or provider == "CCIM" and not c.get("personal_phone")
                or any(identity(directory._name(other.get("name")))[0] != identity(who["name"])[0]
                       and who["phone"] in {_phone_key(n) for n in [
                           *(other.get("phones") or []), other.get("phone") or ""]}
                       for other in response.get("cards", []))):
            return {"status": "conflict"}
    if email and not _matches(email, who):
        return {"status": "conflict"}
    # 未知机构只采用同一张名片上的个人工作邮箱。公共邮箱域名不足以证明任职关系。
    if email and not who["domain"] and not who["phone"]:
        domain = email.split("@")[1].split(".")[0]
        if len(domain) < 4 or domain != identity(company)[0].replace(" ", ""):
            return {"status": "unverified"}
    if not _phone_key(phone):
        phone = ""
    if not phone and not email:
        return {"status": "miss"}
    return dict(status="hit", email=email, phone=phone, agent=row["agent"], source=provider,
                listing_url=c["url"], url=c["url"], kind=provider + " 会员名录", score=100)


def association_contact(row, cache, stopped, *, context=None):
    from .steps import ccim_chapters
    context = context or _context(row)
    if not context or not config.EMAIL_ENRICH_ENABLED:
        return {"status": "no_identity"}
    who, _ = context
    if not who["city"] or who["state"] not in _REGIONS.values():
        return {"status": "no_identity"}
    cache = cache or directory.BrokerCache()
    unavailable = False
    partial = None
    for provider, key, read in (
        ("SIOR", ("SIOR", who["last"].casefold(), who["state"]),
         lambda: sior_directory.lookup(who["last"], who["state"], stopped)),
        ("CCIM", ("CCIM", who["name"].casefold(), who["city"].casefold(), who["state"]),
         lambda: ccim_chapters.lookup(who["name"], who["city"], who["state"])),
    ):
        if stopped():
            return {"status": "stopped"}
        result = _member_match(who, row, provider, cache.members(key, read))
        if result["status"] in ("conflict", "stopped"):
            return result
        if result["status"] == "hit":
            if partial and directory.phone_conflict(partial, result):
                return {"status": "conflict"}
            if result.get("email") or not is_missing(row.get("email")):
                return result
            partial = result
        elif result["status"] in ("unavailable", "blocked"):
            unavailable = True
    if partial:
        return {**partial, "directory_unavailable": unavailable}
    return {"status": "unavailable" if unavailable else "miss"}


def _validate(provider, who, result):
    if result["status"] != "candidate":
        return result
    item = result["item"]
    company, score = item["company"], item["score"]
    email = str(item["email"]).strip().lower()
    name_ok = all(identity(item.get(k + "_name"))[0] == identity(who[k])[0] for k in ("first", "last"))
    company_ok = (isinstance(company, str) and _company_key(company, who["city"], who["state"]).casefold()
                  == who["company"].casefold()) if company else bool(who["domain"])
    names = [item[k] for k in ("name", "full_name") if item.get(k)]
    if item.get("middle_name") or not names:
        names.append(" ".join(item.get(k, "") for k in ("first_name", "middle_name", "last_name")))
    name_ok = name_ok and all(identity(s)[0] == identity(who["name"])[0] for s in names)
    phone = _phone_key(item.get("phone_number", ""))
    regions = [item[k].strip().lower() for k in ("state", "state_code") if item.get(k)]
    if (who["phone"] and phone and who["phone"] != phone
            or who["city"] and item.get("city") and who["city"].casefold() != item["city"].strip().casefold()
            or who["state"] and any(_REGIONS.get(s, s.upper()) != who["state"] for s in regions)):
        return {"status": "conflict"}
    corroborated = bool((who["phone"] and phone == who["phone"]) or
                        (who["city"] and who["state"] and item.get("city") and regions))
    if (not name_ok or not company_ok or not corroborated or not _matches(email, who)
            or type(score) not in (float, int) or not 0 <= score <= 100):
        return {"status": "unverified"}
    return dict(status="hit", email=email, score=score, source=provider, kind="服务验证", url="")


# 同一进程内，同名同公司只允许一个在途付费请求。错码及网络异常不写成查无结果。
_LOCKS = [threading.Lock() for _ in range(32)]
_FILE_LOCK = threading.Lock()
_COOLDOWN = {}


def _cache_path(key):
    return Path(config.DATA_DIR) / "email_verified" / (key + ".json")


def _paid(provider, who, stopped):
    token = config.APOLLO_API_KEY if provider == "Apollo" else config.HUNTER_API_KEY
    label = ["v2", provider, who["first"].casefold(), who["last"].casefold(),
             who["company"].casefold(), who["domain"]]
    key = hashlib.sha256(json.dumps(label).encode()).hexdigest()
    path = _cache_path(key)
    with _LOCKS[int(key[:6], 16) % len(_LOCKS)]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            age = time.time() - data["ts"]
            if data["status"] in ("miss", "unverified") and 0 <= age < 86400:
                return {"status": data["status"], "cached": True}
            if data["status"] == "candidate" and 0 <= age < 7 * 86400:
                return {**_validate(provider, who, data), "cached": True}
        except (ValueError, TypeError, OSError, KeyError):
            pass
        if stopped():
            return {"status": "stopped"}
        scope = provider, hashlib.sha256(token.encode()).digest()
        with _FILE_LOCK:
            if _COOLDOWN.get(scope, 0) > time.monotonic():
                return {"status": "cooldown"}
        result = _paid_response(provider, who)
        if result.get("code") in (401, 402, 403, 429):
            with _FILE_LOCK:
                _COOLDOWN[scope] = time.monotonic() + 300
        if result["status"] in ("candidate", "unverified", "miss"):
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                temp = path.with_suffix(".tmp")
                temp.write_text(json.dumps(dict(result, ts=time.time())), encoding="utf8")
                temp.replace(path)
            except OSError:
                pass
        return _validate(provider, who, result)


def resolve(row, *, extra=None, cache=None, min_conf=None, allow_paid=True, allow_paid_fallback=False, stopped=lambda: False):
    if not config.EMAIL_ENRICH_ENABLED or not is_missing(row.get("email")):
        return {"status": "skip"}
    context = _context(row, extra)
    if not context:
        return {"status": "no_identity"}
    who, query = context
    if stopped():
        return {"status": "stopped"}
    known = _known_contact(row, who, query)
    if known:
        return known
    member = association_contact(row, cache, stopped, context=context)
    if stopped() or member["status"] == "stopped":
        return {"status": "stopped"}
    if member["status"] == "conflict" or member.get("email"):
        return member
    if member.get("phone") and not who["phone"]:
        query["phone"] = member["phone"]
        who["phone"] = _phone_key(member["phone"])
    if who["domain"]:
        found = directory.lookup_broker(query, cache=cache)
        if directory.phone_conflict(query, found):
            return {"status": "conflict"}
        if found and same_agent(row["agent"], found.get("agent")) and _matches(found.get("email"), who):
            return dict(status="hit", email=found["email"], source=found["source"],
                        url=found["listing_url"], score=100, kind="经纪公司官网")
    if member["status"] == "unavailable" or member.get("directory_unavailable"):
        return {"status": "directory_unavailable"}
    if not who["phone"] and not (who["city"] and who["state"] in _REGIONS.values()):
        return {"status": "no_identity"}
    if not allow_paid:
        return {"status": "free_miss"}
    result = {"status": "no_key"}
    threshold = config.EMAIL_ENRICH_MIN_CONF if min_conf is None else min_conf
    phone_hit = None
    if config.SERPER_API_KEY and config.SERPER_API_KEY != "test-api-key":
        result = serper_enrich.lookup(who, stopped=stopped)
        if result["status"] not in ("hit", "phone_only", "miss"):
            return result
        if result["status"] == "hit":
            if result.get("score", 0) < threshold:
                return {"status": "low_score"}
            return result
        if result["status"] == "phone_only":
            if result.get("score", 0) < threshold:
                return {"status": "low_score"}
            phone_hit = result
        if not allow_paid_fallback:
            return result
        if phone_hit:
            # 先把已经验证的电话交给下一家做身份校验，再合并字段。
            who = dict(who, phone=_phone_key(phone_hit["phone"]))
    for provider, key in (("Apollo", config.APOLLO_API_KEY), ("Hunter", config.HUNTER_API_KEY)):
        if not key or key == "test-api-key":
            continue
        paid_res = _paid(provider, who, stopped)
        if paid_res["status"] == "hit" and paid_res["score"] < threshold:
            return {"status": "low_score"}
        if paid_res["status"] == "hit":
            if phone_hit:
                if paid_res.get("phone") and _phone_key(paid_res["phone"]) != who["phone"]:
                    return {"status": "conflict"}
                fields = {"email": {k: paid_res.get(k, "") for k in ("source", "url", "kind", "score")},
                          "phone": {k: phone_hit.get(k, "") for k in ("source", "url", "kind", "score")}}
                paid_res = {**paid_res, "phone": phone_hit["phone"], "field_sources": fields}
            return paid_res
        if paid_res["status"] != "miss":
            return paid_res
        result = paid_res
    return phone_hit or result


def enrich_record(row, *, dry_run=False, **kwargs):
    """核查通过后执行。反查失败不影响房源结论。"""
    if not row or row.get("conclusion") != "通过":
        return {"status": "skip"}
    try:
        if dry_run:
            kwargs["allow_paid"] = False
        result = resolve(row, **kwargs)
        if result["status"] in ("hit", "phone_only") and not dry_run:
            from . import store
            result = dict(result)
            # 只报告 CAS 事务实际允许写入的字段，不能把候选电话当作已补齐。
            for field in ("email", "phone"):
                if not is_missing_contact(row.get(field)):
                    result.pop(field, None)
            if result.get("phone") and not _phone_key(str(result["phone"])):
                result.pop("phone", None)
            fields = [key for key in ("email", "phone") if result.get(key)]
            if not fields:
                return {"status": "skip", "saved_fields": []}
            if kwargs.get("stopped", lambda: False)() or not store.save_verified_email(row, result):
                return {"status": "changed"}
            result.update(status="hit" if "email" in fields else "phone_only", saved_fields=fields)
        return result
    except Exception:
        return {"status": "api_error"}


def after_pass(record_id, cache=None, emit=None, stopped=lambda: False):
    """流水线及补充核查共用。已通过的房源不能因附加查询失败而回退。"""
    try:
        from . import store
        row = store.get_record(record_id)
        if not row or not row.get("agent") or not is_missing(row.get("email")):
            return
        had_phone = bool(_phone_key(str(row.get("phone") or "")))
        result = enrich_record(row, cache=cache, stopped=stopped)
        status = result["status"]
        if emit and status == "hit":
            if not had_phone and result.get("phone"):
                emit(f"邮箱和电话已补全（{result['source']}）", "pass")
            else:
                emit(f"邮箱已补全（{result['source']}）", "pass")
        elif emit and status == "phone_only":
            emit(f"未补到邮箱，已补全电话（{result['source']}）", "pass")
        elif emit and status in ("no_key", "unverified", "low_score", "api_error", "cooldown", "conflict", "directory_unavailable", "page_unavailable"):
            reason = {"no_key": "未配置付费接口", "unverified": "未核实归属或有效性",
                      "low_score": "低于置信度要求", "api_error": "接口暂不可用",
                      "cooldown": "接口冷却中", "conflict": "联系人资料冲突",
                      "directory_unavailable": "免费名录暂不可用，未调用付费接口",
                      "page_unavailable": "官网暂不可读，未调用其他付费接口"}[status]
            emit(f"未补到邮箱（{reason}），保留通过结论", "warn")
    except Exception:
        return


def find_email(agent):
    """兼容旧版脚本的返回格式。"""
    result = resolve({"agent": agent})
    return result.get("email"), result.get("score", 0), result["status"]
