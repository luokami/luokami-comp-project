"""Cushman & Wakefield 美国办公出租。只读公开 HTML，不调用名片接口或联系表单。"""
import json
import re
from html import unescape
from types import SimpleNamespace
from urllib.parse import urljoin

import httpx

from .. import browser, proxy_runtime
from ..addrutil import listing_parts, matches_location
from ..email_enrich import _REGIONS
from ..terms_quality import assess_terms
from . import listing_access, paginate
from .contact_quality import _phone_key, personal_name, sanitize_contact

DETAIL_IS_PRICE_SOURCE = True
_SITE = "Cushman & Wakefield"
_ROOT = "https://www.cushmanwakefield.com"
_US = _ROOT + "/en/united-states/"
_SEARCH = _US + "properties/lease/search/office/"
_STATES = {code: name for name, code in _REGIONS.items()}
_DETAIL = re.compile(re.escape(_US) + r"properties/for-lease/office/([a-z]{2})/"
                     r"([a-z0-9_-]+)/[a-z0-9_-]+/(s\d+[-s]\d+-l)")


def _text(html):
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", html)).split())


def _value(html, tag, attr, key):
    matches = re.findall(rf'<{tag}\b[^>]*\s{attr}="[^"]*(?<![\w-]){key}(?![\w-])[^"]*"[^>]*>'
                         rf'(.*?)</{tag}>', html, re.S)
    return _text(matches[0]) if len(matches) == 1 else ""


def _slug(city):
    return "-".join(city.casefold().replace("-", "_h").replace(".", "_d").split())


def _read(url, *, detail=False):
    if browser.stop_requested():
        return "", listing_access.failure(f"{_SITE} 已停止读取", cancelled=True)
    try:
        response = proxy_runtime.run_connected(lambda: httpx.get(
            url, proxy=proxy_runtime.url() or None, trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(22, connect=8)))
    except (httpx.HTTPError, OSError, ValueError) as exc:
        return "", listing_access.failure(f"{_SITE} 网络读取失败（{type(exc).__name__}）", retryable=True)
    status = response.status_code
    result = SimpleNamespace(status=status, headers=dict(response.headers), url=str(response.url))
    error = listing_access.check_response(_SITE, result)
    if not error:
        # 正常详情的联系表单也含 Captcha，只检查标题和正文开头。
        head = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", response.text)
        error = listing_access.check_access(_SITE, status, "", _text(head)[:600])
    if error:
        if detail and error.get("not_found"):
            return "", {"gone": True, "http_status": status}
        return "", {**error, "http_status": status, "retryable": status >= 500}
    if status != 200 or str(response.url) != url:
        return "", listing_access.failure(f"{_SITE} 页面跳转或响应异常", http_status=status)
    return response.text, None


