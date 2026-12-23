"""CIMLS 公开办公出租。列表仅定位挂牌，面积和报价取同一详情标题。"""
import re
import time
from html import unescape
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import httpx

from .. import browser, proxy_runtime
from ..addrutil import CITY_STATE_ZIP, matches_location
from ..feed_sites import LABELS
from ..lease_policy import office_use
from ..terms_quality import monthly_price
from . import listing_access
from .contact_quality import personal_name
from .crexi import _plausible_rate

DETAIL_IS_PRICE_SOURCE = True
SEQUENTIAL_PAGES = True
_BASE = "https://www.cimls.com"
_DETAIL = re.compile(r"/lease-listing/(\d{1,12})/office-[A-Za-z0-9_-]+/?")
_OTHER_USE = re.compile(
    r"\b(?:(?:medical|dental|healthcare|veterinary)(?:\s+(?:office|suite|clinic|space|use|practice)s?)?"
    r"|clinics?|co[- ]?working|shared (?:office|desk)s?|virtual offices?|hot desks?|open workspace"
    r"|mixed[- ]use|(?:retail|industrial|warehouse|restaurant|flex)(?:\s+(?:space|suite|unit)s?)?"
    r"\s*(?:for lease|available|[/&]\s*office|and office|or office)"
    r"|office(?:\s+space)?\s*(?:[/&]|and |or )\s*(?:retail|industrial|warehouse|restaurant|flex))\b", re.I)


def _text(value):
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", value)).split())


def _visible_field(fragment):
    """仅允许卡片原文中的简单排版标签。隐藏、脚本、输入框和嵌套链接不供补录。"""
    plain = re.sub(r"</?(?:span|strong|em|b|i)>|<br\s*/?>", " ", fragment, flags=re.I)
    if "<" in plain or ">" in plain:
        return ""
    return " ".join(unescape(plain).split())


def _offer_visible(url, text):
    # 补录只收集当前卡片证据，不能让补录故障中断其他卡片或改变本页完成状态。
    try:
        from ..card_rescue import offer_text
        offer_text(url, text)
    except Exception:
        return


def _offer_incomplete(path, block, city, state):
    titles = re.findall(r'<div class="listing-title">(.*?)</div>', block, re.S)
    descriptions = re.findall(r'<div class="listing-description">(.*?)</div>', block, re.S)
    if len(titles) != 1 or len(descriptions) > 1:
        return
    title = _visible_field(titles[0])
    description = _visible_field(descriptions[0]) if descriptions else ""
    if not title or (descriptions and not description):
        return
    text = "\n".join(filter(None, (title, description)))
    if (not re.match(r"^Office\s*[-–—|:]", title, re.I) or not _use("Office", text)[1]
            or re.search(r"\b(?:expired|withdrawn|sold|leased|for sale|no longer available)\b", text, re.I)
            or (CITY_STATE_ZIP.search(title) and not matches_location(title, city, state))):
        return
    _offer_visible(_BASE + path, text)


def _use(label, description):
    """仅使用当前挂牌类型和用途短语，不把其他卡片或页脚中的词带入。"""
    if office_use(label) != "office" or label.casefold() != "office":
        return label, False
    conflict = _OTHER_USE.search(description)
    return (conflict[0], False) if conflict else (label, True)


def _public_get(source, url, *, search=False):
    """仅供构造好的官网链接使用。仅搜索表单可跳一次同站城市页，不传登录态。"""
    name = LABELS[source]
    end = time.monotonic() + 20
    try:
        for hop in range(2):
            if browser.stop_requested():
                return "", listing_access.failure(f"{name} 已取消", cancelled=True)
            with httpx.stream("GET", url, timeout=10, follow_redirects=False, trust_env=False,
                              proxy=proxy_runtime.url() or None) as response:
                code = response.status_code
                if 300 <= code < 400:
                    dest = urljoin(url, response.headers.get("location", ""))
                    parts = urlsplit(dest)
                    query = parse_qs(parts.query)
                    if (search and not hop and parts.scheme == "https" and parts.netloc == "www.cimls.com"
                            and parts.path.endswith("-commercial-real-estate")
                            and query.get("type") == ["lease"] and query.get("propertytype") == ["3"]):
                        url = dest
                        continue
                    return "", listing_access.failure(f"{name} HTTP {code} 重定向未确认", http_status=code)
                data = bytearray()
                for piece in response.iter_bytes():
                    if browser.stop_requested():
                        return "", listing_access.failure(f"{name} 已取消", cancelled=True)
                    if len(data) + len(piece) > 2_000_000 or time.monotonic() > end:
                        return "", listing_access.failure(f"{name} 读取超限", retryable=True)
                    data.extend(piece)
                html = data.decode(response.encoding or "utf-8", "replace")
                visible = re.sub(r"<(script|style)\b.*?</\1>", "", html, flags=re.I | re.S)
                error = listing_access.check_access(name, code, "", _text(visible[:30000]))
                if error:
                    error.update(http_status=code, retryable=code >= 500)
                    if code == 429 and response.headers.get("retry-after"):
                        error["retry_after"] = response.headers["retry-after"]
                    if search and error.pop("not_found", False):
                        error["status"] = "fail"
                    return "", error
                return html, None
    except (httpx.HTTPError, OSError, ValueError, LookupError) as exc:
        return "", listing_access.failure(f"{name} 读取失败（{type(exc).__name__}）", retryable=True)


