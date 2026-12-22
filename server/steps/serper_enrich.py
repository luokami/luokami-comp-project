"""通过 Serper（Google 搜索 API）反查经纪人公开邮箱与电话。

策略：
  1. 主查询 / 兜底查询，优先从搜索摘要提取经过域名归属、个人姓名与上下文交叉核对的邮箱与电话；
  2. 摘要未命中邮箱时，仅对同公司官网个人页（最多前 2 条，跳过聚合/社交/反爬站）做轻量补读；
  3. 严防跳槽/跨司旧邮箱、公共邮箱和传真号，结果携带原始具名证据落盘缓存（命中 7 天、未中 1 天）。
"""
import hashlib
import ipaddress
import json
import re
import threading
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit
import zlib

import httpx

from .. import config, proxy_runtime
from . import broker_directory as directory
from .contact_quality import (_email_ok, _phone_key,
                              has_direct_contact)

ENDPOINT = "https://google.serper.dev/search"

FREE_MAIL_DOMAINS = {
    "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "aol.com",
    "icloud.com", "me.com", "msn.com", "live.com", "comcast.net",
    "att.net", "sbcglobal.net",
}

_SKIP_HOSTS = {
    "loopnet.com", "crexi.com", "cityfeet.com", "commercialcafe.com",
    "commercialsearch.com", "officespace.com", "linkedin.com", "facebook.com",
    "instagram.com", "twitter.com", "x.com", "yelp.com", "rocketreach.co",
    "zoominfo.com", "contactout.com", "wiza.co", "apollo.io", "hunter.io",
    "signalhire.com", "lusha.com", "truepeoplesearch.com", "whitepages.com",
    "beenverified.com", "spokeo.com", "radaris.com", "experience.com",
    "brevitas.com", "zillow.com", "realtor.com",
}

# 只允许已明确配置的公司和域名；相似拼写、缩写及联盟名称不能证明所有权。
_COMPANY_DOMAINS = {
    "jared commercial": "jaredcommercial.com",
    "westmac": "westmac.com",
    "westmac commercial brokerage company": "westmac.com",
    "illi commercial real estate": "illicre.com",
    "daum": "daumcommercial.com",
    "daum commercial real estate": "daumcommercial.com",
    "majestic realty": "majesticrealty.com",
    "colliers arkansas": "ar.colliers.com",
    "colliers arkansas inc": "ar.colliers.com",
    "egs commercial real estate": "egsinc.com",
    "egs commercial": "egsinc.com",
    "cushman wakefield egs inc": "egsinc.com",
    "cushman wakefield egs": "egsinc.com",
    "cushman wakefield egs commercial real estate": "egsinc.com",
    "keller williams": "kw.com",
    "keller williams realty": "kw.com",
    "marcus millichap": "marcusmillichap.com",
}

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(
    r"(?:^|(?<=[\s:|(/,;]))"
    r"(?:\+?1[ .-]?)?(?:\([2-9]\d{2}\)|[2-9]\d{2})[ .-]?[2-9]\d{2}[ .-]?\d{4}"
    r"(?:\s*(?:x|ext\.?|extension|;ext=)\s*#?\s*\d{1,8})?"
    r"(?!\s*(?:x|ext\.?|extension|;ext=)\s*#?\s*\d)(?=$|[\s),.;:/])",
    re.I,
)
_FAX_PREFIX_RE = re.compile(r"(?:\bfax\b|\bfacsimile\b|\bf)\s*[:#-]?\s*$", re.I)

_LOCKS = [threading.Lock() for _ in range(32)]
_FILE_LOCK = threading.Lock()
_COOLDOWN = {}


def _cache_path(key: str) -> Path:
    return Path(config.DATA_DIR) / "email_verified" / f"{key}.json"


def _host_matches_skip(host: str) -> bool:
    host = (host or "").lower().removeprefix("www.")
    return any(host == skip or host.endswith("." + skip) for skip in _SKIP_HOSTS)


def _company_domain(company: str) -> str:
    key = directory._company_words(company)
    if key in _COMPANY_DOMAINS:
        return _COMPANY_DOMAINS[key]
    firm = directory._company(company)
    return directory._SITES.get(firm, ("", ""))[0]


def _domain_matches_company(domain: str, company: str) -> bool:
    return bool(_company_domain(company) and
                (domain or "").lower().removeprefix("www.") == _company_domain(company))


def _extract_phones(text: str) -> list[str]:
    out = []
    seen = set()
    for m in _PHONE_RE.finditer(text or ""):
        prefix = (text or "")[max(0, m.start() - 24):m.start()]
        if _FAX_PREFIX_RE.search(prefix):
            continue
        raw = m.group(0).strip()
        key = _phone_key(raw)
        if key and key not in seen:
            seen.add(key)
            out.append(raw)
    return out


def _post_search(query: str) -> tuple[dict | None, int | None]:
    from ..browser import current_job_cancelled
    if current_job_cancelled():
        return None, None
    token = config.SERPER_API_KEY
    if not token or token == "test-api-key":
        return None, None
    if not proxy_runtime.wait_ready():
        return None, None
    headers = {"X-API-KEY": token, "Content-Type": "application/json"}
    payload = {"q": query, "num": 10, "gl": "us", "hl": "en"}
    for attempt in range(2):
        if attempt:
            time.sleep(0.5)
        try:
            with httpx.Client(
                timeout=httpx.Timeout(20, connect=8),
                proxy=proxy_runtime.url() or None,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                if current_job_cancelled():
                    return None, None
                resp = client.post(ENDPOINT, json=payload, headers=headers)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            continue
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError):
            return None, None
        if resp.status_code != 200:
            return None, resp.status_code
        try:
            data = resp.json()
        except ValueError:
            return None, None
        return (data if isinstance(data, dict) else None), 200
    return None, None


