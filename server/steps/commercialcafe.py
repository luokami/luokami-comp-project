"""步骤1（数据源）：CommercialCafe 出租房源采集（列表页 + 详情页）。

实测结构（Louisville, KY，2026-11）：
  * 列表页 /commercial-real-estate/us/<st>/<city>/?listingType=lease
    （带 for-lease 路径的 /commercial-real-estate/.../for-lease/ 会被 Cloudflare 拦）
  * 首次访问常拿到 "Just a moment..." 挑战页，等 5~15s 会自动放行（cookie 存 profile）
  * 卡片（详情链接 a[href*='/commercial-property/'] 的祖先容器）文案：
        One Oxmoor Place
        101 Bullitt Lane, Oxmoor, Louisville, KY
        Space Type | Office
        For Lease | $26.00/SF/YR
        3 spaces available / 2,933 - 4,836 SF
  * 详情页套间块：
        Suite 107 / Space Type / Office / Lease Rate / $26.00/SF/YR / Total Space / 4,836 SF
  * 经纪人：仅使用当前房源公开的联系人信息，只有询价表单时不填电话或邮箱。
"""
import re
from urllib.parse import parse_qsl, unquote, urlsplit

from .. import loaded_photos, browser, card_capture
from ..addrutil import same_building
from ..terms_quality import is_fee_label, raw_quote, rent_part
from .contact_quality import _phone_key, extract_profile_url
from .listing_phone import ambiguous_contacts, supplement_phone
from .broker_directory import extract_brokerage, extract_broker_url
from .crexi import _plausible_rate
from . import listing_access
from .loopnet import monthly_price

_BASE = "https://www.commercialcafe.com"
DETAIL_IS_PRICE_SOURCE = True
# search_candidates 会上报 page_ok（请求页码是否等于页面上的当前页标记），
# pipeline 据此二分探测真实末页——越界页会被站点静默回落成第 1 页。
PAGE_OK_SIGNAL = True
# 列表页上「共 N 条」的估值不可信（实测报 1323 条≈44 页，实际只能翻到 16 页），
# 所以 pipeline 会二分探测真实末页再遍历。
PAGES_ESTIMATE_UNRELIABLE = True
_PROFILE = "chrome_profile_feeds"

_BLOCK_KEYWORDS = ("access denied", "are you a robot", "unusual traffic", "captcha",
                   "verify you are human", "too many requests", "security verification",
                   "performing security verification", "checking your browser", "just a moment")
_FORM_NOTICE = re.compile(
    r"this site is protected by recaptcha and the google privacy policy and terms of service apply\.?", re.I)


def _blocked(text: str) -> bool:
    # 仅忽略 Google 的完整表单声明，页面上的其它验证、限流或拒绝提示照常阻断。
    remaining = _FORM_NOTICE.sub("", " ".join(text.split())).casefold()
    return any(word in remaining for word in _BLOCK_KEYWORDS) or bool(listing_access.verification_fields(remaining))


_NO_RESULTS = re.compile(
    r"^(?:no (?:matching )?(?:properties|listings|results|spaces)(?: (?:were )?found)?|"
    r"0 (?:properties|listings|results|spaces)(?: found)?)[.!]?$", re.I | re.M)


def _empty_search_page(site: str, number: int, body: str, shot: str) -> dict:
    """翻页时列表可能暂时为空。只有明确的空结果提示才视为查完。"""
    empty = bool(_NO_RESULTS.search(body.strip())) and not re.search(r"\bloading\b", body, re.I)
    reason = "已确认无匹配结果" if empty else "未读取到完整挂牌，无法确认页面加载完成"
    return {"status": "warn" if empty else "fail", "message": f"{site} 第 {number} 页{reason}",
            "candidates": [], "screenshot": shot, "total_pages": 0,
            "not_found": empty, "retryable": not empty}


_EXPAND_SPACES_JS = r"""
() => {
    const root = document.querySelector("main") || document.body;
    const buttons = [...root.querySelectorAll('button,[role="button"]')].filter(el =>
        /^show all spaces$/i.test(el.innerText.trim()) && el.getClientRects().length &&
        !el.matches(':disabled,[aria-disabled="true"],[form]') &&
        !el.closest('form,a[href],footer,nav,[class*="related"],[class*="nearby"]'));
    if (buttons.length !== 1) return false;
    buttons[0].click();
    return true;
}
"""

_CARDS_JS = r"""
() => {
    const out = [];
    const seen = new Set();
    // 同一挂牌的图片和标题可能分别带锚点或尾斜杠。仅比较边界，不改写实际链接。
    const cardKey = href => href.split(/[?#]/)[0].replace(/\/+$/, "");
    for (const a of document.querySelectorAll("a[href*='/commercial-property/']")) {
        const href = a.href.split("?")[0];
        if (seen.has(href)) continue;
        seen.add(href);
        let el = a, best = "";
        for (let i = 0; i < 6 && el; i++) {
            el = el.parentElement;
            if (!el || [...el.querySelectorAll("a[href*='/commercial-property/']")]
                    .some(other => cardKey(other.href) !== cardKey(href))) break;
            const t = el ? (el.innerText || "") : "";
            if (t.length > best.length && t.length < 700) best = t;
        }
        out.push({url: href, text: best.slice(0, 500)});
    }
    return out;
}
"""