def _parse_list(html, city, state, page, limit):
    title = re.search(r"<h2>Search Results - (.*?)</h2>", html, re.S)
    pagers = re.findall(r'<div class="frame-split pagenum-header">.*?</div></div>', html, re.S)
    if (not title or not matches_location(_text(title[1]), city, state)
            or not re.search(r"<title>[^<]+ - Commercial Real Estate for Lease</title>", html)
            or len(pagers) != 2 or any(f'class="page-number">Page {page}</span>' not in p for p in pagers)):
        return listing_access.failure("CIMLS 城市、出租类型或页码未核实", retryable=True)
    last = all('class="page-arrow disabled" >&gt;&gt;' in p for p in pagers)
    if not last and not all(re.search(rf'page={page + 1}(?:&|")[^>]*>&gt;&gt;', p) for p in pagers):
        return listing_access.failure("CIMLS 未核实下一页", retryable=True)
    section = html.partition(pagers[0])[2].partition(pagers[1])[0]
    links = re.findall(r'<a href="([^"]+)"[^>]*>\s*<div class="listing-frame">(.*?)</a>', section, re.S)
    if len(links) != section.count('class="listing-frame"') or (
            not links and not (last and ("homepage." in section or page > 1))):
        return listing_access.failure("CIMLS 搜索结果结构未核实", retryable=True)
    cards, ids, skipped = [], set(), []
    for path, block in links:
        ident = _DETAIL.fullmatch(path)
        if not ident or ident[1] in ids:
            continue
        ids.add(ident[1])
        title = re.search(r'<div class="listing-title">([^<]*?) - (.*?)</div>', block, re.S)
        description = re.search(r'<div class="listing-description">(.*?)</div>', block, re.S)
        use, office = _use(_text(title[1]) if title else "", _text(description[1]) if description else "")
        if title and not office:
            continue
        address = _text(title[2]) if title else ""
        if not re.match(r"^\d+\S*\s+\S+", address) or not CITY_STATE_ZIP.search(address):
            skipped.append(ident[1])
            _offer_incomplete(path, block, city, state)
            continue
        if not matches_location(address, city, state):
            continue
        # 纯 HTML 列表不加载像素。仅在详情缺图时使用本张卡片同编号的原始链接。
        cover = re.search(rf'<img\b[^>]*\bsrc="(/listing/images/cimls-lease-{ident[1]}-thumb-1\.jpg)"', block)
        cards.append(dict(source="cimls", address=address, listing_url=_BASE + path,
                          photo_urls=[_BASE + cover[1]] if cover else [],
                          use_type=use, price="", area="", agent="", phone="", email="",
                          spaces=[], undisclosed=True, price_uncertain=True))
    if links and not ids:
        return listing_access.failure("CIMLS 未识别办公出租链接", retryable=True)
    if limit and len(cards) > limit:
        skipped.extend(c["listing_url"].split("/")[4] for c in cards[limit:])
        cards = cards[:limit]
    return dict(status="pass" if cards else "warn", candidates=cards, page_ids=sorted(ids),
                message=f"CIMLS 第 {page} 页取得 {len(cards)} 条办公出租候选", screenshot="",
                skipped_count=len(skipped), skipped_listing_ids=skipped, empty=not links,
                page_ok=True, filtered=bool(ids and not cards), last_page=last, total_pages=page if last else 0)


def search_candidates(city, state, price_min, price_max, limit=40, tag="search", page=1):
    city, state = city.strip(), state.strip().upper()
    if not city or not re.fullmatch("[A-Z]{2}", state):
        return listing_access.failure("CIMLS 缺少城市或州", bad_city=True)
    params = dict(city=city, state=state, propertytype=3, type="lease")
    if page > 1:
        params["page"] = page
    html, error = _public_get("cimls", _BASE + "/search.php?" + urlencode(params), search=True)
    return error or _parse_list(html, city, state, page, limit)