def _words(value):
    return " ".join(re.findall(r"[^\W_]+", str(value or "").casefold()))


def _without_contacts(text):
    return _EMAIL_RE.sub(" ", re.sub(r"https?://\S+", " ", text))


def _has_name(text, who):
    # 只认标题或姓名栏中的完整人名，防止把其他人的复姓、前名或辈分后缀截掉。
    target = _words(who["name"])
    company = _words(who.get("company"))
    for field in re.split(r"[\n|;,:]|\s+[-–—]\s+", _without_contacts(text)):
        value = _words(field)
        if not target or f" {target} " not in f" {value} ":
            continue
        before, _, after = value.partition(target)
        left, right = before.strip(), after.strip()
        if (left in {"", "contact", "meet", company} or _ROLE_FIELD_RE.fullmatch(left)) and (
                right in {"", "email", "profile", company} or _ROLE_FIELD_RE.fullmatch(right)):
            return True
    return False


def _known_domain(who):
    expected = _company_domain(who.get("company", ""))
    supplied = str(who.get("domain") or "").lower()
    if not expected and who.get('_discovered_domain'):
        return who['_discovered_domain']
    return expected if expected and (not supplied or supplied == expected) else ""


def _email_person_matches(email, who):
    return (directory._email_matches_person(email, who['name'])
            or email.lower() == who.get('_anchored_email'))


def _email_allowed_for_who(email: str, who: dict, source_phone_keys) -> bool:
    if (not _email_ok(email) or not has_direct_contact(who["name"], "", email)
            or not _email_person_matches(email, who)):
        return False
    dom = email.split("@")[1].lower()
    if dom in FREE_MAIL_DOMAINS:
        # 必须使用来源中的完整个人号码，绝不能把请求自身的号码当作佐证。
        return bool(who.get("phone") and who["phone"] in source_phone_keys)
    return bool(_known_domain(who) and dom == _known_domain(who))


def _region_lines(lines):
    from ..email_enrich import _REGIONS
    result = []
    for line in lines:
        for full, code in _REGIONS.items():
            if len(full) > 2:
                line = re.sub(r"(?i)\b([A-Za-z][A-Za-z '-]*?)(,?\s+)" + re.escape(full)
                              + r"\b(?=\s*(?:\d{5})?(?:[.;:]|$))",
                              lambda m: m[1] + m[2] + code, line)
        result.append(line)
    return result


def _region_evidence(lines):
    regions = []
    # 摘要可能把地址和联系方式放在同一行；州必须附属于明确的城市地址。
    pattern = re.compile(r"\b([A-Za-z][A-Za-z '-]*?),?\s+([A-Z]{2})\b(?:\s+\d{5})?")
    lines = _region_lines(lines)
    for i, line in enumerate(lines):
        state = directory._explicit_state_at(lines, i)
        if state:
            city = re.split(r",?\s+" + state + r"\b", line, flags=re.I)[0]
            regions.append((_words(city), state))
        else:
            for match in pattern.finditer(re.sub(r"\s+[-–—]\s+", ";", line)):
                if match[2] in directory._STATE_CODES:
                    regions.append((_words(match[1]), match[2]))
    return regions


def _phone_evidence(lines):
    merged = []
    for line in lines:
        # 可见分机可能是单独的 span/p。保留在同一号码内，不能退化成十位主号。
        if re.fullmatch(r"(?:x|ext\.?|extension|;ext=)\s*#?\s*\d+", line.strip(), re.I) and merged:
            merged[-1] += " " + line.strip()
        else:
            merged.append(line)
    text = "\n".join(merged)
    all_phones = {_phone_key(p): p for line in merged
                  for p in _extract_phones(line.replace("tel:", ""))}
    personal, excluded = set(), set()
    label = re.compile(r"\b(Direct|Mobile|Cell|Personal|Fax|Facsimile|Office|Main|Switchboard)\b"
                       r"(?: phone)?\s*[:#-]?\s*", re.I)
    matches = list(label.finditer(text))
    for i, match in enumerate(matches):
        # 下一种联系方式是硬边界，Office: 换行不得吞掉后面的 Direct:。
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        tail = text[match.end():end]
        nums = {_phone_key(p) for p in _extract_phones(tail.replace("tel:", ""))}
        if match[1].lower() in {"direct", "mobile", "cell", "personal"}:
            personal.update(nums)
        else:
            excluded.update(nums)
    # tel: 主号与可见文字的分机并存时，不默默降低证据精度。
    for key in tuple(all_phones):
        if 'x' not in key and any(other.startswith(key + 'x') for other in all_phones):
            all_phones.pop(key)
            personal.discard(key)
            excluded.discard(key)
    return all_phones, personal - excluded, excluded


# 职称只在完整字段或完整短语中排除，不能把姓名里的词拼进下一行职称。
_ROLE = (r"(?:(?:Senior|Executive|Regional|Managing|Associate)\s+)*"
         r"(?:Vice\s+President|Managing\s+Director|Director|President|Broker|Partner|"
         r"Shareholder|Associate|Principal|Manager|Chief (?:Executive|Operating|Financial) Officer|CEO|COO|CFO|REALTOR|SIOR|CCIM)")
