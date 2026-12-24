"""仅采集 NAI Northern California 官网公开索引中带城市的出租详情。"""
import json
import re
import time
from collections import deque
from copy import deepcopy
from threading import Lock
from xml.etree import ElementTree

from .. import browser
from ..addrutil import CITY_STATE_ZIP, matches_location
from ..terms_quality import monthly_price
from . import listing_access
from .cimls import _offer_visible, _public_get, _text, _visible_field
from .contact_quality import _phone_key, personal_name, sanitize_contact
from .crexi import _plausible_rate

DETAIL_IS_PRICE_SOURCE = True
PAGE_OK_SIGNAL = True
SEQUENTIAL_PAGES = True
_BASE = "https://nainorcal.com"
_DETAIL = re.compile(r"https://nainorcal\.com/properties/([a-z0-9-]+-lease)/")
_INDEX = (0, ())
_STARTS = deque()
_START_LOCK = Lock()


def _read(url):
    """一次外层调度可能同时需要刷新索引，额外按实际 HTTP 起始时间计数。"""
    while not browser.stop_requested():
        with _START_LOCK:
            now = time.monotonic()
            while _STARTS and _STARTS[0] <= now - 600:
                _STARTS.popleft()
            if len(_STARTS) >= 36:
                return "", listing_access.failure("NAI NorCal 读取频率已达上限，待重试", retryable=True,
                                                  retry_after=str(int(_STARTS[0] + 600 - now) + 1))
            remaining = _STARTS[-1] + 5 - now if _STARTS else 0
            if remaining <= 0:
                _STARTS.append(now)
                break
        time.sleep(min(.2, remaining))
    else:
        return "", listing_access.failure("NAI NorCal 已取消", cancelled=True)
    return _public_get("nai", url)


def _locations():
    """官网页面索引短时复用，仅缓存已验证链接，不缓存失败、用户数据或会话。"""
    global _INDEX
    expires, urls = _INDEX
    if expires > time.monotonic():
        return urls, None
    xml, error = _read(_BASE + "/page-sitemap.xml")
    if error:
        return (), {**error, "not_found": False, "status": "fail"}
    try:
        root = ElementTree.fromstring(xml)
        links = [e.text or "" for e in root.findall("{*}url/{*}loc")]
    except ElementTree.ParseError:
        links = []
    urls = tuple(dict.fromkeys(u for u in links if _DETAIL.fullmatch(u)))
    if not urls:
        return (), listing_access.failure("NAI NorCal 未确认官网出租索引", retryable=True)
    _INDEX = time.monotonic() + 180, urls
    return urls, None


def _contacts(html):
    contacts = []
    brokers = html.partition('<div class="nai-lp-brokers">')[2].partition('<div class="nai-lp-ask"')[0]
    for block in brokers.split('<div class="nai-lp-broker">')[1:]:
        card = block.partition("</div>")[0]
        names = re.findall(r"<b>([^<]+)</b>", card)
        if len(names) != 1 or not personal_name(_text(names[0])):
            continue
        phones = re.findall(r'href="tel:([^"]+)"', card)
        emails = re.findall(r'href="mailto:([^"]+)"', card)
        person = dict(name=_text(names[0]), phone=phones[0] if len(phones) == 1 else "",
                      email=emails[0] if len(emails) == 1 else "")
        sanitize_contact(person)
        # 页脚总机与第一位经纪人电话相同，不能当成个人直线。
        if _phone_key(person["phone"]) == "5102909647":
            person["phone"] = ""
        contacts.append(person)
    best = max(contacts, key=lambda c: (bool(c["phone"]), bool(c["email"])), default={})
    return dict(agent=best.get("name", ""), phone=best.get("phone", ""), email=best.get("email", ""),
                contacts=contacts, contact_verified_card=bool(best.get("email") or best.get("phone")))