def _parse_detail(html, ident):
    if re.search(r"no longer available for lease|property listing (?:expired|withdrawn)", html, re.I):
        return dict(gone=True)
    headlines = list(re.finditer(r"<h3>([^<]+?) for (Lease|Sale)([^<]*)</h3>", html, re.I))
    tables = list(re.finditer(r"<h3>Property Info</h3>\s*<table[^>]*>(.*?)</table>", html, re.S))
    if len(headlines) != 1 or headlines[0][2] != "Lease" or len(tables) != 1:
        return listing_access.failure("CIMLS 无法确认办公出租详情", unverified_address=True, retryable=True)
    headline, table = headlines[0], tables[0]
    fields = {}
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table[1], re.S):
        parts = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        if len(parts) == 1:
            parts = re.split(r"<br\s*/?>", parts[0])
        if parts:
            key = _text(parts[0])
            if key in fields:
                return listing_access.failure("CIMLS 详情字段重复", unverified_address=True)
            fields[key] = [_text(p) for p in parts[1:]]
    place = fields.get("Location", [])
    locality = re.fullmatch(r"(.+?) ([A-Z]{2}) (\d{5}(?:-\d{4})?)", place[-1]) if len(place) == 2 else None
    if (not locality or not re.match(r"^\d+\S*\s+\S+", place[0])
            or fields.get("CIMLS#") != [ident] or not fields.get("Type")):
        return listing_access.failure("CIMLS 地址或挂牌编号未核实", unverified_address=True)
    address = f"{place[0]}, {locality[1]}, {locality[2]} {locality[3]}"
    heading = ", ".join(_text(s) for s in re.findall(r"<h2>(.*?)</h2>", html[:headline.start()], re.S))
    if heading.casefold() not in (address.casefold(), address.rsplit(" ", 1)[0].casefold()):
        return listing_access.failure("CIMLS 标题与地址或套间不符", unverified_address=True)
    description = re.search(r"<h3>Property Description</h3>\s*<div[^>]*>(.*?)</div>", html, re.S)
    for label in (_text(headline[1]), " ".join(fields["Type"])):
        use, office = _use(label, _text(description[1]) if description else "")
        if not office:
            return dict(excluded=True, address=address, use_type=use, price="", price_uncertain=True)
    raw = " ".join(fields.get("Price", []))
    size = " ".join(fields.get("Building", []))
    # Building 单独出现时不能证明可租面积；核对标题的 Available 和同一笔报价。
    area, price = "", ""
    if _text(headline[3]) == f"- {raw} - {size} Available" and re.fullmatch(r"[\d,]+ SqFt", size):
        area = size.replace("SqFt", "SF")
        rate = re.fullmatch(r"(\$[\d,.]+) (SqFt/)?(Month|Year)", raw)
        if rate:
            price = rate[1] + ("/SF" if rate[2] else "") + ("/MO" if rate[3] == "Month" else "/YR")
            if not monthly_price(price, area) or (rate[2] and not _plausible_rate(price)):
                price = ""
    names = re.findall(r'<tr class="listing-memberinfo-table"><td[^>]*>([^<]*)<br\s*/?>([^<]*)</td>', html)
    name, company = map(_text, names[0]) if len(names) == 1 else ("", "")
    photos = re.findall(rf'<img src="(/listing/images/cimls-lease-{ident}-lrg-\d+\.jpg)"', html)
    return dict(source="cimls", address=address, use_type=use, price=price, raw_price=raw, area=area,
                price_uncertain=not price, undisclosed=not raw, spaces=[], available_date="",
                listing_updated=" ".join(fields.get("Updated", [])), phone="", email="",
                agent=name if personal_name(name) else "", brokerage=company, contact_hidden=True,
                inquiry_button=f'/listing/contact.php?id={ident}&type=lease' in html,
                contacts=[], contact_verified_card=False, photo_urls=list(dict.fromkeys(_BASE + p for p in photos)))


def fetch_broker_info(listing_url):
    link = re.fullmatch(r"https://(?:www\.)?cimls\.com(/lease-listing/[^?#]+)(?:[?#].*)?", listing_url or "")
    match = link and _DETAIL.fullmatch(link[1])
    if not match:
        return listing_access.failure("CIMLS 链接不是本站办公出租详情", unverified_address=True)
    html, error = _public_get("cimls", _BASE + link[1])
    return error or _parse_detail(html, match[1])


def candidates_from_urls(urls, *, fetch_detail=None):
    return listing_access.manual_details(urls, fetch_detail or fetch_broker_info, client=browser,
        accept=lambda row: bool(row.get("price") and not row.get("excluded")
                                and _use(row.get("use_type") or "", row.get("description") or "")[1]))