_ROLE_PHRASE_RE = re.compile(r"\b(?:(?:Senior|Executive|Regional)\s+)*(?:Vice\s+President|Managing\s+Director)\b", re.I)
_ROLE_FIELD_RE = re.compile(r"(?:" + _ROLE + r")(?:\s*[,/|]\s*(?:" + _ROLE + r"))*", re.I)
_ADDRESS_RE = re.compile(r"(^|[\n.;|:])[ \t]*[A-Z][a-z]+(?: [A-Z][a-z]+){0,1},?"
                         r"[ \t]+[A-Z]{2}\b(?:[ \t]+\d{5})?(?=$|[\n.;|:])")


def _identity_conflicts(lines, who):
    text = _without_contacts("\n".join(_region_lines(lines)))
    current = re.search(r"\bcurrent (?:employer|company)\s*:\s*([^.;\n]+)", text, re.I)
    company_conflict = bool(current and _words(current[1]) != _words(who.get('company', '')))
    if current:
        # 已单独核对的雇主字段不能再被当作另一人姓名。
        text = text[:current.start()] + ' ' + text[current.end():]
    # 先移除完整地址，再移除本市名，否则会留下 CA 与下一行 Executive 拼接。
    city = who.get('city', '')
    if city:
        # 已知城市从其自身开头删除，绝不把前面的 Jane Smith 作为城市前缀吞掉。
        text = re.sub(r"\b" + re.escape(city) + r",?\s+(?:"
                      + '|'.join(sorted(directory._STATE_CODES)) + r")\b(?:\s+\d{5})?",
                      ' | ', text, flags=re.I)
    for value in (who['name'], who.get('company', ''), who.get('city', '')):
        if value:
            pattern = r"\b" + r"[\W_]+".join(re.escape(w) for w in re.findall(r"[^\W_]+", value)) + r"\b"
            text = re.sub(pattern, ' ', text, flags=re.I)
    expected = _known_domain(who)
    for company in list(directory._SITES) + list(_COMPANY_DOMAINS):
        pattern = r"\b" + r"[\W_]+".join(re.escape(w) for w in re.findall(r"[^\W_]+", company)) + r"\b"
        if _company_domain(company) != expected and re.search(pattern, text, re.I):
            company_conflict = True
        text = re.sub(pattern, ' ', text, flags=re.I)
    # 用硬分隔符保留标题、地址、角色字段边界，不把删除后的两段粘成人名。
    text = _ROLE_PHRASE_RE.sub(' | ', text)
    fields = re.split(r"([\n|;,.:])", text)
    for i, field in enumerate(fields):
        if _ROLE_FIELD_RE.fullmatch(field.strip()):
            fields[i] = ' '
    text = ''.join(fields)
    before_label = _ADDRESS_RE.sub(lambda m: m[1] + ' ', text)
    before_label = re.sub(r"\b(?:Contact|Information|Phone)\b", ' ', before_label, flags=re.I)
    if re.search(r"\b[a-z][a-z'-]+(?:\s+[a-z][a-z'-]+){1,3}(?:\s+|\s*[.;,|:]\s*)"
                 r"(?:Direct|Mobile|Cell|Personal|Email)(?: phone)?\s*:", before_label, re.I):
        return True, company_conflict
    text = re.sub(r"\b(?:Contact|Information|Email|Phone|Direct|Mobile|Personal|Cell|Office|Main|Fax)\b", ' ', text)
    # 先保留跨行边缘姓名，再删除非目标城市，避免把 Smith Irvine 当地址吞掉。
    for match in re.finditer(r"\b([A-Za-z][A-Za-z'-]+)[ \t]*\n[ \t]*([A-Za-z][A-Za-z'-]+)\b", text):
        left, right = match.groups()
        if (left not in directory._STATE_CODES and right not in directory._STATE_CODES
                and not _ROLE_FIELD_RE.fullmatch(left) and not _ROLE_FIELD_RE.fullmatch(right)):
            return True, company_conflict
    text = _ADDRESS_RE.sub(lambda m: m[1] + ' ', text)
    if re.search(r"\b[A-Z][A-Za-z'-]+(?:[ \t]+[A-Z][A-Za-z'-]+){1,3}\b", text):
        return True, company_conflict
    return False, company_conflict


def _has_other_identity(lines, who):
    return any(_identity_conflicts(lines, who))


def _conflict(reason):
    return {"status": "conflict", "reason": reason}