def _photos(html, street, address):
    gallery = html.partition('<div class="nai-lp-top">')[2].partition('<p class="nai-lp-kicker">')[0]
    urls = []
    for frame in re.findall(r"<a\b[^>]*>.*?</a>", gallery, re.S):
        if 'data-elementor-lightbox-slideshow="nai-lp"' not in frame:
            continue
        url = re.search(r'href="(https://d33y5rc9xva21v\.cloudfront\.net/[A-Za-z0-9_+=/-]+)"', frame)
        labels = re.findall(r'(?:data-elementor-lightbox-title|alt)="([^"]+)"', frame)
        if not url or not labels:
            continue
        if all(re.sub(r", photo \d+$", "", _text(label), flags=re.I)
               in (street, address, f"{street}, {address}") for label in labels):
            urls.append(url[1])
    return list(dict.fromkeys(urls))


def _parse_detail(html, url):
    def field(pattern):
        found = re.findall(pattern, html, re.S)
        return _text(found[0]) if len(found) == 1 else ""

    if field(r'<link rel="canonical" href="([^"]+)"') != url:
        return listing_access.failure("NAI NorCal 挂牌链接未核实", unverified_address=True)
    tag = field(r'<span class="nai-lp-tag[^"]*">([^<]+)</span>')
    use = field(r"<dt>Property type</dt><dd>([^<]+)</dd>")
    if tag in {"For sale", "Leased", "Sold", "Off market"}:
        return dict(gone=True)
    if tag != "For lease" or not use:
        return listing_access.failure("NAI NorCal 未确认出租用途", retryable=True)
    if not re.fullmatch(r"Office(?: \((?:Office Building|General Office)\))?", use):
        return dict(excluded=True, use_type=use)
    # 地址内的普通换行和强调标签可以直接恢复，不需再次请求详情或调用模型。
    fields = re.findall(r'<p class="nai-lp-addr">(.*?)</p>', html, re.S)
    address = _visible_field(fields[0]) if len(fields) == 1 else ""
    address = re.sub(r"\s+,", ",", address)
    embedded = re.findall(r"window\.NAI_LISTING\s*=\s*(\{.*?\})\s*;", html, re.S)
    try:
        data = json.loads(embedded[0]) if len(embedded) == 1 else {}
    except ValueError:
        data = {}
    if (not isinstance(data, dict) or data.get("type") != "lease"
            or data.get("id") != url.rstrip("/").rsplit("/", 1)[1]):
        return listing_access.failure("NAI NorCal 出租标识或地址不符", unverified_address=True)
    loc = CITY_STATE_ZIP.search(address)
    heading = field(r"<h1>([^<]+)</h1>")
    if not loc or not re.match(r"^\d+\S*\s+\S+", address) or loc[2].upper() != "CA":
        failure = listing_access.failure("NAI NorCal 地址未核实", unverified_address=True)
        # 少数详情把门牌与城市分别放在标题和地址段。只提交可见原文，保留缺址状态。
        if (loc and loc.start() == 0 and loc[2].upper() == "CA" and loc[3]
                and re.match(r"^\d+\S*\s+\S+", heading)
                and data.get("name") == f"{heading}, {loc[1]}"
                and data.get("address", f"{heading}, {address}") == f"{heading}, {address}"):
            failure["_card_locality"] = address
            failure["_card_text"] = "\n".join((heading, address, tag, use))
            failure["_card_detail"] = _verified_fields(html, field, heading, f"{heading}, {address}", use)
        return failure
    street = address[:loc.start()].strip(", ")
    if (data.get("name") != f"{street}, {loc[1]}" or data.get("address", address) != address
            or heading != street):
        return listing_access.failure("NAI NorCal 出租标识或地址不符", unverified_address=True)
    return _verified_fields(html, field, street, address, use)


