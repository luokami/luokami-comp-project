"""房源联系人校验及具名经纪人主页的只读补采。"""
import json
import re
import time
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

import httpx

from .. import proxy_runtime


_SITES = {"crexi", "commercialcafe", "commercialsearch", "loopnet", "cityfeet", "officespace", "cbre"}
_PLATFORM_PHONES = {"8882730423"}  # Crexi 公共转接号，见 crexi._PLATFORM_PHONE_DIGITS。
_PROFILE = re.compile(r"/(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:people|professionals?|profiles?|"
                      r"agents?|brokers?|broker-profiles?|broker-directory|team)/[a-z0-9_-]+"
                      r"(?:/[a-z0-9_-]+)*/?", re.I)


def is_missing_contact(value):
    """只替换空值和明确占位值，保留用户输入的无法解析内容。"""
    return str(value or "").strip().casefold() in {
        "", "请联系该官网工作人员", "请联系官网工作人员", "请联系官网", "未知",
        "contact", "contact the broker", "n/a", "na", "-", "null", "none",
    }


def _phone_key(value):
    """只收北美完整号码。分机保留，不用未打码的局部数字推测号码。"""
    match = re.fullmatch(
        r"(?:\+?1[ .-]?)?(?:\(([2-9]\d{2})\)|([2-9]\d{2}))[ .-]?"
        r"([2-9]\d{2})[ .-]?(\d{4})(?:\s*(?:x|ext\.?|extension|;ext=)\s*#?\s*(\d{1,8}))?",
        value, re.I | re.ASCII)
    if not match:
        return ""
    area = match[1] or match[2]
    digits = area + match[3] + match[4]
    if (area.endswith("11") or match[3].endswith("11") or len(set(digits)) == 1
            or digits in _PLATFORM_PHONES):
        return ""
    return digits + ("x" + match[5] if match[5] else "")