def _validate_block(lines, url, who, *, official=False, evidence=None):
    text = "\n".join(lines)
    if not lines or not _has_name(lines[0], who):
        return {"status": "miss"}
    if re.search(r"\b" + re.escape(who["name"]) + r",?\s+(?:Jr|Sr|II|III|IV|V)\b", text, re.I):
        return _conflict("mixed_identity")
    identity_lines = lines
    license_no = str(who.get('broker_license') or '')
    license_pattern = r'(?i)\b(?:DRE|BRE|LIC(?:ENSE)?)(?:\s+(?:No\.?|Number))?\s*[#:]?\s*(\d{6,12})\b'
    licenses = set(re.findall(license_pattern, text))
    if license_no and licenses - {license_no}:
        return _conflict('license')
    if who.get('_page_license_anchor'):
        identity_lines = [re.sub(r'(?i)\bCA\s+(?=(?:DRE|BRE)\b)', '',
                                re.sub(license_pattern, '', line)).strip() for line in lines]
    mixed_person, company_conflict = _identity_conflicts(identity_lines, who)
    if mixed_person:
        return _conflict("mixed_identity")
    if company_conflict or re.search(
            r"\b(former(?:ly)?|previous(?:ly)?|ex[- ]employee|left|leaving)\b",
            _without_contacts(text), re.I):
        return _conflict("employment")
    if re.search(r"\b(assistant|team members|other brokers)\b", text, re.I):
        return _conflict("mixed_identity")
    clean = _words(_without_contacts(text))
    company = _words(who.get("company", ""))
    if not official and (not company or f" {company} " not in f" {clean} "):
        return {"status": "miss"}
    phones, personal, excluded = _phone_evidence(lines)
    known = who.get("phone") or ""
    # 一张具名名片上的个人号码或未标注号码与既有号码不一致时保留冲突。
    active = set(phones) - excluded
    if known and active - {known}:
        return _conflict("phone")
    regions = _region_evidence(lines)
    state = str(who.get("state") or "").upper()
    if regions and any(st != state for _, st in regions):
        return _conflict("state")
    page_anchor = official and ((who.get('_page_phone_anchor') and known and known in personal)
                                or who.get('_page_license_anchor'))
    if not state or (not regions and not page_anchor):
        return {"status": "miss"}
    city = _words(who.get("city", ""))
    same_city = bool(city and any(c == city for c, _ in regions))
    if not same_city and not (known and known in personal) and not page_anchor:
        return {"status": "miss"}
    if who.get('_discovered_employer') and not ((known and known in personal)
                                               or (license_no and license_no in licenses)):
        return {"status": "miss"}
    emails = {em.lower() for em in _EMAIL_RE.findall(text)
              if _email_allowed_for_who(em.lower(), who, personal)}
    # 同一个名片块出现其他人的工作邮箱时不能任意选取目标邮箱。
    other_emails = {em.lower() for em in _EMAIL_RE.findall(text)
                    if _email_ok(em) and has_direct_contact(who['name'], '', em)
                    and not _email_person_matches(em, who)}
    unexpected_company_emails = {em.lower() for em in _EMAIL_RE.findall(text)
                                 if _email_ok(em) and _known_domain(who)
                                 and em.lower().split('@')[1] not in FREE_MAIL_DOMAINS | {_known_domain(who)}
                                 and has_direct_contact(who['name'], '', em)}
    if other_emails or unexpected_company_emails:
        return _conflict("email_owner")
    if len(emails) > 1:
        return _conflict("multiple_emails")
    supp_phone = (phones[next(iter(personal))]
                  if not known and len(personal) == 1 and _known_domain(who) else "")
    if not emails and not supp_phone:
        return {"status": "miss"}
    return {"status": "hit" if emails else "phone_only", "email": next(iter(emails), ""),
            "phone": supp_phone, "source": "Serper", "url": url,
            "kind": "Google定位公司官网" if official else "Google搜索公开名片",
            "score": 95 if official else 90, "evidence": evidence}


def _source_key(url):
    parsed = urlsplit(url)
    # 查询参数/fragment不能把同一来源伪装成另一个独立佐证。
    return (parsed.hostname or '').lower().removeprefix('www.') + parsed.path.rstrip('/')


def _extract_from_organic(organic: list, who: dict, *, uncertain_sources=()) -> dict:
    accepted = []
    rejected_sources = set(uncertain_sources)
    hard_conflict = None
    for item in organic or []:
        if not isinstance(item, dict):
            continue
        title, snippet, link = (str(item.get(k) or "") for k in ("title", "snippet", "link"))
        try:
            parsed = urlsplit(link)
            if parsed.scheme != 'https' or not parsed.hostname or parsed.port is not None or parsed.username or parsed.password:
                continue
            try:
                ipaddress.ip_address(parsed.hostname)
            except ValueError:
                if '.' not in parsed.hostname or parsed.hostname.endswith('.local'):
                    continue
            else:
                continue
        except ValueError:
            continue
        if not _has_name(title, who):
            continue
        evidence = {"schema": 2, "type": "snippet", "item": dict(title=title, snippet=snippet, link=link)}
        result = _validate_block([title, snippet], link, who, evidence=evidence)
        if result["status"] == "conflict":
            if (_is_candidate_team_url(link, title, who)
                    and result.get("reason") in {"employment", "phone", "state", "multiple_emails", "email_owner"}):
                hard_conflict = result
            else:
                emails = _EMAIL_RE.findall(title + '\n' + snippet)
                personal = _phone_evidence([title, snippet])[1]
                if personal or any(directory._email_matches_person(em.lower(), who['name']) for em in emails):
                    rejected_sources.add(_source_key(link))
            continue
        if result["status"] in {"hit", "phone_only"}:
            accepted.append(result)
    if hard_conflict:
        return hard_conflict
    # 先检查所有未受自身来源争议影响的合格名片，不能让第三张噪声卡抹掉双候选冲突。
    accepted = [result for result in accepted if _source_key(result['url']) not in rejected_sources]
    phone_keys = {_phone_key(result['phone']) for result in accepted if result.get('phone')}
    emails = {result['email'] for result in accepted if result.get('email')}
    if len(phone_keys) > 1 or len(emails) > 1:
        return _conflict("multiple_contacts")
    # 矛盾第三方来源只有新的独立官网具名佐证才能化解，不能用同URL的第二份摘要自证。
    if rejected_sources:
        accepted = [result for result in accepted
                    if _is_candidate_team_url(result['url'], who['name'], who)]
    emails = {result['email'] for result in accepted if result.get('email')}
    if emails:
        hits = [result for result in accepted if result.get('email')]
        return next((result for result in hits if result.get('phone')), hits[0])
    if rejected_sources:
        # 只有电话不能化解邮箱归属争议；继续查，但最终不作为可付费的普通未命中。
        return {"status": "miss", "uncertain": True, "uncertain_sources": sorted(rejected_sources)}
    return accepted[0] if accepted else {"status": "miss"}