def _search(html, city, state, page, limit):
    config = re.search(r'<script [^>]*id="propertySearchData"[^>]*>(.*?)</script>', html, re.S)
    filters = json.loads(config[1]).get("preselected") if config else None
    if (not filters or filters.get("types") != ["office"] or filters.get("cities") != [city.lower()]
            or filters.get("states") != [_STATES[state]] or 'data-page-kind="lease"' not in html):
        return listing_access.failure(f"{_SITE} 未能确认办公出租城市和州")
    pager = re.search(r'data-current-page="(\d+)" data-total-pages="(\d+)"', html)
    actual, total = (int(pager[1]), int(pager[2])) if pager else (1, 1)
    span = re.search(r"Results ([\d,]+)-([\d,]+) of ([\d,]+)", html)
    cards = re.findall(r'<a class="cw-search-card js-property-card" href="([^"]+)"[^>]*>(.*?)</a>', html, re.S)
    if not cards and re.search(r"(?i)>\s*(?:no results found|0 results)\s*<", html):
        return listing_access.failure(f"{_SITE} 暂无匹配出租", status="warn", not_found=True)
    if not cards or not span:
        return listing_access.failure(f"{_SITE} 未读到完整列表", retryable=True)
    start, end, count = (int(s.replace(",", "")) for s in span.groups())
    if actual != page:
        return paginate.out_of_range(page, actual)
    if end - start + 1 != len(cards) or end > count or (end == count) != (actual == total):
        return listing_access.failure(f"{_SITE} 卡片数量或分页不完整", retryable=True)
    candidates, ids, skipped = [], [], []
    for href, body in cards:
        url = urljoin(_ROOT, href)
        match = _DETAIL.fullmatch(url)
        key = match[3] if match else f"row-{page}-{len(ids)}"
        if key in ids:
            continue
        ids.append(key)
        meta = _value(body, "p", "class", "cw-search-card__meta")
        if meta == "For Sublease • Office" or "Available in Future" in body:
            continue
        if not match or meta != "For Lease • Office":
            skipped.append(key)
            continue
        if match[1] != state.lower() or match[2] != _slug(city):
            continue
        address = _value(body, "p", "class", "cw-search-card__address")
        suffix = rf"\s+{re.escape(city)},\s+{_STATES[state]} (\d{{5}}(?:-\d{{4}})?) United States$"
        address = re.sub(suffix, rf", {city}, {state} \1", address, flags=re.I)
        if not listing_parts(address) or not matches_location(address, city, state):
            skipped.append(key)
            continue
        raw = _value(body, "p", "class", "cw-search-card__price").removeprefix("Rental Price: ")
        candidates.append(dict(address=address, listing_url=url, use_type="Office", raw_price=raw,
                               building=_value(body, "p", "class", "cw-search-card__title"),
                               price="", price_uncertain=True, undisclosed="$" not in raw,
                               area="", spaces=[], agent="", phone="", email=""))
    if skipped and len(skipped) == len(ids):
        return listing_access.failure(f"{_SITE} 挂牌结构或地址未能确认", retryable=True)
    out = candidates[:limit] if limit else candidates
    return dict(status="pass" if out else "warn", candidates=out, screenshot="", filtered=not out,
                page_ids=[("unresolved:" if key in skipped else "") + key for key in ids],
                total_pages=total, page_ok=True, last_page=page == total,
                skipped_count=len(skipped), skipped_listing_ids=skipped,
                message=f"{_SITE} 第 {page} 页读取 {len(out)} 条办公出租，{len(skipped)} 条信息不完整")


def search_candidates(city, state, price_min, price_max, limit=40, tag="search", page=1):
    """列表没有套间面积，预算只能由后续流程按同一套间的完整月租筛选。"""
    city, state = " ".join(city.split()), state.strip().upper()
    page = max(1, int(page or 1))
    if state not in _STATES or not re.fullmatch(r"[A-Za-z][A-Za-z .-]{0,99}", city):
        return listing_access.failure(f"{_SITE} 不支持此城市或州格式")
    url = _SEARCH + _STATES[state].replace(" ", "-") + "/city-" + _slug(city)
    html, error = _read(url + (f"?page={page}" if page > 1 else ""))
    if error:
        return error
    try:
        return _search(html, city, state, page, limit)
    except (ValueError, TypeError, AttributeError):
        return listing_access.failure(f"{_SITE} 无法解析列表筛选条件", retryable=True)


def _contact(html, people):
    """只核对同一 Person 的姓名、主页和名片电话。重复渲染的名片必须相互一致。"""
    phones = {}
    for body in re.findall(r'<div class="card-body">(.*?)</div>', html, re.S):
        links = re.findall(r'<a href="(/en/united-states/people/[\w-]+)">([^<]+)</a>', body)
        if len(links) != 1:
            continue
        path, name = links[0]
        key = (_ROOT + path, _text(name))
        values = phones.setdefault(key, set())
        for href, label in re.findall(r'<a href="tel:([^"]+)">([^<]+)</a>', body):
            values.update((_phone_key(_text(href)), _phone_key(_text(label))))
    agents = []
    for person in people or ():
        if not isinstance(person, dict) or person.get("@type") != "Person":
            continue
        name, url = _text(person.get("name") or ""), person.get("url") or ""
        if not personal_name(name) or (url, name) not in phones:
            continue
        values = phones[url, name].copy()
        if person.get("telephone"):
            values.add(_phone_key(str(person["telephone"])))
        number = next(iter(values)) if len(values) == 1 else ""
        if number and any(number in nums for key, nums in phones.items() if key != (url, name)):
            number = ""
        agent = dict(agent=name, phone=number, email=person.get("email") or "", profile_url=url)
        sanitize_contact(agent)
        agents.append(agent)
    return max(agents, key=lambda row: bool(row["phone"]), default=dict(agent="", phone="", email=""))