_DETAIL_JS = r"""
() => {
    const root = document.querySelector("main") || document.body;
    const contacts = [];
    // 保持每位经纪人的姓名、公司、电话和邮箱在同一张卡内。
    const selector = '[itemtype$="/Person"], .broker, .agent, .contact-card, ' +
        '[class*="broker-card"], [class*="agent-card"], [class*="contact-person"], ' +
        '[class*="broker-info"], [class*="broker-contact"], [class*="contact-card"]';
    const cards = new Set(root.querySelectorAll(selector));
    // 两站的 Contacts 区块把姓名、公司放在 broker-details 中，按钮在相邻的 broker-action。
    for (const detail of root.querySelectorAll('.broker-details:has(.contact-broker-name)')) {
        const parent = detail.parentElement;
        cards.add(parent?.querySelector(':scope > .broker-action') ? parent : detail);
    }
    const visible = e => e.getClientRects().length && getComputedStyle(e).visibility === "visible";
    for (const card of cards) {
        if (!visible(card) || card.closest('form, footer, nav, [class*="related"], [class*="similar"], [class*="nearby"]')) continue;
        const names = card.querySelectorAll('[itemprop="name"], .contact-name, .agent-name, .broker-name, .contact-broker-name, [class$="__name"]');
        if (names.length !== 1 || !visible(names[0])) continue;
        const links = [...card.querySelectorAll('a[href^="mailto:" i],a[href^="tel:" i]')]
            .filter(a => visible(a) && !a.closest('form') && !/[*•]|support|customer service/i.test(a.innerText))
            .map(a => a.getAttribute("href"));
        contacts.push({name: names[0].innerText.trim(), links, text: card.innerText});
    }
    const galleryLabel = document.querySelector('.metro-gallery .metro-photo img[alt]')?.alt || "";
    return {body: root.innerText || "", contacts, galleryLabel};
}
"""


def _city_path(city: str, state: str, base: str = "") -> str:
    c = re.sub(r"[^a-z0-9]+", "-", city.strip().lower()).strip("-")
    return f"{base or _BASE}/commercial-real-estate/us/{state.strip().lower()}/{c}/"


def _list_url(city: str, state: str, page: int, base: str = "",
              price_max: int = 0) -> str:
    """分页参数是 **Page（大写 P）**：?listingType=lease&Page=2。
    小写 page 无效，会永远返回第 1 页（实测翻页后内容完全一样）。

    站点自带的筛选条件可以直接拼进 URL（实测页面筛选栏会正确回显）：
      PropertyType=Office  → 筛选栏显示 "Office, Coworking"
      PriceMin/PriceMax + priceOption=FlatAmount → 筛选栏显示 "$0 - $2000"
    先用站点筛选把范围收窄，比抓全量回来再自己过滤干净得多。
    """
    url = _city_path(city, state, base)
    q = "?listingType=lease&PropertyType=Office"
    if price_max and int(price_max) > 0:
        q += f"&PriceMin=0&PriceMax={int(price_max)}&priceOption=FlatAmount"
    if page > 1:
        q += f"&Page={page}"
    return url + q


# CommercialSearch 的连续翻页逻辑仍使用其原有信号。
_PAGES_JS = r"""
() => {
    const nums = [...document.querySelectorAll("a[href]")]
        .map(a => a.getAttribute("href") || "")
        .map(h => { const m = /[?&]page=(\d+)/i.exec(h); return m ? +m[1] : 0; })
        .filter(n => n > 0);
    const body = document.body.innerText || "";
    let total = 0;
    // "1-30 of 459" 形式最准
    const rng = /([\d,]+)\s*[-–]\s*([\d,]+)\s*of\s*([\d,]+)/i.exec(body);
    if (rng) total = +rng[3].replace(/,/g, "");
    if (!total) {
        // "365 listings" / "459 Properties" / "128 results"：
        // 页面上可能同时有「30 results（本页条数）」和「459 listings（总数）」→ 取最大
        const all = [...body.matchAll(/([\d,]+)\s*(?:listings?|properties|results)\b/gi)]
            .map(m => +m[1].replace(/,/g, "")).filter(n => n > 0);
        if (all.length) total = Math.max(...all);
    }
    // 当前页标记：页码超出末页时站点会静默回落到第 1 页，
    // 只能靠它发现「请求第 26 页、实际给了第 1 页」。
    let current = 0;
    for (const sel of ['[aria-current=page]', '.pagination .active', '.page-item.active a']) {
        const el = document.querySelector(sel);
        if (!el) continue;
        const m = /(\d+)/.exec(el.innerText || "");
        if (m) { current = +m[1]; break; }
    }
    return {maxPage: nums.length ? Math.max(...nums) : 0, totalListings: total, current: current};
}
"""


_CAFE_PAGES_JS = r"""
() => {
    const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== "hidden";
    const pagers = [...document.querySelectorAll(
        '.pagination, [class*="pagination" i], nav[aria-label*="page" i], nav[aria-label*="pagination" i]'
    )].filter(visible);
    const links = [];
    const markers = new Set();
    for (const pager of pagers) {
        for (const el of pager.querySelectorAll('[aria-current="page"], .active')) {
            const text = (el.innerText || "").trim();
            if (visible(el) && /^\d+$/.test(text)) markers.add(+text);
        }
        for (const a of pager.querySelectorAll("a[href]")) {
            if (!visible(a) || a.closest('[aria-disabled="true"], .disabled')) continue;
            const last = a.relList.contains("last") || [a.innerText, a.title, a.ariaLabel]
                .some(label => /^(?:go to (?:the )?)?last(?: page)?$/i.test((label || "").trim()));
            links.push({url: a.href, last});
        }
    }
    return {current: markers.size === 1 ? [...markers][0] : 0, links};
}
"""


def _page_link(url, base):
    """只信任同一列表路径和筛选条件的 Page 链接。小写 page 不会翻页。"""
    try:
        dest, origin = urlsplit(url), urlsplit(base)
        if (dest.scheme, dest.netloc, dest.path.rstrip("/")) != (
                origin.scheme, origin.netloc, origin.path.rstrip("/")):
            return 0
        params = parse_qsl(dest.query, keep_blank_values=True)
        original = parse_qsl(origin.query, keep_blank_values=True)
    except ValueError:
        return 0
    page = [v for k, v in params if k == "Page"]
    if len(page) != 1 or not re.fullmatch(r"[1-9]\d{0,4}", page[0]):
        return 0
    if sorted(p for p in params if p[0] != "Page") != sorted(p for p in original if p[0] != "Page"):
        return 0
    return int(page[0])