def _is_candidate_team_url(url: str, title: str, who: dict) -> bool:
    try:
        u = urlsplit(url)
        host = (u.hostname or "").lower().removeprefix("www.")
        if u.scheme != "https" or not host or u.port is not None or u.username or u.password:
            return False
    except ValueError:
        return False
    # 固定公司域名允许 www，不能把任意子域视为已验证官网。
    if host != _known_domain(who) or _host_matches_skip(host):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if _has_name(title, who):
            return True
        if who.get('phone') or who.get('broker_license'):
            from .contact_discovery import middle_variant
            return any(middle_variant(who['name'], field.strip())
                       for field in re.split(r'[|]|\s+[-–—]\s+', title))
        return False
    return False


def _person_block(rows, who):
    # 人员页以可见完整姓名为边界；不能跨入下一位人员或助理区域。
    starts = [i for i, (kind, val) in enumerate(rows)
              if (kind in {'h1', 'h2', 'h3'} or _words(val) == _words(who['name'])) and _has_name(val, who)]
    if len(starts) != 1:
        return []
    start = starts[0]
    stop = len(rows)
    for i in range(start + 1, len(rows)):
        kind, value = rows[i]
        if kind in {'h1', 'h2', 'h3'}:
            stop = i
            break
        if (kind == 'text' and directory.personal_name(value)
                and not directory._explicit_state_at(_region_lines([v for _, v in rows[i:i + 2]]), 0)
                and not re.search(r"\b(vice|president|director|broker|commercial|realty|estate|partner)\b", value, re.I)
                and not _has_name(value, who)):
            stop = i
            break
        if re.search(r"\b(assistant|other brokers|team members)\b", value, re.I):
            stop = i
            break
    return rows[start:stop]


def _extract_page_phone(rows: list, who: dict) -> str:
    block = _person_block(rows, who)
    phones, personal, _ = _phone_evidence([v for _, v in block])
    return phones[next(iter(personal))] if len(personal) == 1 else ""


def _parse_team_html(html: str, url: str, who: dict) -> dict:
    if not _is_candidate_team_url(url, who['name'], who):
        return {"status": "miss"}
    page = directory._PublicPage()
    page.feed(html)
    from .contact_discovery import page_identity
    who = page_identity(page, who)
    block = _person_block(page.rows, who)
    if not block:
        return {"status": "miss"}
    lines = [v[7:].split('?', 1)[0] if k == 'link' and v.lower().startswith('mailto:')
             else v for k, v in block]
    _, personal, _ = _phone_evidence(lines)
    # 同一个号码若也出现在名片外、页脚、Office 或其他人的区域，不能当作个人锚点。
    start = next(i for i in range(len(page.rows)) if page.rows[i:i + len(block)] == block)
    outside = [v for _, v in page.rows[:start] + page.rows[start + len(block):]] + page.nonpersonal
    outside_keys = set(_phone_evidence(outside)[0])
    if personal & outside_keys:
        return _conflict("shared_phone")
    evidence = {"schema": 2, "type": "page", "html": html, "url": url}
    return _validate_block(lines, url, who, official=True, evidence=evidence)


class _PageError(Exception):
    """仅传递固定的诊断文本，避免在轨迹中保存原始 URL 或异常。"""


def _read_public_profile(url, *, public_only=False):
    """入口已由 _is_candidate_team_url 校验。只允许同一官网与 www 别名。"""
    origin = urlsplit(url).hostname.lower().removeprefix("www.")
    limit = 2_000_000

    def read():
        target = url
        chain = [url]
        deadline = time.monotonic() + 15
        for hop in range(4):
            if public_only:
                from .contact_discovery import public_url
                if not public_url(target, resolve=True):
                    raise _PageError('候选官网地址不属于可访问的公网范围')
            with httpx.stream("GET", target, follow_redirects=False, timeout=5,
                              headers={"Accept-Encoding": "gzip, deflate"},
                              proxy=proxy_runtime.url() or None, trust_env=False) as response:
                if response.is_redirect:
                    if hop == 3:
                        raise _PageError("跳转次数过多")
                    location = response.headers.get("location")
                    if not location:
                        raise _PageError("跳转缺少地址")
                    target = urljoin(target, location)
                    dest = urlsplit(target)
                    chain.append(target)
                    if dest.scheme != "https" or dest.netloc.lower() not in (origin, "www." + origin):
                        raise _PageError("跳转超出已核实官网范围")
                    continue
                if response.status_code != 200:
                    raise _PageError(f"HTTP {response.status_code}")
                mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
                if mime not in ("text/html", "application/pdf"):
                    raise _PageError("非 HTML 或 PDF 页面")
                encoding = response.headers.get("content-encoding", "identity").strip().lower()
                if encoding not in ("identity", "gzip", "deflate"):
                    raise _PageError("暂不支持该压缩格式")
                decoder = None if encoding == "identity" else zlib.decompressobj(31 if encoding == "gzip" else 15)
                data = bytearray()
                received = 0
                for chunk in response.iter_raw():
                    received += len(chunk)
                    if time.monotonic() > deadline:
                        raise _PageError("读取超时")
                    if received > limit:
                        raise _PageError("页面超过 2 MB")
                    data.extend(decoder.decompress(chunk, limit + 1 - len(data)) if decoder else chunk)
                    if len(data) > limit:
                        raise _PageError("页面超过 2 MB")
                if decoder and (not decoder.eof or decoder.unused_data):
                    raise _PageError("压缩内容不完整或有额外数据")
                if not data.strip():
                    raise _PageError("页面为空")
                if mime == "application/pdf":
                    if not data.startswith(b"%PDF-"):
                        raise _PageError("PDF 内容无效")
                    return bytes(data), chain
                return data.decode("utf-8", "replace"), chain

    try:
        return proxy_runtime.run_connected(read)
    except httpx.TimeoutException:
        raise _PageError("读取超时") from None
    except (httpx.HTTPError, OSError):
        raise _PageError("网络连接异常") from None
    except (ValueError, httpx.InvalidURL, zlib.error):
        raise _PageError("地址或压缩内容无效") from None


