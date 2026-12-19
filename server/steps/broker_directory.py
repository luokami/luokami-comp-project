"""通过经纪公司公开人员页核对具名联系人。不跟随任意链接，不提交表单。"""
from concurrent.futures import Future, TimeoutError
from html.parser import HTMLParser
import re
from threading import Lock
import unicodedata
from urllib.parse import urlsplit

import httpx

from ..addrutil import CITY_STATE_ZIP
from .contact_quality import (_People, _email_ok, _phone_key, _read_public_profile, _site,
                              has_direct_contact, identity, personal_name, sanitize_contact)


# 仅可访问下列固定主机、人员目录及单个路径段。链接和姓名都不是联系方式的证据。
_SITES = {
    "CBRE": ("cbre.com", "/people/"),
    "Newmark": ("nmrk.com", "/people/"),
    "JLL": ("jll.com", "/en-us/people/bio-broker/"),
    "Cushman & Wakefield": ("cushmanwakefield.com", "/en/united-states/people/"),
    "Colliers": ("colliers.com", "/en/experts/"),
    "LevRose": ("levrose.com", "/team"),
    "Kidder Mathews": ("kidder.com", "/professionals/"),
    "HREA": ("healthcarerea.com", "/seasoned-team-gallery"),
    "Voit": ("voitco.com", "/brokers/"),
    "SRS": ("srsre.com", "/people/"),
}
_ALIASES = {
    "cbre": "CBRE", "cbre inc": "CBRE", "cbre group": "CBRE",
    "newmark": "Newmark", "newmark knight frank": "Newmark",
    "jll": "JLL", "jones lang lasalle": "JLL", "jones lang lasalle americas": "JLL",
    "cushman wakefield": "Cushman & Wakefield", "cushman and wakefield": "Cushman & Wakefield",
    "colliers": "Colliers", "colliers international": "Colliers",
    "kidder mathews": "Kidder Mathews",
    "hrea healthcare real estate advisors": "HREA", "healthcare real estate advisors": "HREA",
    "voit real estate services": "Voit", "voit real estate services inc": "Voit",
    "srs real estate partners": "SRS", "srs national net lease group": "SRS",
    "srs real estate partners newport beach": "SRS",
    "levrose real estate": "LevRose", "levrose commercial real estate": "LevRose", "levrose": "LevRose",
}
# 已核对的分支标签；不能把任意 "公司 - 后缀" 都当成同一家公司。
_BRANCHES = {
    ("Colliers", "birmingham alabama"): "AL",
    ("Colliers", "boise idaho"): "ID",
    ("Colliers", "nampa idaho"): "ID",
    ("Colliers", "los angeles downtown california"): "CA",
    ("Colliers", "los angels glendale california"): "CA",
    ("Colliers", "los angeles glendale california"): "CA",
    ("Newmark", "los angeles downtown"): "CA",
    ("Cushman & Wakefield", "west los angeles california"): "CA",
}
# EGS 是独立运营的联盟成员，不继承总部邮箱域名。
# https://www.egsinc.com/our-firm/
_AFFILIATES = {
    "cushman wakefield egs commercial real estate": "EGS Commercial Real Estate",
    "cushman wakefield egs commercial": "EGS Commercial Real Estate",
    "egs commercial real estate": "EGS Commercial Real Estate",
    "egs commercial": "EGS Commercial Real Estate",
}
_CREDENTIALS = re.compile(r"(?i)(?:[, ]+\s*(?:SIOR|CCIM|CPM|MBA|MAI|LEED AP))+$")
_CA_TEAMS = {
    "hl commercial real estate": "https://hlcre.com/our-team/",
    "anderson senn commercial real estate": "https://anderson-senn.com/team/",
}
_STATE_CODES = set("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT "
                   "NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split())


def _name(value):
    return _CREDENTIALS.sub("", re.split(r"[（(]", str(value or ""))[0].strip())


def _key(value):
    return identity(_name(value))[0]


def _company_words(value):
    return " ".join(re.findall(r"[^\W_]+", str(value or "").casefold()))


def company_branch_state(value):
    branch = re.split(r"\s+[-–—|]\s+", str(value or "").strip(), maxsplit=1)
    if len(branch) == 2:
        return _BRANCHES.get((_ALIASES.get(_company_words(branch[0])), _company_words(branch[1])), "")
    return ""


def _company(value, city="", state=""):
    value = str(value or "").strip()
    key = _company_words(value)
    if key in _AFFILIATES:
        return _AFFILIATES[key]
    branch = re.split(r"\s+[-–—|]\s+", value, maxsplit=1)
    if len(branch) == 2:
        firm = _ALIASES.get(_company_words(branch[0]))
        region = _BRANCHES.get((firm, _company_words(branch[1])))
        if region:
            return firm if not state or state.upper() == region else ""
    if city.casefold() == "irvine":
        value = re.sub(r"(?i)\s+-\s+(?:Irvine\s+)?\(?Orange County\)?(?:, California)?$", "", value)
    if re.search("[（(]", value):
        if not city or not re.search(rf"(?i)[（(]{re.escape(city)}[）)]$", value):
            return ""
        value = re.split("[（(]", value)[0].strip()
    # Crexi 有时同时列出办公室和总部，例如 "Newmark - Phoenix, Newmark"。
    if city:
        value = re.sub(rf"(?i)\s+(?:-\s*)?{re.escape(city)}(?=,|$)", "", value)
    key = _company_words(value)
    if key in _ALIASES:
        return _ALIASES[key]
    parts = [_ALIASES.get(_company_words(s)) for s in value.split(",")]
    return parts[0] if parts and len(set(parts)) == 1 else ""


def same_company(first, second, city="", state=""):
    if state and any(company_branch_state(value) not in ("", state.upper()) for value in (first, second)):
        return False
    return (_company(first, city, state) or _company_words(first)).casefold() == (
        _company(second, city, state) or _company_words(second)).casefold()


def extract_brokerage(text, agent, source):
    """只认联系人所属名片上相邻、已知的公司，不在整页搜索公司名。"""
    lines = [s.strip() for s in (text or "").splitlines() if s.strip()]
    name = _key(agent)
    firms = set()
    for i, line in enumerate(lines):
        if not name or not line.casefold().startswith(_name(agent).casefold()):
            continue
        firm = ""
        if source == "loopnet" and _key(line.split(",", 1)[0]) == _key(_name(agent).split(",", 1)[0]):
            j = i - 1 if i and lines[i - 1] == "Power Broker" else i
            if j >= 2 and lines[j - 2] in ("Leasing Team", "Leasing Agent"):
                firm = lines[j - 1]
        elif _key(line) == name and i + 2 < len(lines):
            if (source == "cityfeet" and (_phone_key(lines[i + 1]) or lines[i + 1] == "Call")
                    and lines[i + 3:i + 4] == ["First Name"]):
                firm = lines[i + 2]
            elif source in ("commercialcafe", "commercialsearch") and lines[i + 2] == "Contact Broker":
                firm = lines[i + 1]
        if firm:
            firms.add(firm)
    return firms.pop() if len(firms) == 1 else ""


def _official_url(value):
    """返回已核对主机、路径的原始 HTTPS 链接和公司。拒绝凭据、端口和编码路径。"""
    if not isinstance(value, str) or not value or re.search(r"[\s\\%?#@]", value):
        return "", ""
    try:
        u = urlsplit(value)
    except ValueError:
        return "", ""
    for firm, (host, prefix) in _SITES.items():
        if u.scheme != "https" or u.netloc.lower() not in (host, "www." + host):
            continue
        suffix = "" if firm in ("LevRose", "HREA") else r"[a-z0-9]+(?:[.-][a-z0-9]+){1,8}"
        if len(u.path) < 180 and re.fullmatch(re.escape(prefix) + suffix + r"/?", u.path, re.I):
            return firm, value
    return "", ""


def extract_broker_url(page, agent, listing_url):
    """仅采信原挂牌页面中链接文字与当前姓名相同的唯一官网人员链接。"""
    try:
        site = _site(listing_url)
        if not site or _site(page.url) != site or not _key(agent):
            return ""
        if urlsplit(page.url).path.rstrip("/") != urlsplit(listing_url).path.rstrip("/"):
            return ""
        links = page.evaluate("""() => [...document.querySelectorAll('a[href]')]
            .filter(a => a.getClientRects().length && a.innerText.trim() &&
                !a.closest('footer,nav,[hidden],[aria-hidden=true],[class*=similar],[class*=related]'))
            .slice(0,400).map(a => [a.innerText.trim(), a.href])""")
        urls = {_official_url(url)[1] for text, url in links if _key(text) == _key(agent)} - {""}
        return urls.pop() if len(urls) == 1 else ""
    except Exception:
        return ""


class BrokerCache:
    """单次任务内按官网 URL 合并并发请求，失败结果也复用。"""
    def __init__(self, limit=64):
        self._lock = Lock()
        self._pages = {}
        self._members = {}
        self._paid = {}
        self.limit = limit

    def members(self, key, read, *, paid=False):
        """只共享原始检索结果，姓名、电话和公司必须逐条重新核对。"""
        with self._lock:
            # 已经提交过的付费请求须在整批内保留，包括失败或超时的请求。
            entries = self._paid if paid else self._members
            future = entries.get(key)
            first = future is None
            if first:
                if not paid and len(entries) >= self.limit:
                    self._members = entries = {k: f for k, f in entries.items() if not f.done()}
                future = entries[key] = Future()
        if first:
            try:
                result = read()
            except Exception:
                result = {"status": "unavailable"}
            future.set_result(result)
        return future.result()

    def discard_unavailable(self):
        """仅清理本批失败的免费读取，保留付费请求、有效结果和在途请求。"""
        with self._lock:
            for key, future in list(self._members.items()):
                if future.done() and isinstance(result := future.result(), dict) and result.get("status") == "unavailable":
                    del self._members[key]
            for url, future in list(self._pages.items()):
                if future.done() and not future.result():
                    del self._pages[url]

    def read(self, url):
        if url not in _CA_TEAMS.values() and not _official_url(url)[0]:
            return ""
        with self._lock:
            future = self._pages.get(url)
            first = future is None
            if first:
                if len(self._pages) >= self.limit:
                    return ""
                future = self._pages[url] = Future()
        if first:
            result = ""
            try:
                result = _read_public_profile(url)
            except (httpx.HTTPError, OSError, ValueError):
                pass
            finally:
                future.set_result(result)
        try:
            return future.result(timeout=8)
        except TimeoutError:
            return ""


class _PublicPage(HTMLParser):
    """保留可见文本及其顺序；仅从具名区域采信电话或邮件，排除导航、脚本和隐藏区域。"""
    _VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
             "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.rows, self.hidden = [], []
        self.heading = ""
        self.nonpersonal = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a" and any(t in ("footer", "nav") for t in self.hidden):
            self.nonpersonal.append(a.get("href") or "")
        if (self.hidden or tag in ("script", "style", "template", "footer", "nav", "noscript", "form")
                or "hidden" in a or a.get("aria-hidden") == "true"
                or re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", a.get("style") or "", re.I)):
            if tag not in self._VOID:
                self.hidden.append(tag)
            return
        if tag in ("h1", "h2", "h3", "title"):
            self.heading = tag
            self.rows.append((tag, ""))
        if tag == "a":
            href = a.get("href") or ""
            if href.lower().startswith(("tel:", "mailto:")):
                self.rows.append(("link", href))

    def handle_endtag(self, tag):
        if self.hidden:
            if self.hidden[-1] == tag:
                self.hidden.pop()
        elif self.heading == tag:
            self.heading = ""

    def handle_data(self, data):
        value = " ".join(data.split())
        if self.hidden and any(t in ("footer", "nav") for t in self.hidden):
            self.nonpersonal.append(value)
        if self.hidden or not value:
            return
        if self.heading and self.rows and self.rows[-1][0] == self.heading:
            self.rows[-1] = (self.heading, (self.rows[-1][1] + " " + value).strip())
        else:
            self.rows.append(("text", value))


def _region(lines, city, state, *, require_state=False):
    # CBRE 的 Associated Office 和 JLL 的 “Phoenix | United States” 有不同排版。
    for i, s in enumerate(lines):
        line = s.strip()
        match = re.fullmatch(rf"{re.escape(city)},?\s+([a-z]{{2}})(?:\s+\d{{5}}(?:-\d{{4}})?)?"
                             r"(?:\s+United States)?", line, re.I)
        if match:
            return match[1].upper() == state
        if line.casefold() == city.casefold():
            following = lines[i + 1] if i + 1 < len(lines) else ""
            if re.fullmatch(r"[A-Z]{2}(?: \d{5})?", following):
                return following[:2] == state
            if not require_state:
                return True
        if re.fullmatch(rf"{re.escape(city)}\s*\|\s*United States", line, re.I):
            if not require_state:
                return True
    return False


def _explicit_state_at(lines, i):
    value = lines[i]
    match = re.fullmatch(r"[a-z][a-z .’'-]+,?\s+([A-Z]{2})(?:\s+\d{5}(?:-\d{4})?)?"
                         r"(?:\s+United States)?", value, re.I)
    if not match and i + 1 < len(lines) and re.fullmatch(r"[a-z][a-z .’'-]+", value, re.I):
        match = re.fullmatch(r"([A-Z]{2})(?:\s+\d{5}(?:-\d{4})?)?(?:\s+United States)?",
                             lines[i + 1], re.I)
    return match[1].upper() if match and match[1].upper() in _STATE_CODES else ""


def _explicit_states(lines):
    """只聚合每行开始的地址，不能将后一张名片的地址归给前一人。"""
    return {state for i in range(len(lines)) if (state := _explicit_state_at(lines, i))}


def _email_matches_person(email, name):
    """仅校验已公开地址的署名，不能仅因同名、同姓或同公司就认领。"""
    def letters(value):
        return re.sub("[^a-z]", "", unicodedata.normalize("NFKD", value.casefold()))

    words = _name(name).split()
    if len(words) < 2:
        return False
    first, last = letters(words[0]), letters(words[-1])
    if not first or not last:
        return False
    local = letters(email.partition("@")[0])
    return local in {first + last, first[0] + last, first + last[0], last + first,
                     letters(_name(name)), first + "".join(letters(w)[:1] for w in words[1:-1]) + last}


def _channels(lines, domain, name):
    phones, emails = {}, set()
    for item in lines:
        value = re.sub(r"^(?:Phone|Direct|Mobile|Email|P|E)[:\s]+\s*", "", item, flags=re.I)
        row = {"phone": value, "email": value}
        sanitize_contact(row)
        email = row["email"].casefold()
        if row["phone"]:
            phones[_phone_key(row["phone"])] = row["phone"]
        if email.endswith("@" + domain) and has_direct_contact(name, "", email):
            # 人员区也可能列出助理或同组成员，不能只靠公司域名认领。
            if not _email_matches_person(email, name):
                return {}
            emails.add(email)
    if len(emails) > 1:
        return {}
    phone = next(iter(phones.values())) if len(phones) == 1 else ""
    return {"phone": phone, "email": next(iter(emails), "")} if phone or emails else {}


def _personal_numbers(lines):
    """跨城市时只用明确标记的直线或手机，不能把 Office 电话作为个人锚点。"""
    numbers = set()
    for i, value in enumerate(lines):
        match = re.fullmatch(r"(?:Direct|Mobile|Cell|Personal)(?: phone)?\s*:?\s*(.*)", value, re.I)
        if match:
            values = [match[1]] if match[1] else lines[i + 1:i + 3]
            for candidate in values:
                key = _phone_key(candidate.removeprefix("tel:"))
                if key:
                    numbers.add(key)
                elif candidate:
                    break
    return numbers


def _text_phone(value):
    value = re.sub(r"^(?:Phone|Direct|Mobile|Cell|Personal|Office|Switchboard|Main(?: line| number| phone)?|Fax)"
                   r"(?: phone)?[:\s]+", "", value, flags=re.I)
    return _phone_key(re.sub(r"(?i)^tel:", "", value))


def _shared_or_office_phone(page, name, city, number):
    if any(_text_phone(value) == number for value in page.nonpersonal):
        return True
    other_person = False
    for i, (_, value) in enumerate(page.rows):
        if (re.fullmatch(r"[^\W\d_]+(?:[ .’'-]+[^\W\d_]+)+", value)
                and _key(value) not in (_key(name), _key(city)) and personal_name(value)
                and not _explicit_state_at([v for _, v in page.rows[i:i + 2]], 0)):
            other_person = True
        if other_person and _text_phone(value) == number:
            return True
        if re.match(r"^(?:Office|Switchboard|Main(?: line| number| phone)?|Fax)\b", value, re.I):
            values = [value] if _text_phone(value) else [v for _, v in page.rows[i + 1:i + 3]]
            if any(_text_phone(v) == number for v in values):
                return True
    return False


def _visible_person_conflict(page, name, city, state, number, email):
    """结构化名片不能覆盖同一人的可见电话、州或邮箱冲突。"""
    heads = [i for i, (tag, value) in enumerate(page.rows) if tag == "h1" and _key(value) == _key(name)]
    if not heads:
        return False
    block = []
    rows = page.rows[heads[0] + 1:heads[0] + 38]
    for i, (tag, value) in enumerate(rows):
        if (tag == "h1" or re.match(r"(?i)^(?:about|bio(?:graphy)?|related|other (?:people|contacts)|"
                                   r"(?:executive )?assistant|(?:our |my )?team|colleagues)\b", value)
                or re.fullmatch(r"[^\W\d_]+(?:[ .’'-]+[^\W\d_]+)+", value)
                and _key(value) not in (_key(name), _key(city)) and personal_name(value)
                and not _explicit_state_at([v for _, v in rows[i:i + 2]], 0)):
            break
        block.append(value)
    if _personal_numbers(block) - {number}:
        return True
    if _explicit_states(block) - {state}:
        return True
    for value in block:
        address = re.sub(r"(?i)^(?:mailto:|email[:\s]+)", "", value).strip()
        if _email_ok(address) and address.casefold() != email.casefold():
            return True
    return False


def _cushman_mobile(rows, heads, person, city, state):
    """同名页首名片与下方履历共用 H1 时，要求 JSON-LD 的办公号码也匹配名片。"""
    start = heads[0] + 1
    end = heads[1] if len(heads) == 2 else start + 30
    if len(heads) == 2:
        # 第二段应是履历而非另一张同名名片。
        for _, value in rows[end + 1:end + 14]:
            if value.casefold() == "about":
                break
            if value in ("Office:", "Mobile:", "Local Office:") or value.startswith(("tel:", "mailto:")):
                return ""
    block = [v for _, v in rows[start:end]]
    if "Local Office:" not in block or "Download VCard" not in block:
        return ""
    block = block[block.index("Local Office:") + 1:block.index("Download VCard")]
    if not _region(block, city, state) or block.count("Office:") != 1 or block.count("Mobile:") != 1:
        return ""
    office, mobile = block.index("Office:"), block.index("Mobile:")
    if (office >= mobile or not _phone_key(str(person.get("telephone") or ""))
            or any("assistant" in s.casefold() for s in block)):
        return ""

    def number(values):
        # 不跨标签查找，且 tel: 和可见号码同时存在时必须一致。
        numbers = {}
        for value in values:
            phone = value.removeprefix("tel:")
            key = _phone_key(phone)
            if not key:
                return ""
            numbers[key] = phone
        return next(iter(numbers.values())) if len(numbers) == 1 else ""

    if _phone_key(number(block[office + 1:mobile])) != _phone_key(person["telephone"]):
        return ""
    return number(block[mobile + 1:])


def _kidder_card(rows, head, person, name, city, state):
    """官网人员页按 T（直线）、C（手机）、邮件排列，须与同一 Person 及办公室地址相符。"""
    regions = {f"{city}, {state}".casefold()}
    if city.casefold() == "irvine" and state == "CA":
        regions.add("orange county, ca")  # 下方名片仍需明确写出 Irvine, CA
    if not head or rows[head - 1][1].casefold() not in regions:
        return {}
    panel = [value for _, value in rows[head + 1:head + 21]]
    if "Contact" not in panel[:3]:
        return {}
    panel = panel[panel.index("Contact") + 1:]
    numbers = {}
    while panel and panel[0] in ("T", "C"):
        if len(panel) < 3 or panel[0] in numbers or not panel[1].startswith("tel:"):
            return {}
        label, link, visible = panel[:3]
        if not _phone_key(visible) or _phone_key(link[4:]) != _phone_key(visible):
            return {}
        numbers[label] = visible
        panel = panel[3:]
    if (len(panel) < 3 or not panel[0].startswith("mailto:") or
            not _region(panel[2:6], city, state)):
        return {}
    email = panel[1].lower()
    if (email != panel[0][7:].lower() or email != str(person.get("email") or "").lower()
            or not email.endswith("@kidder.com") or not _email_matches_person(email, name)
            or not numbers.get("T") or _phone_key(numbers["T"]) != _phone_key(str(person.get("telephone") or ""))):
        return {}
    return _channels([numbers.get("C") or numbers["T"], email], "kidder.com", name)


def _profile_parts(name):
    return re.findall("[a-z0-9]+", unicodedata.normalize("NFKD", name).encode(
        "ascii", "ignore").decode().lower().replace("'", ""))


def _parse_page(html, firm, name, city, state, profile_url="", *, require_region=False, phone=""):
    anchor = _phone_key(phone)
    domain = _SITES[firm][0]
    page = _PublicPage()
    page.feed(html)
    rows = page.rows
    if firm == "HREA":
        # 团队页按姓名、职务、电话、邮件、州执照排列，不能跨名片取邮箱。
        matches = [i for i, (k, v) in enumerate(rows) if k == "text" and _key(v) == _key(name)]
        if len(matches) != 1 or not any(k == "title" and "Healthcare Real Estate Advisors" in v
                                        for k, v in rows):
            return {}
        i = matches[0]
        values = [v for _, v in rows[i+1:i+6]]
        if (len(values) != 5 or not re.fullmatch(r"(?i)(?:managing )?director|principal|partner", values[0])
                or not _phone_key(values[1]) or values[2].lower() != "mailto:" + values[3].lower()
                or not re.match(rf"^{re.escape(state)} (?:Broker )?License #", values[4])):
            return {}
        verified = _channels([values[3]], domain, name)
        if verified:
            verified["check_phone"] = values[1]
        return verified
    if firm == "LevRose":
        # 该区域团队目录按姓名、直线、邮箱、Bio 排列；绝不跨到下一张名片。
        if require_region:  # 团队共用页不能证明个人所在城市。
            return {}
        matches = [i for i, (_, s) in enumerate(rows) if _key(s) == _key(name)]
        if (len(matches) != 1 or state != "AZ" or city.casefold() not in ("phoenix", "scottsdale")
                or not any(k == "title" and "Arizona" in v for k, v in rows)):
            return {}
        card = []
        for _, value in rows[matches[0] + 1:matches[0] + 7]:
            if value.lower() == "bio":
                return _channels(card, domain, name)
            if not (value.startswith(("tel:", "mailto:")) or _phone_key(value) or "@" in value):
                break
            card.append(value)
        return {}

    heads = [i for i, (k, _) in enumerate(rows) if k == "h1"]
    if (len(heads) > (2 if firm == "Cushman & Wakefield" else 1)
            or any(_key(rows[i][1]) != _key(name) for i in heads)):
        return {}
    data = _People()
    data.feed(html)
    if firm == "Kidder Mathews" and (not heads or not data.people):
        return {}
    if data.people:
        if len(data.people) != 1 or _key(data.people[0].get("name")) != _key(name):
            return {}
        person = data.people[0]
        employer = person.get("worksFor")
        if isinstance(employer, dict):
            employer_url = employer.get("@id")
            if employer_url and urlsplit(employer_url).netloc.lower() not in (domain, "www." + domain):
                return {}
            employer = employer.get("name")
        if employer and _company(employer, city, state) != firm:
            return {}
        location = person.get("address") or person.get("workLocation") or {}
        if isinstance(location, dict):
            location = location.get("address", location)
        if require_region and (not isinstance(location, dict) or not location.get("addressLocality")
                               or not location.get("addressRegion")):
            return {}
        office_city = city
        different_city = False
        if isinstance(location, dict):
            office_city = str(location.get("addressLocality") or city).strip()
            different_city = office_city.casefold() != city.casefold()
            if (str(location.get("addressRegion") or state).upper() != state
                    or different_city and (state not in _STATE_CODES or not location.get("addressRegion") or not anchor)):
                return {}
        def verified(channels):
            if different_city:
                expected = anchor
                organization = person.get("worksFor") or {}
                main = organization.get("telephone") if isinstance(organization, dict) else ""
                if (not channels or expected != _phone_key(channels.get("phone") or "")
                        or expected == _phone_key(str(main or ""))
                        or _shared_or_office_phone(page, name, office_city, expected)
                        or _visible_person_conflict(page, name, office_city, state, expected,
                                                    str(person.get("email") or ""))):
                    return {}
            return channels
        if firm == "Kidder Mathews":
            company, canonical = _official_url(person.get("url"))
            parts = _profile_parts(name)
            if not employer or company != firm or len(parts) < 2 or not isinstance(location, dict):
                return {}
            expected = f"https://kidder.com/professionals/{parts[-1]}-{parts[0]}"
            if canonical.rstrip("/") != expected or (profile_url and profile_url.rstrip("/") != expected):
                return {}
            return verified(_kidder_card(rows, heads[0], person, name, office_city, state))
        if isinstance(location, dict) and location.get("addressLocality"):
            phone = str(person.get("telephone") or "")
            if firm == "Cushman & Wakefield" and heads:
                mobile = _cushman_mobile(rows, heads, person, office_city, state)
                if len(heads) == 2 and not mobile:
                    return {}
                phone = mobile or phone
            return verified(_channels([phone, str(person.get("email") or "")], domain, name))

    if len(heads) != 1:
        return {}
    block = rows[heads[0] + 1:heads[0] + 37]
    local, channels = [], []
    contact_end = False
    for offset, (tag, value) in enumerate(block):
        if re.match(r"(?i)^(?:related|other (?:people|contacts)|meet (?:the|our) team|"
                    r"(?:executive )?assistant|(?:our |my )?team\b|our people|colleagues|similar|"
                    r"about(?: me)?$|bio(?:graphy)?$)", value):
            break
        if re.search(r"(?i)\b(?:professional experience|office|switchboard|main (?:line|number|phone)|"
                     r"reception|location$|get directions|front desk|fax|headquarters)\b", value):
            contact_end = True
        if len(value) > 140 or _key(value) == _key(name):
            break
        if tag in ("h2", "h3") and not contact_end and not re.search(
                r"(?i)\b(?:associate|vice|president|director|partner|chairman|advisor|broker|contact|manager)\b", value):
            break
        # 普通 div/span 也可能开启另一位经纪人的名片，不能依赖标题标签分隔。
        if (not contact_end and _key(value) != _key(city)
                and not _explicit_state_at([v for _, v in block[offset:offset + 2]], 0)
                and re.fullmatch(r"[^\W\d_][^\W\d_.'’-]*(?:[. '’-]+[^\W\d_]+){1,5}\.?", value)
                and not re.search(r"(?i)\b(?:president|director|partner|chairman|advisor|broker|contact|"
                                  r"manager|associate|leasing|representation|logistics|license|"
                                  r"united states|real estate|investment|specialist)\b", value)):
            break
        local.append(value)
        if not contact_end:
            channels.append(value)
    found = _channels(channels, domain, name)
    if not _region(local, city, state, require_state=require_region):
        expected = anchor
        regions = _explicit_states(local)
        outside = [v for _, v in rows[:heads[0] + 1] + rows[heads[0] + 1 + len(local):]]
        if (not expected or not found or expected != _phone_key(found.get("phone") or "")
                or expected not in _personal_numbers(channels)
                or not regions or set(regions) != {state}
                or any(_text_phone(v) == expected for v in outside)
                or _shared_or_office_phone(page, name, city, expected)):
            return {}
    return found


def phone_conflict(cand, found):
    current = _phone_key(str(cand.get("phone") or ""))
    other = _phone_key(str((found or {}).get("check_phone") or (found or {}).get("phone") or ""))
    return bool(current and other and current != other)


def _licensed_team(html, url, name, license_no):
    """加州团队名录须精确匹配挂牌姓名和执照，拒绝页首总机和多人共号。"""
    page = _PublicPage()
    page.feed(html)
    values = [v for _, v in page.rows]
    indexes = [i for i, v in enumerate(values) if _key(v) == _key(name)]
    if len(indexes) != 1:
        return {}
    pos = indexes[0]
    if url == _CA_TEAMS["hl commercial real estate"]:
        # 手机的链接与可见文字必须一致；不把 Office 的碎片号码拼在一起。
        if "View Profile" not in values[pos:pos+20]:
            return {}
        end = values.index("View Profile", pos)
        block = values[pos+1:end]
        if (len(block) < 5 or block[1] != "DRE #: " + license_no or block.count("Mobile") != 1
                or sum("DRE" in v.upper() for v in block) != 1
                or any(k in ("h1", "h2", "h3") for k, _ in page.rows[pos+1:end])):
            return {}
        i = block.index("Mobile")
        if any(not re.fullmatch(r"Office|(?:tel:)?[()+0-9 .-]+", v) for v in block[2:i]):
            return {}
        if i + 3 >= len(block) or not block[i+1].startswith("tel:") or block[i+3] != "Email":
            return {}
        phone = block[i+2]
        if _phone_key(block[i+1][4:]) != _phone_key(phone):
            return {}
        start = pos
    else:
        if not pos or not re.fullmatch(r"DRE\s*#\s*" + license_no, values[pos-1], re.I):
            return {}
        start = pos - 1
        end = next((i for i in range(pos + 1, len(values))
                    if re.match(r"DRE\s*#|^Contact Us$", values[i], re.I) or
                    page.rows[i][0] in ("h1", "h2", "h3") or
                    re.fullmatch(r"[A-Z][a-z'-]+(?: [A-Z][a-z'-]+){1,4}", values[i])), len(values))
        block = values[pos+1:end]
        numbers = {v.removeprefix("tel:") for i, v in enumerate(block)
                   if i and block[i-1].casefold() == "phone:" and _phone_key(v.removeprefix("tel:"))}
        if len(numbers) != 1:
            return {}
        phone = numbers.pop()
    key = _phone_key(phone)
    if not key or any(_phone_key(v.removeprefix("tel:")) == key for v in values[:start] + values[end:]):
        return {}
    return {"phone": phone, "email": ""}


def lookup_broker(cand, *, cache=None, require_region=False):
    """一次公开 GET。由公司及姓名找到人员页，再按页面实名、所在地和公司域名复核。"""
    try:
        agent = cand.get("agent") or ""
        name = _name(agent)
        if not personal_name(name) or (cand.get("phone") and cand.get("email")):
            return {}
        location = CITY_STATE_ZIP.search(cand.get("address") or "")
        city = (location[1] if location else cand.get("city") or "").strip()
        state = (location[2] if location else cand.get("state") or "").strip().upper()
        if (not city or not re.fullmatch("[A-Z]{2}", state)
                or (cand.get("state") and cand["state"].strip().upper() != state)
                or (cand.get("city") and cand["city"].strip().casefold() != city.casefold())):
            return {}
        named_link = cand.get("broker_url") or ""
        linked, url = _official_url(named_link or cand.get("profile_url"))
        if named_link and not linked:
            return {}
        companies = [s for s in (cand.get("brokerage"), cand.get("company")) if s]
        company = re.search(r"[（(](.*)[）)]\s*$", agent)
        if company:
            companies.append(company[1])
        labels = {identity(v)[0] for v in companies}
        if len(labels) == 1 and not linked and state == "CA" and not cand.get("phone"):
            label = next(iter(labels))
            if label.startswith("lee associates"):
                from . import lee_associates
                return lee_associates.lookup(cand, cache or BrokerCache())
            if label in _CA_TEAMS:
                number = re.sub(r"^CA\s+", "", str(cand.get("broker_license") or "").strip())
                if not re.fullmatch(r"[0-9]{8}", number):
                    return {}
                url = _CA_TEAMS[label]
                found = _licensed_team((cache or BrokerCache()).read(url), url, name, number)
                if found:
                    return dict(found, agent=agent, source=urlsplit(url).hostname, listing_url=url)
                return {}
        firms = {_company(value, city, state) for value in companies}
        if linked:
            firms.add(linked)
        if cand.get("source") == "cbre" and _site(cand.get("listing_url", "")) == "cbre":
            firms.add("CBRE")
        if len(firms) != 1 or (firm := firms.pop()) not in _SITES:
            return {}
        domain, prefix = _SITES[firm]
        if not url:
            parts = _profile_parts(name)
            if not 2 <= len(parts) <= 6:
                return {}
            slug = ("." if firm == "JLL" else "-").join(parts)
            url = f"https://www.{domain}{prefix}" + ("" if firm in ("LevRose", "HREA") else slug)
            if firm in ("Voit", "SRS"):
                url = f"https://{domain}{prefix}{slug}" + ("/" if firm == "Voit" else "")
            if firm == "Kidder Mathews":
                url = f"https://{domain}{prefix}{parts[-1]}-{parts[0]}/"
        html = (cache or BrokerCache()).read(url)
        if not html:
            return {}
        found = _parse_page(html, firm, name, city, state, profile_url=url,
                            require_region=require_region, phone=str(cand.get("phone") or ""))
        if not found or (cand.get("email") and found["email"] and
                         cand["email"].casefold() != found["email"].casefold()):
            return {}
        return dict(found, agent=agent, source=domain, listing_url=url)
    except (ValueError, TypeError, AttributeError, RecursionError):
        return {}