def _page_text_totals(body, number):
    # 只接受符合本页序号和每页 30 条的范围，避免把轮播页、面积区间当成挂牌总数。
    totals = set()
    for match in re.finditer(
            rf"(?im)^\s*(?:showing\s+)?({_NUM})\s*[-–—]\s*({_NUM})\s+of\s+({_NUM})"
            r"(?:\s+(?:properties|listings|results))?\s*$", body):
        start, end, total = (int(v.replace(",", "")) for v in match.groups())
        if start == 30 * (number - 1) + 1 and end == min(30 * number, total) and start <= end:
            totals.add(total)
    source = "range"
    if not totals:
        source = "summary"
        # 列表标题下方的本市摘要。页面下方还可能出现其他区域、其他用途的总数。
        header = "\n".join(body.splitlines()[:24])
        totals = {int(v.replace(",", "")) for v in re.findall(
            rf"\bamong\s+({_NUM})\s+for rent listings?\b", header, re.I)}
    return totals, source


def _page_hint(meta, body, url, number):
    """页码窗口只能证明存在后页。全站/推荐挂牌计数不得充当本次搜索末页。"""
    links = [(_page_link(link["url"], url), link.get("last")) for link in meta.get("links", [])]
    visible = max((page for page, _ in links), default=0)
    last = {page for page, marked in links if page and marked}
    confirmed = last.pop() if len(last) == 1 else 0
    floor = max(number, visible)
    if confirmed >= floor:
        return confirmed, "last", confirmed, visible
    totals, source = _page_text_totals(body, number)
    if len(totals) == 1:
        pages = (totals.pop() + 29) // 30
        # 一页的弱估值不能直接写成已验证的末页。
        if pages >= max(floor, 2):
            return pages, source, 0, visible
    return 0, "unknown", 0, visible


_ADDR_RE = re.compile(r"^\d[\w.-]*\s+.+?,\s*[A-Za-z .’'-]+,\s*[A-Z]{2}(?:\s+\d{5}(?:-\d{4})?)?$", re.I)
_NUM = r"(?:\d{1,3}(?:,\d{3})+|\d+)"
_SF = r"(?:SF|sq\.?\s*ft\.?|square\s*(?:feet|foot))"
_PRICE_RE = re.compile(
    rf"\$\s*({_NUM}(?:\.\d+)?)\s*/\s*(?:({_SF})\s*/\s*)?"
    r"(YR|MO|YEAR|MONTH|MONTHLY|ANNUAL)\b(?!\s*/)", re.I)
_SIZE_RE = re.compile(rf"(?<![\d.,$])({_NUM})\s*{_SF}\b", re.I)
_RANGE = re.compile(r"(?:\d|SF|YR|MO)\s*(?:[-–—]|\bto\b)\s*\$?\d|\b(?:from|up to|starting at)\s+\$?\d", re.I)
_NEGATIVE = re.compile(rf"[-−]\s*(?:\$|{_NUM}\s*{_SF}\b)", re.I)
_BY_SEAT = re.compile(r"(?:\bper\b|/)\s*(?:person|desk|seat|work\s*station|member|user)s?\b", re.I)
_NON_RENT = re.compile(
    r"\b(?:CAM|common area maintenance|parking|operating (?:costs?|expenses?)|"
    r"security deposit|taxes|insurance|service fees?|additional rent|electricity|utilities|"
    r"NNN|triple net|property tax|maintenance|management fees?|"
    r"supplemental rent|janitorial)\b", re.I)
_NON_SPACE = re.compile(r"\b(?:property|building|lot|land) size\b", re.I)
_SUITE = re.compile(
    r"^(?:(?:suite|ste\.?|unit|space)(?:\s+|#|(?=\d))#?\s*"
    r"(?!(?:types?|available|size|use|details|number|rental|rate|status|plan)\b)[\w-]+|"
    r"#\w+|\d+(?:st|nd|rd|th) floor|floor\s+\d+|(?:ground|lower|upper)\s+floor)\b", re.I)
_UNAVAILABLE = re.compile(
    r"(?im)^\s*(?:status\s*:?\s*)?(?:leased|unavailable|not available|occupied|withdrawn)\b")
_END = re.compile(
    r"^(?:property (?:information|details|size|overview)|location|contacts\b|contact listing broker|"
    r"nearby (?:listings|properties)|similar (?:listings|properties)|frequently asked questions)\b", re.I)
_TABLE = re.compile(r"(?im)^[ \t]*(?:space available for lease[ \t]+(\d+)|"
                    r"(\d+)[ \t]+(?:office|retail|industrial|medical office|flex|warehouse)[ \t]+spaces?)[ \t]*$")


def _field(lines: list, *labels: str) -> str:
    values = {lines[i + 1] for i, line in enumerate(lines[:-1]) if line.casefold().rstrip(":") in labels}
    return values.pop() if len(values) == 1 else ""


def _attributes(lines: list) -> dict:
    use = _field(lines, "space type", "space use", "property type")
    if not re.fullmatch(r"[a-zA-Z][A-Za-z &/,.()-]{1,80}", use) or re.match(
            r"(?i)^(?:lease rate|total space|photos|availability|contacts|see more|floor|status)\b", use):
        use = ""
    date = _field(lines, "available date", "date available", "availability", "available")
    if not re.fullmatch(r"(?i)(?:now|immediate(?:ly)?|(?:within )?\d+(?:\s*[-–]\s*\d+)? (?:days?|months?|weeks?)|"
                        r"\d{1,4}[-/]\d{1,2}(?:[-/]\d{1,4})?|[a-z]{3,9} (?:\d{1,2},? )?\d{4})", date):
        date = ""
    return {"use_type": use, "available_date": date}