def _parse_brochure(pages, url, who):
    """仅在同一官网宣传册中存在唯一具名、独立直线与工作邮箱时接受。"""
    if not _is_candidate_team_url(url, who["name"], who):
        return {"status": "miss"}
    lines = [[s.strip() for s in page.splitlines() if s.strip()] for page in pages]
    starts = [(page, i) for page in lines for i, line in enumerate(page)
              if _words(line) == _words(who["name"])]
    if len(starts) != 1:
        return {"status": "miss"}
    page, start = starts[0]
    card = page[start:start + 10]
    # 只取独立的短名片。无法排除多栏错配、共享电话或多联系人时，不能猜选。
    emails = {e.lower() for e in _EMAIL_RE.findall("\n".join(pages))}
    if len(emails) != 1 or not next(iter(emails)).endswith("@" + _known_domain(who)):
        return _conflict("mixed_identity") if emails else {"status": "miss"}
    numbers, direct, excluded = _phone_evidence(card)
    if len(direct) != 1 or set(numbers) != direct or excluded:
        return {"status": "miss"}
    if who.get("phone") and who["phone"] not in direct:
        return _conflict("phone")
    outside = [s for group in lines for i, s in enumerate(group)
               if group is not page or not start <= i < start + len(card)]
    if direct & set(_phone_evidence(outside)[0]):
        return _conflict("shared_phone")
    result = _validate_block(card, url, who, official=True,
                             evidence={"schema": 2, "type": "brochure", "url": url,
                                       "pages": ["\n".join(card)]})
    if result["status"] == "hit":
        result["kind"] = "经纪公司官网宣传 PDF"
        return result
    return result if result["status"] == "conflict" else {"status": "miss"}


def _fetch_team_page(organic: list, who: dict, stopped, *, uncertain_sources=(), mark=None) -> dict:
    if not _known_domain(who):
        from .contact_discovery import explore
        return explore(organic, who, stopped, mark=mark)
    checked = 0
    unavailable = False
    disputed = set(uncertain_sources)
    uncertain = bool(disputed)
    seen_urls = set()
    accepted = []
    for item in organic or []:
        if stopped():
            return {"status": "stopped"}
        if not isinstance(item, dict):
            continue
        url = str(item.get("link") or "").strip()
        title = str(item.get("title") or "")
        if not url or not _is_candidate_team_url(url, who["name"], who):
            continue
        path = urlsplit(url).path.lower()
        directory_result = re.search(r"/(?:team|people|professionals|agents|brokers|directory|staff)/?$", path)
        if not _has_name(title, who) and not (
                (directory_result or path.endswith(".pdf")) and _has_name(str(item.get("snippet") or ""), who)):
            continue
        source_key = _source_key(url)
        if source_key in seen_urls:
            continue
        checked += 1
        try:
            page = _read_public_profile(url)
            html, chain = page if isinstance(page, tuple) else (page, [url])
        except _PageError as exc:
            if mark:
                mark(f"官网候选页 {checked} · {exc}", "page_unavailable")
            html, chain = "", [url]
        keys = {_source_key(link) for link in chain}
        duplicate = bool(keys & seen_urls)
        seen_urls.update(keys)
        if keys & disputed:
            disputed.update(keys)
        if html and not duplicate:
            if isinstance(html, bytes):
                from .contact_brochure import extract_pages
                pages = extract_pages(html)
                parsed = _parse_brochure(pages, chain[-1], who) if pages else {"status": "page_unavailable"}
                if not pages:
                    unavailable = True
                if mark:
                    mark("官网宣传 PDF · 具名联系方式核对", parsed["status"])
            else:
                parsed = _parse_team_html(html, chain[-1], who)
                if directory_result and mark:
                    mark("官网人员目录 · 具名联系方式核对", parsed["status"])
            if parsed.get("reason") == "mixed_identity":
                uncertain = True
                disputed.update(keys)
            elif parsed["status"] == "conflict":
                return parsed
            elif parsed["status"] in {"hit", "phone_only"}:
                accepted.append((parsed, keys))
        elif not html:
            unavailable = True
        if checked >= 2:
            break
    accepted = [row for row, keys in accepted if not keys & disputed]
    # 两页都核对后再选取同一张名片，避免按搜索顺序写入相互冲突的号码或邮箱。
    phones = {_phone_key(row["phone"]) for row in accepted if row.get("phone")}
    emails = {row["email"] for row in accepted if row.get("email")}
    if len(phones) > 1 or len(emails) > 1:
        return _conflict("multiple_contacts")
    if emails or (accepted and not uncertain):
        return max(accepted, key=lambda row: (bool(row.get("email")), bool(row.get("phone"))))
    return {"status": "page_unavailable" if unavailable else "unverified" if uncertain else "miss"}


def _query_context(who):
    return [who.get('city', '').casefold(), who.get('phone', '')]