def _space(name, size, raw, service):
    # 单有 "(Annual)" 无法判定每平方英尺还是整套，绝不能直接除以 12。
    rate = raw.removesuffix(" USD")
    if not re.fullmatch(r"\$[\d,.]+\s*/SF/(?:YR|MO)", rate, re.I):
        rate = ""
    row = dict(name=name, size=size, raw_price=raw, rate=rate, service_type=service, use_type="Office")
    row["monthly"] = assess_terms({}, row)["base_monthly"]
    row["price_uncertain"] = not row["monthly"]
    return row


def _spaces(html, street):
    blocks = html.split('<div class="availabilities-container-parent"')[1:]
    if not blocks:
        details = re.search(r'<h2 [^>]*data-is-multilet="False" data-propertytype="Office"[^>]*>.*?'
                            r'<dl>(.*?)</dl>', html, re.S)
        if not details:
            return None
        body = details[1]
        if not re.search(r"<dt>Sublease:</dt>\s*<dd>No</dd>", body) or "Available in Future" in html.split("<dl>")[0]:
            return []
        return [_space(street.partition(", #")[2], _value(body, "dd", "id", "AvailableSpace"),
                       _value(body, "dd", "id", "RentalPrice"), _value(body, "dd", "id", "RateType"))]
    rows = []
    for block in blocks:
        body = block.split('<div class="availabilities-mobile-link">')[0]
        if _value(body, "b", "class", "SubLease") != "No" or "In Future" in body:
            continue
        name = _value(body, "p", "class", "AvailabilityName")
        area = _value(body, "span", "class", "AvailableSpaceValue")
        unit = _value(body, "span", "class", "AvailableSpaceUnit")
        if name and area and unit == "SF":
            rows.append(_space(name, area + " SF", _value(body, "b", "class", "RentalPriceValue"),
                               _value(body, "b", "class", "RateType")))
    return rows


def _detail(html, url):
    listings = [json.loads(data) for data in re.findall(
        r'<script type="application/ld\+json">(.*?)</script>', html, re.S) if "RealEstateListing" in data]
    if len(listings) != 1 or listings[0].get("@type") != "RealEstateListing":
        return listing_access.failure(f"{_SITE} 未读到唯一挂牌", retryable=True)
    offer = listings[0]["About"]
    if (offer.get("url") != url or offer.get("category") != "Office" or offer.get("@type") != "Offer"
            or "<span>For Lease</span>" not in html or "<span>For Sublease</span>" in html):
        return {"gone": True}
    location = offer["availableAtOrFrom"]["address"]
    street, city = _text(location["streetAddress"]), _text(location["addressLocality"])
    state = location["addressRegion"].upper()
    match = _DETAIL.fullmatch(url)
    address = f"{street}, {city}, {state} {location['postalCode']}"
    if (state not in _STATES or match[1] != state.lower() or match[2] != _slug(city)
            or not listing_parts(address) or not matches_location(address, city, state)):
        return {"unverified_address": True}
    rows = _spaces(html, street)
    if rows is None:
        return listing_access.failure(f"{_SITE} 未读到套间明细", retryable=True)
    if not rows:
        return {"gone": True}
    image = unescape(offer.get("image") or "")
    photos = [image] if re.fullmatch(r"https://assets\.cushmanwakefield\.com/-/pmedia/\d+/p/"
                                     r"[\w.-]+\.(?:webp|jpe?g|png)(?:\?rev=[\da-f]+)?", image, re.I) else []
    single = rows[0] if len(rows) == 1 else {}
    return dict(address=address, building=_text(offer.get("name") or ""), spaces=rows, use_type="Office",
                price=single.get("rate", ""), raw_price=single.get("raw_price", ""), area=single.get("size", ""),
                price_uncertain=not single.get("monthly"), undisclosed=not any("$" in r["raw_price"] for r in rows),
                brokerage=_SITE, photo_urls=photos, **_contact(html, offer.get("offeredBy")))


def fetch_broker_info(listing_url):
    if not _DETAIL.fullmatch(listing_url):
        return {"gone": True}
    html, error = _read(listing_url, detail=True)
    if error:
        return error
    try:
        return _detail(html, listing_url)
    except (KeyError, ValueError, TypeError, AttributeError):
        return listing_access.failure(f"{_SITE} 挂牌字段无法核实", retryable=True)


def candidates_from_urls(urls, *, fetch_detail=None):
    return listing_access.manual_details([url.strip() for url in urls or () if url and _DETAIL.fullmatch(url.strip())],
                                         fetch_detail or fetch_broker_info, client=browser,
                                         accept=lambda row: row.get("use_type") == "Office" and row.get("spaces"))