def _table_spaces(lines: list, total: int) -> list:
    """两站的公开套间表。只在同一套间内配对 Lease Rate 与 Total Space。"""
    starts = [i for i, line in enumerate(lines) if line.casefold() == "space type" and i]
    collapsed = any(line.casefold() == "show all spaces" for line in lines)
    if not starts or len(starts) > total or (len(starts) < total and not collapsed):
        return []
    rows = []
    for i, end in zip(starts, [j - 1 for j in starts[1:]] + [len(lines)]):
        name = lines[i - 1]
        if (name.casefold() in {"see more", "see less", "see details", "attachments", "photos", "video",
                                "sublease", "space type", "floor", "yes", "no", "lease rate",
                                "total space available", "total space"}
                or (i >= 2 and lines[i - 2].casefold() in {"floor", "lease rate", "total space available",
                                                          "total space", "divisible space", "status", "space type"})
                or "$" in name):
            continue
        if re.fullmatch(r"\d+[A-Za-z]?", name):
            name = "Suite " + name
        block = lines[i:end]
        text = "\n".join(block)
        if _UNAVAILABLE.search(text) or _UNAVAILABLE.search(name):
            continue
        labels = [line.casefold() for line in block]
        quote = size = ""
        sizes = [j for j, label in enumerate(labels) if label in {"total space available", "total space"}]
        if len(sizes) == 1 and sizes[0] + 1 < len(block):
            size = block[sizes[0] + 1]
        if labels.count("lease rate") == 1 and len(sizes) == 1:
            j, k = labels.index("lease rate"), sizes[0]
            between = block[j + 2:k]
            # Additional Rent 是单列附加费用。只允许明确成对的费用标签和值夹在租金和面积之间。
            if (j + 2 <= k < len(block) - 1 and len(between) % 2 == 0 and
                    all(is_fee_label(label) and _PRICE_RE.fullmatch(value)
                        for label, value in zip(between[::2], between[1::2]))):
                quote = rent_part(block[j + 1])
        rate, area, uncertain = _terms(quote + "\n" + size)
        if not _SIZE_RE.fullmatch(size):
            area = ""
        if not _PRICE_RE.fullmatch(quote):
            rate = ""
        uncertain = bool(uncertain or not area or not rate or _BY_SEAT.search(text)
                         or re.search(r"(?im)^(?:\+|(?:and up|starting at|from|per month|per year)\b)", text))
        monthly = monthly_price(rate, area) if not uncertain else None
        rows.append({"name": name, "size": area, "rate": rate,
                     "monthly": round(monthly, 2) if monthly else None,
                     "price_uncertain": uncertain, "raw_price": raw_quote(text), **_attributes(block)})
    return rows


def _terms(text: str) -> tuple[str, str, bool]:
    """只有唯一且单位明确的报价和面积才可用于换算，区间端点不拼成一套房。"""
    prices, sizes = set(), set()
    text = "\n".join(rent_part(s.strip()) for s in text.splitlines())
    uncertain = bool(re.search(r"\$[^\n]*(?:\+|\band up\b|\bor more\b|\bstarting\b)", text, re.I)
                     or re.search(r"(?im)^\s*(?:from|starts? at|starting(?: at)?|as low as|"
                                  r"and up|or more|up to|minimum|maximum|[-–—+])\s*:?\s*$", text)
                     or _UNAVAILABLE.search(text))
    # 站点会把字段名和值拆成相邻两行，也可能在同一行显示。
    skip_value = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if skip_value:
            skip, skip_value = skip_value, None
            if skip.match(line):
                continue
        if _NON_SPACE.search(line):
            skip_value = None if _SIZE_RE.search(line) else _SIZE_RE
            continue
        if _NON_RENT.search(line):
            skip_value = None if "$" in line else _PRICE_RE
            continue
        if _NEGATIVE.search(line) or _BY_SEAT.search(line):
            uncertain = True
            continue
        if ((_RANGE.search(line) or re.search(r"\b(?:as low as|starts? at|minimum|maximum)\s*:?\s*\$?"
                                              r"\d|\d\s*(?:SF|sq\.?\s*ft)\s*\+", line, re.I))
                and ("$" in line or _SIZE_RE.search(line))) or re.search(
                r"\b(?:[2-9]|\d{2,})\s+spaces?\s+available\b", line, re.I):
            uncertain = True
            continue
        quotes = list(_PRICE_RE.finditer(line))
        if line.count("$") > len(quotes):
            uncertain = True
        for m in quotes:
            amount, sf, period = m.groups()
            if float(amount.replace(",", "")) > 0:
                unit = "MO" if period.upper().startswith("MO") else "YR"
                prices.add("$" + amount + ("/SF/" if sf else "/") + unit)
            else:
                uncertain = True
        for raw in _SIZE_RE.findall(line):
            size = raw.replace(",", "")
            if int(size) > 0:
                sizes.add(size)
    price = next(iter(prices)) if len(prices) == 1 else ""
    area = next(iter(sizes)) if len(sizes) == 1 else ""
    suspect_rate = ("/SF/" in price and not _plausible_rate(price)) or bool(
        price and re.search(r"\b(?:contact for pricing|upon request|call for price)\b", text, re.I))
    return price, area, uncertain or suspect_rate or len(prices) > 1 or len(sizes) > 1


def _address(text: str) -> str:
    prev = ""
    for ln in text.splitlines():
        addr = re.sub(r",\s*USA$", "", re.sub(r"\s+", " ", ln).strip(" |,"), flags=re.I)
        if prev and re.fullmatch(r"[A-Za-z .’'-]+,\s*[A-Z]{2}(?:\s+\d{5}(?:-\d{4})?)?", addr, re.I):
            if _ADDR_RE.fullmatch(f"{prev}, {addr}") and not re.search(r"\$|\b(?:SF|spaces?|sqft)\b", prev, re.I):
                return f"{prev}, {addr}"
        if _ADDR_RE.fullmatch(addr):
            return addr
        if addr:
            prev = addr
    return ""


def _parse_card(text: str) -> dict:
    text = text or ""
    price, area, uncertain = _terms(text)
    undisclosed = "contact for pricing" in (text or "").lower() or not price
    return {"address": _address(text), "price": price, "area": area, "raw_price": raw_quote(text),
            "price_uncertain": uncertain or undisclosed or not area,
            "undisclosed": undisclosed}