def _revalidate_cached(data: dict, who: dict) -> dict:
    if data.get('status') == 'miss':
        return ({'status': 'miss', 'cached': True} if data.get('query_context') == _query_context(who)
                else {'status': 'stale_miss'})
    evidence = data.get('evidence') or {}
    if evidence.get('schema') != 2:
        return {'status': 'stale_miss'}
    if evidence.get('type') == 'snippet':
        result = _extract_from_organic([evidence.get('item', {})], who)
    elif evidence.get('type') == 'brochure':
        result = _parse_brochure(evidence.get('pages') or [], evidence.get('url', ''), who)
    elif evidence.get('type') == 'page':
        result = _parse_team_html(evidence.get('html', ''), evidence.get('url', ''), who)
    elif evidence.get('type') == 'discovered_page':
        from .contact_discovery import parse_discovered
        result = parse_discovered(evidence.get('html', ''), evidence.get('url', ''), who)
    else:
        return {'status': 'stale_miss'}
    if result['status'] == 'miss':
        return {'status': 'conflict', 'cached': True} if result.get('uncertain') else {'status': 'stale_miss'}
    return dict(result, cached=True)


def _valid_search(data):
    # 某些错误响应同时包含空 organic，不能负缓存或继续触发计费查询。
    return (isinstance(data, dict) and isinstance(data.get("organic"), list)
            and not data.get("error") and not data.get("errors")
            and data.get("success") is not False
            and all(str(data[k]).casefold() in {"ok", "success", "200"}
                    for k in ("status", "statusCode", "status_code") if k in data))


def _batch_search(query, cache, mark):
    if cache is None:
        return _post_search(query)
    # 只合并完全相同的搜索，绝不把 A 房源已解析的身份判断套到 B 房源。
    cached = True

    def send():
        nonlocal cached
        cached = False
        # Reparse successful raw results across retries; failed requests are
        # never cached. Scope includes the account so key changes cannot reuse
        # another account's cache. No credentials are stored in the file.
        key = hashlib.sha256(json.dumps(['raw-v1', query, ENDPOINT,
            hashlib.sha256(config.SERPER_API_KEY.encode()).hexdigest()]).encode()).hexdigest()
        path = Path(config.DATA_DIR) / 'email_search' / (key + '.json')
        try:
            saved = json.loads(path.read_text(encoding='utf-8'))
            if 0 <= time.time() - saved['ts'] < 86400 and _valid_search(saved['data']):
                if mark:
                    mark('Serper · 已保存搜索结果重新核验', 'ok', True)
                return saved['data'], 200
        except (OSError, ValueError, TypeError, KeyError):
            pass
        response = _post_search(query)
        if response[1] == 200 and _valid_search(response[0]):
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                temp = path.with_suffix('.tmp')
                temp.write_text(json.dumps({'ts': time.time(), 'data': response[0]}), encoding='utf-8')
                temp.replace(path)
            except OSError:
                pass
        return response

    response = cache.members(("Serper", query), send, paid=True)
    if cached and mark:
        mark("Serper · 同批搜索结果复用", "ok", True)
    return response if isinstance(response, tuple) else (None, None)


def _mark_search_failure(code, mark):
    if mark:
        label = f'HTTP {code}' if isinstance(code, int) else '连接或响应异常'
        mark('Serper API · ' + label, 'api_error')


def _discover_employer(who, stopped, mark=None, cache=None):
    """Discover only on known official domains; existing card validators still decide.

    Search results and domain names alone never constitute an accepted contact.
    Conflicting employers stop discovery rather than picking the first result.
    """
    if stopped():
        return {'status': 'stopped'}
    state = who.get('state') or ''
    city = who.get('city') or ''
    if state not in directory._STATE_CODES or not city:
        return {'status': 'no_identity'}
    phone = who.get('phone') or ''
    anchor = ('"' + phone.split('x', 1)[0] + '"') if phone else f'"{city}" "{state}"'
    query = f'"{who["name"]}" {anchor} commercial real estate broker email'
    data, code = _batch_search(query, cache, mark)
    if code in (401, 402, 403, 429):
        _mark_search_failure(code, mark)
        return {'status': 'cooldown', 'code': code}
    if code != 200 or not _valid_search(data):
        _mark_search_failure(code, mark)
        return {'status': 'api_error', 'code': code}
    organic = data.get('organic') or []
    candidates = {}
    for item in organic:
        if not isinstance(item, dict):
            continue
        title = str(item.get('title') or '')
        link = str(item.get('link') or '')
        if not _has_name(title, who):
            continue
        # Only canonical firms already supported by the fixed official-domain map.
        for company in directory._SITES:
            proposed = dict(who, company=company, domain=_company_domain(company), _discovered_employer=True)
            if _is_candidate_team_url(link, title, proposed):
                candidates[company] = proposed
    if len(candidates) > 1:
        return _conflict('employment')
    if not candidates:
        from .contact_discovery import explore
        return explore(organic, who, stopped, mark=mark)
    proposed = next(iter(candidates.values()))
    if mark:
        mark('Serper · 发现官网候选身份（仍需名片核验）', 'ok')
    result = _extract_from_organic(organic, proposed)
    if result['status'] != 'miss':
        return result
    return _fetch_team_page(organic, proposed, stopped,
                            uncertain_sources=result.get('uncertain_sources', ()), mark=mark)


