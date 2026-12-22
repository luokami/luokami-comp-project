"""只读补查个人电话。免费来源未命中且明确允许付费时才提交一次 Apollo 请求。"""
import re
import time

from . import config, email_enrich as mail
from .steps import broker_directory as directory, ccim_chapters, sior_directory
from .steps.contact_quality import _phone_key, identity, same_agent


def _free(row, who, query, cache, stopped):
    # 邮箱查询命中邮箱就会停止。电话查询需要继续核对下一份通讯录。
    unavailable = False
    for provider, key, read in (
        ("SIOR", ("SIOR", who["last"].casefold(), who["state"]),
         lambda: sior_directory.lookup(who["last"], who["state"], stopped)),
        ("CCIM", ("CCIM", who["name"].casefold(), who["city"].casefold(), who["state"]),
         lambda: ccim_chapters.lookup(who["name"], who["city"], who["state"])),
    ):
        if stopped():
            return {"status": "stopped"}
        match = mail._member_match(who, row, provider, cache.members(key, read))
        if match["status"] in ("conflict", "unverified", "stopped"):
            return match
        if match.get("phone"):
            return {"status": "hit", "source": provider, "phone": match["phone"],
                    "kind": match["kind"], "url": match["url"]}
        if match.get("email"):
            row["email"] = match["email"]  # 后续同名名片不得与已验证的邮箱冲突。
        if match["status"] in ("blocked", "unavailable"):
            unavailable = True
    if stopped():
        return {"status": "stopped"}
    if who["domain"]:
        found = directory.lookup_broker(query, cache=cache, require_region=True)
        if found:
            if (not same_agent(row["agent"], found.get("agent"))
                    or row["email"] and row["email"] != (found.get("email") or "").casefold()):
                return {"status": "conflict"}
            if _phone_key(found.get("phone") or ""):
                return {"status": "hit", "source": found["source"], "kind": "经纪公司官网",
                        "phone": found["phone"], "url": found["listing_url"]}
            if found.get("email"):
                row["email"] = found["email"].casefold()
    return {"status": "directory_unavailable" if unavailable else "free_miss"}


def _same_person(person, who, email):
    org = person.get("organization") or {}
    region = str(person.get("state") or "").strip().casefold()
    return (person.get("match_confidence") == "high" and isinstance(org, dict)
            and identity(person.get("name"))[0] == identity(who["name"])[0]
            and all(not person.get(k + "_name") or identity(person[k + "_name"])[0] == identity(who[k])[0]
                    for k in ("first", "last"))
            and mail._company_key(org.get("name"), who["city"], who["state"]).casefold() == who["company"].casefold()
            and (not who["domain"] or not org.get("primary_domain")
                 or str(org["primary_domain"]).casefold() == who["domain"])
            and identity(person.get("city"))[0] == identity(who["city"])[0]
            and mail._REGIONS.get(region, region.upper()) == who["state"]
            and (not email or str(person.get("email")).casefold() == email))


def _verified_number(result, request_id, person_id):
    if str(result.get("request_id")) != request_id or result.get("request_type") != "phone":
        return {"status": "conflict"}
    payload = result.get("webhook_result")
    if not isinstance(payload, dict) or payload.get("status") != "success":
        return {"status": "api_error"}
    people = payload.get("people")
    if not isinstance(people, list) or len(people) != 1 or not isinstance(people[0], dict):
        return {"status": "unverified"}
    person = people[0]
    if person.get("id") != person_id:
        return {"status": "conflict"}
    if person.get("status") != "success":
        return {"status": "miss"}
    numbers = {"work_direct": set(), "mobile": set()}
    for entry in person.get("phone_numbers") or []:
        if (not isinstance(entry, dict) or entry.get("type_cd") not in numbers
                or entry.get("confidence_cd") != "high" or entry.get("status_cd") != "valid_number"
                or entry.get("dnc_status_cd") not in (None, "not_found")):
            continue
        phone = str(entry.get("sanitized_number") or "")
        key = _phone_key(phone)
        if key and (not entry.get("raw_number") or _phone_key(str(entry["raw_number"])) == key):
            numbers[entry["type_cd"]].add(key)
    choices = numbers["work_direct"] or numbers["mobile"]
    if len(choices) > 1:
        return {"status": "conflict"}
    if not choices:
        return {"status": "miss"}
    return {"status": "hit", "source": "Apollo", "phone": "+1" + choices.pop(), "kind": "服务验证"}