def _verified_fields(html, field, street, address, use):
    # 官网可租面积位于本挂牌摘要，正文 Building Size 是整栋。只使用两处一致的唯一租金。
    description = field(r'<meta name="description" content="([^"]+)"')
    raw = field(r'<p class="nai-lp-price">([^<]+)</p>')
    terms = re.fullmatch(r"Office space for lease at " + re.escape(address) +
                         r": ([\d,]+ SF), " + re.escape(raw) + r"\. Listed by .+", description)
    rate = re.fullmatch(r"(\$[\d,.]+) SF/(month|year)(?: \((?:MG|NNN|FS|FSG|Gross)\))?", raw, re.I)
    area, price = "", ""
    if terms and rate:
        area = terms[1]
        price = rate[1] + ("/SF/MO" if rate[2].lower() == "month" else "/SF/YR")
        if not monthly_price(price, area) or not _plausible_rate(price):
            price = ""
    building = field(r"<dt>Building Size</dt><dd>([\d,]+) SF</dd>").replace(",", "")
    return dict(source="nai", address=address, price=price, raw_price=raw, area=area, use_type=use,
                available_date="", listing_updated="", price_uncertain=not price, undisclosed=not raw,
                spaces=[], building_sf=int(building) if building.isdigit() else None,
                photo_urls=_photos(html, street, address), brokerage="NAI Northern California", **_contacts(html))


def fetch_broker_info(listing_url):
    url = re.sub(r"[?#].*", "", listing_url or "").rstrip("/") + "/"
    if not _DETAIL.fullmatch(url):
        return listing_access.failure("NAI NorCal 链接不是本站出租详情", unverified_address=True)
    html, error = _read(url)
    return error or _parse_detail(html, url)


def search_candidates(city, state, price_min, price_max, limit=40, tag="search", page=1):
    slug = re.sub("[^a-z0-9]+", "-", city.lower()).strip("-")
    if not slug or not state.strip():
        return listing_access.failure("NAI NorCal 缺少城市或州", bad_city=True)
    if state.strip().upper() != "CA":
        return dict(status="warn", message="NAI NorCal 仅查加州官网索引", empty=True,
                    total_pages=0, candidates=[], screenshot="", page_ok=True, last_page=True)
    urls, error = _locations()
    if error:
        return error
    page = max(1, int(page or 1))
    matching = sorted(u for u in urls if u.endswith(f"-{slug}-lease/"))
    if not matching:
        return dict(status="warn", message=f"NAI NorCal 索引未匹配 {city} 的出租链接",
                    empty=True, index_miss=True, page_ok=True, last_page=True,
                    total_pages=0, candidates=[], screenshot="")
    total_pages = len(matching)
    # 每个调度页核实一个详情，继续翻页由外层统一控制。
    selected = matching[page - 1:page]
    details = {}
    cards = []
    skipped = []
    if selected:
        url = selected[0]
        if browser.stop_requested():
            return listing_access.failure("NAI NorCal 已取消", cancelled=True)
        info = fetch_broker_info(url)
        if info.get("blocked") or info.get("cancelled"):
            return {**info, "candidates": cards}
        if not (info.get("gone") or info.get("not_found") or info.get("excluded")):
            if info.get("status") == "fail" or not info.get("address"):
                skipped.append(url)
                if info.get("_card_text") and matches_location(info.get("_card_locality"), city, state):
                    _offer_visible(url, info["_card_text"])
                    if info.get("_card_detail"):
                        details[url] = info["_card_detail"]
            elif matches_location(info["address"], city, state):
                cards.append(dict(info, listing_url=url, _preloaded_detail=deepcopy(info)))
    return dict(status="pass" if cards else "warn", candidates=cards, total_pages=total_pages, screenshot="",
                page_ok=True, last_page=page >= total_pages,
                message=f"NAI NorCal 索引第 {page} 页取得 {len(cards)} 条办公出租候选",
                empty=not selected, filtered=bool(selected and not cards), page_ids=selected,
                skipped_listing_ids=skipped, skipped_count=len(skipped),
                **({"_rescue_details": details} if details else {}))


def candidates_from_urls(urls, *, fetch_detail=None):
    return listing_access.manual_details(urls, fetch_detail or fetch_broker_info, client=browser,
                                         accept=lambda row: bool(row.get("price")))