def _run_queries(who: dict, stopped, mark=None, cache=None) -> dict:
    if stopped():
        return {"status": "stopped"}
    name = who["name"]
    co = who.get("company") or ""
    st = who.get("state") or ""
    dom = who.get("domain") or ""
    ph = who.get("phone") or ""

    if dom:
        q1 = f'"{name}" "@{dom}"'
    elif ph:
        pfmt = f"{ph[:3]}-{ph[3:6]}-{ph[6:]}"
        q1 = f'"{name}" ("{co}" OR "{pfmt}") email'
    else:
        q1 = f'"{name}" "{co}" email'

    data1, code1 = _batch_search(q1, cache, mark)
    if code1 in (401, 402, 403, 429):
        _mark_search_failure(code1, mark)
        return {"status": "cooldown", "code": code1}
    if code1 != 200 or not _valid_search(data1):
        _mark_search_failure(code1, mark)
        return {"status": "api_error", "code": code1}
    org1 = data1.get("organic") or []
    res1 = _extract_from_organic(org1, who)
    if mark:
        mark("Serper · 姓名与" + ("域名" if dom else "公司或电话" if ph else "公司"), res1["status"])
    if res1["status"] != "miss":
        return res1
    if stopped():
        return {"status": "stopped"}

    q2 = f'"{name}" "{co}" email' if dom else f'"{name}" "{co}" "{st}" "@"'
    if ph:
        digits = ph.split("x", 1)[0]
        number = f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
        q2 = f'"{name}" "{co}" "{number}" email'
    data2, code2 = _batch_search(q2, cache, mark)
    if code2 in (401, 402, 403, 429):
        _mark_search_failure(code2, mark)
        return {"status": "cooldown", "code": code2}
    if code2 != 200 or not _valid_search(data2):
        _mark_search_failure(code2, mark)
        return {"status": "api_error", "code": code2}
    org2 = data2.get("organic") or []
    if mark and not org2:
        mark("Serper · 补充搜索", "miss")
    if org2:
        res2 = _extract_from_organic(org2, who, uncertain_sources=res1.get("uncertain_sources", ()))
        if mark:
            mark("Serper · 补充搜索", res2["status"])
        if res2["status"] != "miss":
            return res2
    if stopped():
        return {"status": "stopped"}

    merged = [*org1, *[x for x in org2 if x not in org1]]
    uncertain_sources = set(res1.get("uncertain_sources", ()))
    if org2:
        uncertain_sources.update(res2.get("uncertain_sources", ()))
    result = _fetch_team_page(merged, who, stopped, uncertain_sources=uncertain_sources, mark=mark)
    if result['status'] not in ('hit', 'phone_only', 'conflict', 'stopped'):
        from .contact_discovery import candidates
        result['candidates'] = (result.get('candidates') or candidates(merged, who, result['status']))[:5]
    if mark:
        mark("Serper · 团队页筛查", result["status"])
    return result


def lookup(who: dict, stopped=lambda: False, *, mark=None, refresh_miss=False, cache=None) -> dict:
    """按姓名+公司/域名/州查询 Serper 并严校归属，命中后缓存原始证据并按新请求重新验证。"""
    token = config.SERPER_API_KEY
    if not token or token == "test-api-key":
        return {"status": "no_key"}

    if not who.get('company'):
        scope = ('Serper', hashlib.sha256(token.encode()).digest())
        with _FILE_LOCK:
            if _COOLDOWN.get(scope, 0) > time.monotonic():
                return {'status': 'cooldown'}
        result = _discover_employer(who, stopped, mark=mark, cache=cache)
        if result.get('status') == 'cooldown':
            with _FILE_LOCK:
                _COOLDOWN[scope] = time.monotonic() + 300
        # Raw search can be shared within the batch. Do not persist an inferred
        # employer as the caller's own trusted identity or reuse its decision.
        return {k: v for k, v in result.items() if k != 'evidence'}

    label = [
        "v4", "Serper",
        _words(who["name"]),
        (who.get("company") or "").casefold(),
        (who.get("domain") or "").casefold(),
        (who.get("state") or "").upper(),
    ]
    key = hashlib.sha256(json.dumps(label).encode()).hexdigest()
    path = _cache_path(key)

    with _LOCKS[int(key[:6], 16) % len(_LOCKS)]:
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            age = time.time() - cached["ts"]
            ttl = 86400 if cached.get("status") == "miss" else 7 * 86400
            if 0 <= age < ttl and not (refresh_miss and cached.get("status") in ("miss", "phone_only")):
                reval = _revalidate_cached(cached, who)
                if reval["status"] != "stale_miss" and (reval["status"] != "miss" or cached.get("status") == "miss"):
                    return {k: v for k, v in reval.items() if k != "evidence"}
        except (ValueError, TypeError, OSError, KeyError):
            pass

        if stopped():
            return {"status": "stopped"}

        scope = ("Serper", hashlib.sha256(token.encode()).digest())
        with _FILE_LOCK:
            if _COOLDOWN.get(scope, 0) > time.monotonic():
                return {"status": "cooldown"}

        result = _run_queries(who, stopped, mark=mark, cache=cache)
        if result.get("status") == "cooldown":
            with _FILE_LOCK:
                _COOLDOWN[scope] = time.monotonic() + 300
            return {"status": "cooldown"}

        if result["status"] in ("hit", "phone_only", "miss"):
            record = {
                "status": result["status"],
                "email": result.get("email", ""),
                "phone": result.get("phone", ""),
                "url": result.get("url", ""),
                "score": result.get("score", 0),
                "kind": result.get("kind", ""),
                "evidence": result.get("evidence"),
                "query_context": _query_context(who),
                "ts": time.time(),
            }
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf8")
                tmp.replace(path)
            except OSError:
                pass
        return {k: v for k, v in result.items() if k != "evidence"}