def _spaces_from_body(body: str) -> list:
    """套间块：Suite 107 / Lease Rate / $26.00/SF/YR / Total Space / 4,836 SF"""
    out = []
    lines = [ln.strip() for ln in (body or "").splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        if not _SUITE.match(ln):
            continue
        block = [ln]
        for j in range(i + 1, len(lines)):
            nxt = lines[j]
            if _SUITE.match(nxt) or _END.match(nxt):
                break
            block.append(nxt)
        terms = "\n".join(block)
        if _UNAVAILABLE.search(terms):
            continue
        rate, size, uncertain = _terms(terms)
        if not (rate or size or uncertain):
            continue
        monthly = monthly_price(rate, size) if rate and not uncertain else None
        out.append({"name": ln, "size": size, "rate": rate, "monthly": monthly, "raw_price": raw_quote(terms),
                    **_attributes(block),
                    "price_uncertain": uncertain})
    return out


def _company(value: str) -> bool:
    """仅接受明确公司名；相邻两行姓名不构成姓名和公司。"""
    # 如 Lee & Associates - Los Angeles – Downtown，保留分公司作同名核对。
    base, *branches = re.split(r"\s+[-–—]\s+", value)
    if branches and all(re.fullmatch(r"[A-Za-z .’'-]{2,40}", s) for s in branches):
        value = base
    return bool(re.fullmatch(r"[A-Z]{2,10}", value) or
                re.search(r"(?i)\b(?:realty|real estate|partners|associates|properties|group|"
                          r"company|commercial|investments|llc|inc|corp|ltd|co)\.?$", value))


def _agent_from_body(body: str) -> str:
    """Contacts 区块取姓名 + 公司；跳过 Location / POI / Property 这些标签行
    （实测直接取 i+1/i+2 会得到「Location（POI）」这种脏结果）。"""
    junk = re.compile(r"^(?:location|poi|property|contacts?|for lease|spaces?|suite|see details|"
                      r"ebrochure|first name|last name|email|phone|view|show|call|send|"
                      r"request|message|support|customer service|commercialcafe|commercialsearch)\b", re.I)
    lines = [ln.strip() for ln in (body or "").splitlines() if ln.strip()]
    # "Contact Listing Broker" 区块最可靠（后面紧跟姓名 + 公司）；
    # 退回 "Contacts"（列表页详情里也有一处）
    for anchor in ("contact listing broker", "contacts"):
        for i, ln in enumerate(lines):
            if ln.lower().strip(":") != anchor:
                continue
            if i + 1 >= len(lines):
                continue
            name = lines[i + 1]
            if junk.match(name) or not _person(name):
                continue
            company = lines[i + 2] if i + 2 < len(lines) else ""
            if junk.match(company) or not _company(company) or re.search(r"[@$*]|\d{3}|https?://", company):
                company = ""
            return f"{name}（{company}）" if company else name
    return ""


def _person(name: str) -> bool:
    return bool(re.fullmatch(r"[^\W\d_][^\d_@*$:\n]{1,70}", name) and
                not re.search(r"\b(?:support|customer service|help desk|commercialcafe|commercialsearch|contact us|leasing office)\b", name, re.I))


def _contact_rows(lines: list) -> list:
    """两站均以 Contact 或 Contact Broker 结束一张名片，不要读到询盘表单。"""
    cards = []
    for i, label in enumerate(lines):
        if label.casefold() != "contacts":
            continue
        start = i + 1
        for j in range(start, min(start + 80, len(lines))):
            text = lines[j].casefold()
            if _END.match(text) or text in {"first name", "send request", "message"}:
                break
            if text not in {"contact", "contact broker"}:
                continue
            block = lines[start:j]
            start = j + 1
            if not block or not _person(block[0]) or len(block[0].split()) < 2 or len(block) > 6:
                continue
            cards.append({"name": block[0], "text": "\n".join(block[1:])})
    return cards


def _isolated_card(card: dict) -> bool:
    """允许一位姓名、至多一行可辨别的公司名及直联字段，拒绝名片边界不明的文本。"""
    name = (card.get("name") or "").strip().casefold()
    lines = [line.strip() for line in (card.get("text") or "").splitlines() if line.strip()]
    if lines and lines[0].casefold() == name:
        lines.pop(0)
    if lines and _company(lines[0]):
        lines.pop(0)
    for line in lines:
        if re.fullmatch(r"(?i)(?:contact(?: broker)?|show (?:phone|email)|phone|tel|email|call)", line):
            continue
        value = re.sub(r"(?i)^(?:phone|tel|email)\s*:\s*", "", line)
        if not re.fullmatch(r"\+?[\d(). -]{10,22}|[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}", value):
            return False
    return True


def _broker_fields(body: str, contacts: list) -> dict:
    """只接受同一姓名卡片中的可见链接。拒绝掩码、平台邮箱及多值歧义。"""
    agent = _agent_from_body(body)
    if "（" in agent:
        name, company = agent[:-1].split("（", 1)
        if any((c.get("name") or "").strip().casefold() == company.casefold() for c in contacts):
            agent = name  # 两位经纪人相邻时，第二个人名不是第一人的公司。
    fields = {"agent": agent, "phone": "", "email": ""}
    choices = []
    evidence = []
    companies = set()
    for card in contacts:
        name = (card.get("name") or "").strip()
        if not _person(name):
            continue
        fields["agent"] = fields["agent"] or name
        selected = name.casefold() == fields["agent"].split("（")[0].casefold()
        lines = [s.strip() for s in (card.get("text") or "").splitlines() if s.strip()]
        if lines and lines[0].casefold() == name.casefold():
            lines.pop(0)
        if selected and lines and _company(lines[0]) and lines[0].lower() not in {"phone", "call", "email", "tel", "contact"}:
            companies.add(lines[0].casefold())
        phones, emails = set(), set()
        links = list(card.get("links") or [])
        # 只在有唯一姓名的可见名片内读取明文，不从页面其它区域找电话或邮箱。
        for line in (card.get("text") or "").splitlines():
            value = re.sub(r"(?i)^(?:phone|tel|email)\s*:\s*", "", line.strip())
            if re.fullmatch(r"\+?[\d(). -]{10,22}", value):
                links.append("tel:" + value)
            elif re.fullmatch(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}", value, re.I):
                links.append("mailto:" + value)
        for href in links:
            scheme, _, value = href.partition(":")
            value = unquote(value.split("?")[0]).strip()
            if scheme.lower() == "tel" and re.fullmatch(r"[+()\d. -]+", value):
                digits = re.sub(r"\D", "", value)
                if re.fullmatch(r"1?[2-9]\d{2}[2-9]\d{6}", digits) and len(set(digits[-10:])) > 1:
                    phones.add(value)
            if scheme.lower() == "mailto" and re.fullmatch(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}", value, re.I):
                if not re.search(r"^(?:support|noreply|no-reply|help|customerservice)@|@(?:[\w.-]+\.)?(?:commercialcafe|commercialsearch|yardi)\.com$", value, re.I):
                    emails.add(value)
        # 同一人常有桌面、移动两张卡，不能因第一张只有按钮就提前返回。
        phones = {p for p in phones if _phone_key(p)}
        evidence.extend((name, phone, "") for phone in phones)
        evidence.extend((name, "", email) for email in emails)
        if selected:
            choices.append((max(phones, key=lambda p: (len(p), p), default=""), min(emails, default="")))
    if "（" in agent:
        companies.add(agent.split("（", 1)[1].rstrip("）").casefold())
    if len(companies) > 1 or ambiguous_contacts(evidence):
        fields["identity_conflict"] = True
    elif choices:
        fields["phone"], fields["email"] = max(choices, key=lambda pair: (bool(pair[0]), bool(pair[1])))
    return fields


def _detail_fields(data: dict) -> dict:
    # 相关推荐、页脚里的其他房源不能补当前地址、租金、套间或联系人。
    raw = data.get("body") or data.get("text") or ""
    body = re.split(r"(?im)^\s*(?:nearby (?:listings|properties)|similar (?:listings|properties)|"
                    r"other properties|you may also like)\b", raw, maxsplit=1)[0]
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    cards = _contact_rows(lines)
    contacts = [c for c in [*(data.get("contacts") or []), *cards] if _isolated_card(c)]
    if body != raw:
        # DOM 可能也把推荐房源的卡片交给解析器，姓名必须出现在截断前。
        contacts = [c for c in contacts if (c.get("name") or "").strip() in lines]
    first = next((i for i, ln in enumerate(lines) if _SUITE.match(ln) or _TABLE.fullmatch(ln)), len(lines))
    header = "\n".join(lines[:first])
    # Property Size 属于整栋楼。只从明确的出租字段获取报价和可租面积。
    fields = re.findall(r"(?im)^(?:for lease|lease rate|rental rate|total space|available space|space available)"
                        r"\b[ \t:|]*(?:\n)?([^\n]+)", header)
    price, area, uncertain = _terms("\n".join(fields))
    table = _TABLE.search(body)
    total = 0
    if table:
        total = int(table[1] or table[2])
        rows = []
        for line in body[table.end():].splitlines():
            line = line.strip()
            if _END.match(line):
                break
            if line:
                rows.append(line)
        spaces = _table_spaces(rows, total) if _address(header) else []
        if table[1]:
            price, area = "", ""  # CommercialSearch 页头是总面积描述，不含套间级报价
    else:
        spaces = _spaces_from_body(body)
    multiple = re.search(r"\b(?:[2-9]|\d{2,})\s+spaces?\s+available\b", header, re.I)
    uncertain = bool(uncertain or table or multiple or _BY_SEAT.search(header) or _UNAVAILABLE.search(header)
                     or first < len(lines) or not (price and area))
    if not uncertain:
        spaces = [{"name": "整租", "size": area, "rate": price, "monthly": monthly_price(price, area),
                   "raw_price": raw_quote(header)}]
    warnings = []
    size = _SIZE_RE.fullmatch(_field(lines, "property size", "building size"))
    building = int(size[1].replace(",", "")) if size else None
    tower = re.search(rf"(?i)\b({_NUM})-square-foot (?:office )?(?:tower|building)\b", body)
    if building and tower and int(tower[1].replace(",", "")) != building:
        warnings.append(f"物业面积 {building:,} SF 与楼栋描述 {tower[1]} SF 不一致，整栋面积待核实")
        building = None
    attributes = _attributes(["Property Type", _field(lines, "property type")])
    address = _address(header)
    for space in spaces:
        # 园区出租单元可能以另一门牌命名，不能将其报价直接归到页面标题的门牌。
        street = space.get("name", "").strip()
        street = re.sub(r"(?i)[\s,–-]*(?:#|\b(?:suite|ste\.?|unit)\s*#?)\s*[\w-]+"
                        r"(?:\s*[-–—]\s*#?[\w-]+)?$", "", street)
        if address and re.fullmatch(
                r"(?i)\d+\S*\s+.+\s+(?:street|st|avenue|ave|road|rd|drive|dr|way|lane|ln|"
                r"boulevard|blvd|parkway|pkwy|circle|cir|court|ct|pike|highway|hwy)\.?"
                r"(?:\s+(?:[ns][ew]?|[ew]))?", street):
            if not same_building(address, street + "," + address.partition(",")[2]):
                issue = f"套间门牌 {street} 与挂牌地址 {address} 不一致，待核查"
                space.update(building_unverified=True, price_uncertain=True, monthly=None)
                warnings.append(issue)
        space["building_sf"] = building
        space["use_type"] = space.get("use_type") or attributes["use_type"]
        space.setdefault("available_date", "")
    if spaces and len(spaces) >= total:
        for key in attributes:
            if len({row[key] for row in spaces}) == 1:
                attributes[key] = spaces[0][key]
    if any(space.get("building_unverified") for space in spaces):
        attributes["shared_gallery"] = True
    if len(spaces) == 1 and spaces[0].get("rate") and total <= 1:
        rate = _PRICE_RE.fullmatch(spaces[0]["rate"])
        for match in re.finditer(rf"(?i)\bavailable at\s+(\${_NUM}(?:\.\d+)?)\s+per square foot\b", body):
            if rate and rate[2] and float(rate[1].replace(",", "")) != float(match[1][1:].replace(",", "")):
                warnings.append(f"描述单价 {match[1]}/SF 与套间表 {rate[0]} 不一致，需向经纪人确认")
                break
    form = bool(re.search(r"(?is)\bfirst name\s+last name\s+email\s+phone number\b.{0,600}?"
                          r"\bmessage\s+send request\b", body))
    return {"address": address, "price": price, "area": area, **attributes,
            "broker_names": list(dict.fromkeys(c["name"] for c in cards)),
            "building_sf": building, "contact_form": form, "terms_warnings": warnings,
            "spaces_total": total or len(spaces), "spaces_incomplete": total > len(spaces),
            "price_uncertain": uncertain, "spaces": spaces, "raw_price": raw_quote(header),
            **_broker_fields(body, contacts)}


def _wait_challenge(pg, tries: int = 10) -> None:
    """Cloudflare 挑战页会自己放行，等标题恢复正常即可。"""
    for _ in range(tries):
        try:
            if "just a moment" not in (pg.title() or "").lower():
                return
        except Exception:
            pass
        pg.wait_for_timeout(1500)


def search_candidates(city: str, state: str, price_min: int, price_max: int,
                      limit: int = 30, tag: str = "search", page: int = 1,
                      base: str = "") -> dict:
    page_no = max(int(page or 1), 1)
    url = _list_url(city, state, page_no, base, price_max=price_max)
    # 同一套解析被 commercialsearch 复用，日志里别把它写成 CommercialCafe
    site = "CommercialSearch" if "commercialsearch" in (base or "").lower() else "CommercialCafe"
    shot = ""
    pages = 0
    cards: list = []
    pg = browser.new_page_in(_PROFILE)
    try:
        response = listing_access.open_page(pg, url, client=browser, wait=2000)
        if error := listing_access.check_response(site, response):
            return error
        _wait_challenge(pg)
        for _ in range(6):
            try:
                cards = pg.evaluate(_CARDS_JS) or []
            except Exception:
                cards = []
            if cards:
                break
            pg.wait_for_timeout(2000)
        shot = card_capture.shot(browser.shot, pg, f"{tag}_{site.lower()}", pending_fonts=True)
        try:
            low = (pg.evaluate("() => document.body.innerText") or "").lower()
        except Exception:
            low = ""
        if _blocked(low):
            return {"status": "fail", "blocked": True, **listing_access.verification_fields(low),
                    "message": f"{site} 搜索页访问受限",
                    "candidates": [], "screenshot": shot, "total_pages": 0}
        # 城市名拼错/不存在时，站点不报错而是把 URL 重定向到**州级**列表
        # （实测 "salt lack city" → /office/us/ut/ "Utah Office Space for Rent"）。
        # 这时抓到的其实是全州房源，而且每页都回落成第 1 页、末页探测会得出"只有 1 页"。
        # 必须当场失败，否则会把整州数据当成本市跑完一整轮。
        final_url = (pg.url or "").lower()
        if re.search(r"/(?:commercial-real-estate|office)/us/[a-z]{2}/?(?:[?#]|$)", final_url):
            return {"status": "fail", "bad_city": True,
                    "message": (f"{site} 找不到城市 “{city}, {state}”：站点已回落到州级列表 "
                                f"{pg.url} —— 请检查城市拼写（要填具体城市，如 Salt Lake City）"),
                    "candidates": [], "screenshot": shot, "total_pages": 0}
        if not cards:
            return _empty_search_page(site, page_no, low, shot)
        try:
            pgn = pg.evaluate(_CAFE_PAGES_JS) or {}
        except Exception:
            pgn = {}
        # 页码超界时站点不报错，而是静默把第 1 页的内容再发一遍（实测 Chicago 第 17 页起
        # 全部回落成第 1 页）。不识别这个，翻页循环就会反复"换页"却永远是同一批房源。
        cur_page = int(pgn.get("current") or 0)
        pages, hint, confirmed, visible = _page_hint(pgn, low, url, cur_page or page_no)
        if cur_page and cur_page != page_no:
            # 仅凭页码窗口没出现请求页不能证明越界。必须看到同筛选末页，
            # 或本页范围与同筛选分页链接相互印证，并排除页面仍宣称有该页的情况。
            totals, source = _page_text_totals(low, cur_page)
            text_pages = {(total + 29) // 30 for total in totals}
            marked_last = any(link.get("last") for link in pgn.get("links", []))
            has_end = confirmed or (not marked_last and source == "range" and pages == visible and visible > 1)
            if (cur_page != 1 or not has_end or visible >= page_no or len(totals) > 1
                    or any(n != visible for n in text_pages)):
                return {"status": "fail", "retryable": True,
                        "message": f"{site} 请求第 {page_no} 页，页面显示第 {cur_page} 页，未确认末页",
                        "candidates": [], "screenshot": shot, "total_pages": 0}
            return {"status": "warn", "not_found": True, "page_ok": False,
                    "message": (f"{site} 第 {page_no} 页超出末页"
                                f"（站点回落到第 {cur_page} 页），真实末页更靠前"),
                    "candidates": [], "screenshot": shot, "total_pages": confirmed or visible}
    except Exception as e:
        return {**listing_access.navigation_error(site, e), "screenshot": shot}
    finally:
        browser.safe_close(pg)

    candidates, seen, skipped = [], set(), []
    for c in cards:
        parsed = _parse_card(c.get("text", ""))
        addr = parsed["address"]
        if not addr or not re.search(r"\d", addr):
            if c.get("url"):
                skipped.append(c["url"])
                card_capture.missing(c["url"], c)
            continue
        key = re.sub(r"[^a-z0-9]+", "", addr.lower())
        if key in seen:
            continue
        seen.add(key)
        candidates.append({
            **parsed, "agent": "", "phone": "", "email": "",
            "listing_url": c.get("url", ""), "spaces": [],
        })
        if len(candidates) >= limit:
            break

    if not candidates:
        return {**_empty_search_page(site, page_no, "", shot),
                **card_capture.missing_fields(skipped, address_only=bool(page_no == 1 or cur_page == page_no))}
    description = f"末页 {confirmed}" if confirmed else f"估算 {pages} 页" if pages else "末页待确认"
    msg = f"{site} 第 {page_no} 页采集到 {len(candidates)} 个候选（{description}）"
    return {"status": "pass", "message": msg,
            **card_capture.missing_fields(skipped),
            "candidates": candidates, "screenshot": shot, "total_pages": pages,
            "page_confirmed_last": confirmed, "page_visible_max": visible,
            "page_hint_source": hint, "page_estimate": bool(pages and not confirmed),
            "page_ok": True if cur_page else None}


_PROPERTY_IMAGES_JS = r"""
() => {
    // CommercialCafe 和 CommercialSearch 共用图库，正文其余部分有经纪人及附近挂牌。
    const urls = [document.querySelector('meta[property="og:image"]')?.content];
    for (const img of document.querySelectorAll('.metro-gallery .metro-photo img, .metro-gallery img')) {
        if (img.closest('.blur-photo, .card-rail-item, .broker-profile, .clickableCard')) continue;
        urls.push(img.currentSrc || img.src, img.dataset.src);
    }
    return [...new Set(urls.filter(Boolean))];
}
"""


def _property_images(pg):
    # 取相册原图，排除 ILSContent 的 no_property_photo 占位图和小尺寸联系人头像。
    urls = pg.evaluate(_PROPERTY_IMAGES_JS) or []
    return [s for s in dict.fromkeys(urls) if isinstance(s, str) and re.match(
        r"^https://cdn\.(?:commercialcafe|commercialsearch)\.com/images/[^/]+/[^/]+\.(?:jpe?g|png|webp)(?:\?|$)",
        s, re.I) and not re.search(r"no_property_photo|placeholder|[?&]height=\d{1,2}(?:&|$)", s, re.I)][:8]


def _shared_gallery(address, *labels):
    """详情可能给出单个地址，但相册标题明确列了同一街道的两栋楼。"""
    street = re.match(r"^\s*(\d+)\s+([\w.]+)", address or "")
    if not street:
        return False
    pair = re.compile(r"\b(\d+)\s*(?:&|and|[-–—/])\s*(\d+)\s+"
                      + re.escape(street[2].rstrip(".")) + r"\b", re.I)
    return any(a != b and street[1] in (a, b) for text in labels if isinstance(text, str)
               for a, b in pair.findall(text))


def _same_property(requested, current):
    if not isinstance(current, str):
        return True  # 非浏览器调用没有可比较的网址
    initial, final = urlsplit(requested), urlsplit(current)
    return (initial.path.rstrip("/") == final.path.rstrip("/")
            and (initial.hostname or "").removeprefix("www.") == (final.hostname or "").removeprefix("www."))


def fetch_broker_info(listing_url: str, *, parse_detail=None) -> dict:
    info = {"price": "", "agent": "", "phone": "", "email": "", "area": "",
            "spaces": [], "photo_urls": []}
    if not listing_url:
        return info
    pg = browser.new_page_in(_PROFILE)
    try:
        response = listing_access.open_page(pg, listing_url, client=browser, wait=1500)
        site = "CommercialSearch" if parse_detail else "CommercialCafe"
        if error := listing_access.detail_error(site, response):
            return {**info, **error}
        _wait_challenge(pg)
        if not _same_property(listing_url, pg.url):
            info["gone"] = True
            return info
        expanded = False
        for _ in range(6):
            data = pg.evaluate(_DETAIL_JS) or {}
            body = data.get("body") or ""
            title = pg.title()
            if _blocked(body) or (isinstance(title, str) and _blocked(title)):
                return {**info, "blocked": True, **listing_access.verification_fields(f"{title}\n{body}")}
            expected = _TABLE.search(body)
            if expected:
                if len(re.findall(r"(?im)^\s*Total Space(?: Available)?\s*$", body)) >= int(expected[1] or expected[2]):
                    break
                if not expanded and re.search(r"(?im)^\s*Show All Spaces\s*$", body):
                    expanded = True
                    if not pg.evaluate(_EXPAND_SPACES_JS):
                        break
            elif "spaces available" in body.lower() or "for lease" in body.lower():
                break
            pg.wait_for_timeout(1500)
        if not body.strip():
            return {**info, "blocked": True}
        info.update((parse_detail or _detail_fields)(data))
        if _shared_gallery(info.get("address"), data.get("galleryLabel"), title):
            info["shared_gallery"] = True
        if info.get("agent"):
            info["profile_url"] = extract_profile_url(pg, info["agent"], listing_url)
            site = "commercialsearch" if parse_detail else "commercialcafe"
            if not info.get("identity_conflict"):
                # CommercialCafe 的按钮仅写 Contact，复用经同一张名片核对的公司。
                firm = info["agent"].partition("（")[2].removesuffix("）")
                info["brokerage"] = firm or extract_brokerage(body, info["agent"], site)
            supplement_phone(pg, listing_url, info)
            info["broker_url"] = extract_broker_url(pg, info["agent"], listing_url)
        try:
            info["photo_urls"] = _property_images(pg)
        except Exception:
            pass
        if not _same_property(listing_url, pg.url):
            return {"gone": True, "photo_urls": [], "spaces": [], "address": ""}
        loaded_photos.expect(pg, info)
    except Exception:
        info["status"] = "fail"
    finally:
        browser.safe_close(pg)
    return info


def candidates_from_urls(urls: list, *, fetch=None, fetch_detail=None) -> dict:
    result = listing_access.manual_details(urls, fetch_detail or fetch or fetch_broker_info, client=browser)
    for info in result["candidates"]:
        disclosed = info.get("price") or any(s.get("monthly") for s in info.get("spaces") or [])
        info["undisclosed"] = not disclosed
    return result