def _apollo(who, email, stopped):
    # https://docs.apollo.io/reference/people-enrichment
    # 计费 POST 不重试。同步响应中 organization.phone 属于公司，不可作个人号码。
    headers = {"X-Api-Key": config.APOLLO_API_KEY}
    params = {"name": who["name"], "organization_name": who["company"],
              "reveal_phone_number": "true", "poll_only": "true"}
    if who["domain"]:
        params["domain"] = who["domain"]
    if email:
        params["email"] = email
    if stopped():
        return {"status": "stopped"}
    response = mail._request("POST", "https://api.apollo.io/api/v1/people/match",
                             params=params, headers=headers)
    if response is None or response.status_code != 200:
        return {"status": "api_error"}
    data = response.json()
    if not isinstance(data, dict) or "person" not in data or data.get("error"):
        return {"status": "api_error"}
    person = data["person"]
    if person is None:
        return {"status": "miss"}
    if not isinstance(person, dict) or not person.get("id") or not _same_person(person, who, email):
        return {"status": "conflict"}
    request_id = data.get("request_id_str")
    if (data.get("phone_enrichment") or {}).get("status") != "pending":
        return {"status": "miss"}
    if not isinstance(request_id, str) or not re.fullmatch(r"-?[0-9]{1,19}", request_id):
        return {"status": "api_error"}
    # https://docs.apollo.io/reference/poll-webhook-result
    url = "https://api.apollo.io/api/v1/webhook_result/" + request_id
    for attempt in range(4):
        if stopped():
            return {"status": "stopped"}
        response = mail._http_get(url, {}, headers=headers)
        if response is None:
            return {"status": "api_error"}
        result = response.json()
        if not isinstance(result, dict):
            return {"status": "api_error"}
        if response.status_code == 200:
            return _verified_number(result, request_id, person["id"])
        details = result.get("error_details") or {}
        if response.status_code != 404 or details.get("code") != "WEBHOOK_RESULT.NOT_FOUND.RESULT_PENDING":
            return {"status": "api_error"}
        delay = next((s["retry_after_seconds"] for s in details.get("suggestions") or []
                      if isinstance(s, dict) and "retry_after_seconds" in s), 3)
        if attempt == 3 or type(delay) not in (float, int) or not 0 <= delay <= 15:
            return {"status": "pending"}
        until = time.monotonic() + delay
        while (left := until - time.monotonic()) > 0:
            if stopped():
                return {"status": "stopped"}
            time.sleep(min(.25, left))


def lookup(record, cache, allow_paid=False, stopped=lambda: False):
    """返回只含已核验电话和来源的结果。传入同一个 BrokerCache 可复用本批查询。"""
    agent = record.get("agent") or ""
    empty = {"agent": agent, "source": "", "phone": ""}
    if stopped():
        return dict(empty, status="stopped")
    if not mail.is_missing(str(record.get("phone") or "")):
        return dict(empty, status="skip")
    email = str(record.get("email") or "").strip().casefold()
    row = dict(record, phone="", email="" if mail.is_missing(email) else email)
    context = mail._context(row)
    if not context:
        return dict(empty, status="no_identity")
    who, query = context
    if (not who["city"] or who["state"] not in mail._REGIONS.values()
            or who["company"].casefold() in ("your name", "first name", "last name", "your company")
            or row["email"] and not mail._matches(row["email"], who)):
        return dict(empty, status="no_identity")
    cache = cache or directory.BrokerCache()
    result = _free(row, who, query, cache, stopped)
    if result["status"] == "free_miss" and allow_paid is True and not stopped():
        if not config.APOLLO_API_KEY or config.APOLLO_API_KEY == "test-api-key":
            return dict(empty, status="no_key")
        key = ("Apollo-phone", who["name"].casefold(), who["company"].casefold(),
               who["city"].casefold(), who["state"], row["email"])
        result = cache.members(key, lambda: _apollo(who, row["email"], stopped), paid=True)
        if result.get("status") == "unavailable":
            return dict(empty, status="api_error")
    if stopped():
        return dict(empty, status="stopped")
    if result["status"] == "hit":
        return dict(empty, **result, company=who["company"], city=who["city"], state=who["state"])
    return {**empty, **result}