def _email_ok(value):
    if not re.fullmatch(r"[a-z0-9_+%'-]+(?:\.[a-z0-9_+%'-]+)*@"
                        r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", value, re.I | re.ASCII):
        return False
    local, domain = value.casefold().split("@")
    if len(local) > 64 or len(value) > 254 or re.fullmatch(r"x{3,}|no[._-]?reply|do[._-]?not[._-]?reply", local):
        return False
    # CBRE 是经纪公司，不能像聚合平台那样排除其员工邮箱。
    return not any(domain == f"{site}.com" or domain.endswith(f".{site}.com")
                   for site in _SITES if site != "cbre")


def sanitize_contact(contact):
    """原地清除非联系方式，保留有效号码的原始显示格式。"""
    for key, scheme, check in (("phone", "tel:", _phone_key), ("email", "mailto:", _email_ok)):
        if key not in contact:
            continue
        value = str(contact[key] or "").strip()
        if value.lower().startswith(scheme):
            value = unquote(value[len(scheme):].split("?", 1)[0]).strip()
        contact[key] = value if check(value) else ""
    if "agent" in contact:
        agent = str(contact["agent"] or "").strip()
        if agent.casefold() in {"请联系该官网工作人员", "未知", "unknown", "n/a", "contact broker", "contact agent"}:
            contact["agent"] = ""


def identity(agent):
    parts = re.split(r"[（(]", str(agent or "").strip().casefold(), maxsplit=1)
    return tuple(" ".join(re.findall(r"[^\W_]+", part)) for part in parts)


def same_agent(first, second):
    a, b = identity(first), identity(second)
    return bool(a[0] and a[0] == b[0] and (len(a) == 1 or len(b) == 1 or a[1] == b[1]))


def named_agent(agent):
    """仅有公司名或名字首词时不足以跨平台确认经纪人。"""
    parts = identity(agent)[0].split()
    return len(parts) >= 2 and parts[-1] not in {
        "realty", "properties", "commercial", "group", "llc", "inc", "llp", "corp", "brokerage",
        "advisors", "partners", "company", "associates", "estate", "team", "office",
    }


_NON_PERSON = re.compile(
    r"\b(?:unknown|unavailable|undisclosed|private|placeholder|not (?:available|provided|listed|disclosed)|"
    r"first name|last name|full name|first last|for lease|general inquiries|help desk|front desk|"
    r"contact|agents?|brokers?|team|staff|realtor|representatives?|office|leasing|sales|support|"
    r"customer|services?|management|development|investments?|advisory|real estate|cbre|jll|"
    r"cushman wakefield|colliers|newmark|llc|llp|pllc|inc|ltd|corp|corporation|partners|"
    r"commercial|property|properties|realty|brokerage|associates|group|company|holdings?|capital|"
    r"enterprises?|ventures?|solutions|advisors?|consultants?|investors?|trust|assets?|"
    r"managers?|directors?|coordinators?|administrators?|assistant|receptionist|owner|"
    r"president|chairman|principal|supervisor|specialist|department|reception|facilities|"
    r"building|landlord|tenant|maintenance|concierge|information|hotline|inquiries|"
    r"l l c|l l p|l p)\b")


def personal_name(agent):
    """姓名只作为匹配线索，公司名、占位文字不能充当具名经纪人。"""
    name = identity(agent)[0]
    if (not named_agent(name) or not re.fullmatch(r"[^\W\d_]+(?: [^\W\d_]+)+", name)
            or _NON_PERSON.search(name)
            or re.search(r"[*•@/&]|[xX]{3,}", re.split(r"[（(]", str(agent))[0])):
        return False
    return True


def has_direct_contact(agent, phone, email):
    """有具名个人和至少一个有效渠道才计入；公共收件箱和公司名不计。"""
    row = {"agent": agent, "phone": phone, "email": email}
    sanitize_contact(row)
    if not personal_name(row["agent"]):
        return False
    local = row["email"].partition("@")[0].lower()
    generic = re.search(r"(?:^|[._+-])(?:admin|info|hello|inquir(?:y|ies)|general|office|"
                        r"leasing|contact(?:us)?|support|sales|marketing|reception|customerservice|"
                        r"service|team|mail|help|management|brokerage|receptionist|frontdesk|"
                        r"leasingoffice|leasingteam|customersupport|enquiries|helpdesk)\d*(?:$|[._+-])", local)
    return bool(row["phone"] or (local and not generic))


def direct_links(agent, phone, email):
    """仅为已核对格式的具名渠道生成可点链接，保留原始字段供查看。"""
    from urllib.parse import quote
    row = dict(phone=phone, email=email)
    sanitize_contact(row)
    links = {}
    if has_direct_contact(agent, phone, ""):
        links["phone"] = "tel:+1" + _phone_key(row["phone"]).replace("x", ";ext=")
    if has_direct_contact(agent, "", email):
        links["email"] = "mailto:" + quote(row["email"], safe="@.+-")
    return links


def matching_channel(a, b):
    return bool(a.get("email") and a["email"].casefold() == b.get("email", "").casefold()
                or a.get("phone") and _phone_key(a["phone"]) == _phone_key(b.get("phone", "")))


def _site(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not re.fullmatch(r"(?:www\.)?[a-z]+\.com", parsed.netloc.lower()):
        return ""
    site = parsed.hostname.split(".")[-2]
    return site if site in _SITES else ""


def _profile_url(url, site):
    parsed = urlsplit(url)
    if not site or _site(url) != site or not _PROFILE.fullmatch(parsed.path) or len(parsed.path) > 240:
        return ""
    return f"https://{parsed.hostname}{parsed.path}"


def extract_profile_url(page, agent, listing_url):
    """仅查看已打开挂牌的可见实名链接。存在歧义、跳转或页面不可用时不补采。"""
    try:
        site = _site(listing_url)
        if not site or not named_agent(agent) or _site(page.url) != site:
            return ""
        if urlsplit(page.url).path.rstrip("/") != urlsplit(listing_url).path.rstrip("/"):
            return ""
        links = page.evaluate("""() => [...document.querySelectorAll('a[href]')]
            .filter(a => a.getClientRects().length && a.innerText.trim())
            .slice(0, 400).map(a => [a.innerText.trim(), a.href])""")
        profiles = {_profile_url(url, site) for name, url in links if same_agent(name, agent)}
        profiles.discard("")
        return profiles.pop() if len(profiles) == 1 else ""
    except Exception:
        return ""


class _People(HTMLParser):
    """只解析显式 Person 数据，避免把站点页脚总机、其他经纪人邮箱混进来。"""
    def __init__(self):
        super().__init__()
        self.collect = False
        self.people = []

    def handle_starttag(self, tag, attrs):
        self.collect = tag == "script" and dict(attrs).get("type") == "application/ld+json"

    def handle_endtag(self, tag):
        self.collect = False

    def handle_data(self, data):
        if not self.collect:
            return
        try:
            root = json.loads(data)
        except (ValueError, RecursionError):
            return
        todo = [root]
        while todo:
            node = todo.pop()
            if isinstance(node, list):
                todo.extend(node)
            elif isinstance(node, dict):
                if node.get("@type") == "Person":
                    self.people.append(node)
                else:
                    todo.extend(node.get(k) for k in ("@graph", "mainEntity", "about"))


def _read_public_profile(url):
    """只读匿名访问。连接失败或超时最多补试一次，HTTP 拒绝和无有效内容不重试。"""
    def read():
        nonlocal attempted
        attempted += 1
        return _stream_profile(url)

    attempted = 0
    try:
        return proxy_runtime.run_connected(read)
    except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.ConnectError):
        if attempted != 1 or not proxy_runtime.wait_ready():
            return ""
        return _stream_profile(url)


def _stream_profile(url, *, timeout=5):
    deadline = time.monotonic() + max(8, timeout + 3)
    with httpx.stream("GET", url, follow_redirects=False, timeout=timeout, headers={"Accept-Encoding": "identity"},
                      proxy=proxy_runtime.url() or None, trust_env=False) as r:
        # 匿名主页要求登录只影响该页，不能停掉公开挂牌。站点限流交给调度器。
        if r.status_code in (403, 429):
            r.raise_for_status()
        if r.status_code != 200 or "text/html" not in r.headers.get("content-type", "").lower():
            return ""
        if r.headers.get("content-encoding", "identity").lower() != "identity":
            return ""
        data = bytearray()
        for chunk in r.iter_raw():
            if time.monotonic() > deadline or len(data) + len(chunk) > 2_000_000:
                return ""
            data.extend(chunk)
        return data.decode("utf-8", "replace")


def lookup_profile(cand):
    """只接受原挂牌中发现的同站具名主页及唯一同名结构化名片。"""
    try:
        site = _site(cand.get("listing_url") or "")
        url = _profile_url(cand.get("profile_url") or "", site)
        agent = cand.get("agent")
        if not url or site != cand.get("source") or not named_agent(agent):
            return {}
        if not same_agent(agent, cand.get("profile_agent")) or (cand.get("phone") and cand.get("email")):
            return {}
        parser = _People()
        parser.feed(_read_public_profile(url))
        people = [p for p in parser.people if same_agent(p.get("name"), agent)]
        if len(people) != 1:
            return {}
        person = people[0]
        company = person.get("worksFor") or {}
        if isinstance(company, dict):
            company = company.get("name")
        if company and not isinstance(company, str):
            return {}
        name = person["name"] + (f"（{company}）" if company else "")
        if not same_agent(agent, name) or not same_agent(cand["profile_agent"], name):
            return {}
        result = {"source": site, "listing_url": url, "agent": name,
                  "phone": person.get("telephone"), "email": person.get("email")}
        sanitize_contact(result)
        return result if result["phone"] or result["email"] else {}
    except httpx.HTTPStatusError as exc:
        response = exc.response
        return {"blocked": True, "http_status": response.status_code,
                "retry_after": response.headers.get("retry-after"), "status": "fail"}
    except (httpx.HTTPError, OSError, ValueError, TypeError):
        return {}
