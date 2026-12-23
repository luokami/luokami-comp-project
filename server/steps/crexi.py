"""步骤1（可选数据源）：Crexi 商业地产出租房源采集（搜索页 + 详情页）。

与 LoopNet 步骤完全同构：返回同样的候选结构
  candidates: [{address, price, agent, phone, email, area, listing_url}]
列表文本解析复用 LoopNet，套间总租金与单价换算按 Crexi 的报价字段处理。

与 LoopNet 的实测差异（都写进代码注释，避免后人踩）：
  - 搜索页：/search/properties-for-lease/<city>-<state>?page=N，每页 60 条
  - 租金口径多为 $X/SF/MO（LoopNet 多为 $X/SF/YR）→ monthly_price 已按单位区分
  - 未登录时详情页电话/邮箱被打码（"View phone number" 点击无反应），
    只能拿到经纪人姓名 + 经纪公司 → phone/email 留空，不伪造
  - 网站会把页面自动翻译成中文（Google 翻译脚本）→ 必须拦截，
    否则 "$4/SF/MO" 变成「每平方英尺每月 4 美元」，所有价格正则全废
"""
import math
import re
import threading
import time
from urllib.parse import urlsplit, parse_qs, quote
from copy import deepcopy

from .. import loaded_photos, browser, card_capture, proxy_runtime
from ..source_progress import detail_exception
from ..addrutil import CITY_STATE_ZIP, matches_location
from ..terms_quality import is_fee_label, offer_conditions, raw_quote, rent_part
from .contact_quality import _phone_key, extract_profile_url
from .broker_directory import extract_broker_url
from .listing_phone import supplement_phone
from .listing_access import check_access, check_response, manual_details, open_page, response_fields, verification_fields
from .loopnet import _parse_area, _parse_price

_BASE = "https://www.crexi.com"
_SEARCH = _BASE + "/search/properties-for-lease/"

# 价格只认详情页（套间表）：搜索卡片上的 "$X/SF/MO" 常是整层口径，
# 按它粗判会误杀小套间。pipeline 读到本标记后，卡片阶段不再做价格淘汰，
# 一律进详情页取价（含卡片写 Undisclosed 的；详见 pipeline need_detail）。
DETAIL_IS_PRICE_SOURCE = True

_BLOCK_KEYWORDS = ("access denied", "are you a robot", "unusual traffic", "captcha",
                   "verify you are human", "too many requests",
                   # Cloudflare 挑战页（实测出现过：截图为 "Performing security verification"）
                   "security verification", "verifying you are not a bot",
                   "just a moment", "checking your browser")
_NOT_FOUND_KEYWORDS = ("error 404", "page not found")

# 翻译拦截已统一到 browser.new_page()（所有步骤共用），这里只做别名方便阅读
block_translate = browser.block_translate


def _slug(city: str, state: str) -> str:
    """Los Angeles + CA → los-angeles-ca（Crexi 城市页的 URL 段）。"""
    return re.sub(r"[^a-zA-Z0-9]+", "-", f"{city} {state}").strip("-").lower()


def _search_url(city: str, state: str, page_no: int) -> str:
    """官网实际 Office 城市分类页；旧 /search/properties-for-lease 会丢类型参数。"""
    city_path = quote(re.sub(r"\s+", "_", city.strip()), safe="")
    url = f"{_BASE}/lease/properties/{quote(state.strip().upper(), safe='')}/{city_path}/Office"
    return url + (f"?page={page_no}" if page_no > 1 else "")


def _office_search_context(url, city, state):
    actual = urlsplit(str(url))
    if actual.hostname not in {"www.crexi.com", "crexi.com"}:
        return False
    params = parse_qs(actual.query, keep_blank_values=True)
    # 官网把 /lease/properties/AZ/Mesa/Office 正规化为此路径。
    canonical = actual.path.rstrip("/") == f"/search/office-properties-for-lease/{_slug(city, state)}"
    office_path = actual.path.rstrip("/") == urlsplit(_search_url(city, state, 1)).path
    office_tree = (actual.path == "/search" and params.get("searchType") == ["Lease"]
                   and "propertyAttributes.type_tree_Office" in params)
    return bool(canonical or office_path or office_tree or (
        actual.path.rstrip("/") == "/lease/properties" and params.get("types[]") == ["Office"]))


_CARDS_JS = r"""
() => {
    const out = [];
    const seen = new Set();
    for (const a of document.querySelectorAll("a[href*='/lease/properties/']")) {
        const href = a.href.split("?")[0];
        if (!/^https:\/\/www\.crexi\.com\/lease\/properties\/\d+\//.test(href)) continue;
        if (seen.has(href)) continue;
        seen.add(href);
        // 卡片容器：优先 cui-card，否则向上找 6 层（实测带出完整卡片文案的层级）
        let card = a.closest("cui-card");
        if (!card) {
            let el = a;
            for (let i = 0; i < 6 && el; i++) el = el.parentElement;
            card = el || a;
        }
        // 旧版六层容器可能覆盖好几套房。仅在链接确实唯一时允许原文补录。
        const mixed = [...card.querySelectorAll("a[href*='/lease/properties/']")]
            .some(other => other.href.split("?")[0] !== href);
        out.push({url: href, text: (card.innerText || "").slice(0, 500), mixed});
        if (out.length >= 80) break;
    }
    return out;
}
"""

_PAGES_JS = r"""
() => {
    let max = 0;
    for (const a of document.querySelectorAll("a[href*='page=']")) {
        const m = (a.getAttribute('href') || '').match(/[?&]page=(\d+)/);
        if (m) max = Math.max(max, parseInt(m[1], 10));
    }
    return max;
}
"""

_DETAIL_JS = r"""
() => {
    const txt = e => e ? (e.innerText || "").trim() : "";
    const out = {h1: "", price: "", brokers: [], brokerage: "", spaces: []};
    out.text = (document.body.innerText || "").split(/\nSimilar Properties\s*\n/i)[0].slice(0, 60000);
    out.contact_form = [...document.querySelectorAll("form")].some(form =>
        form.getClientRects().length && form.querySelector("input[type=email]") &&
        form.querySelector("textarea") && /request info|contact (?:broker|agent)|send message/i.test(txt(form)));
    out.h1 = txt(document.querySelector("h1"));
    const pp = document.querySelector("[data-cy=primary-price]");
    if (pp) out.price = (pp.innerText || "").split("\n")[0].trim();
    // 保留同一行唯一配对的标签和值。上层容器还可能有套间数量、楼层数等其它字段。
    const labels = document.querySelectorAll("[data-cy=property-detail-summary] [data-cy=label]");
    if (labels.length) out.building_rows = [];
    for (const label of labels) {
        if (!/\bbuilding\b/i.test(txt(label))) continue;
        const row = label.parentElement;
        const values = row.querySelectorAll("[data-cy=value]");
        if (row.querySelectorAll("[data-cy=label]").length === 1 && values.length === 1) {
            out.building_rows.push([txt(label), txt(values[0])]);
        } else out.building_rows.push([txt(label), null]);
    }
    // 只取同一名经纪人的可见链接。全页检索会混入页脚客服或另一位经纪人。
    const nameSelector = "[data-cy=broker-name-link]";
    for (const name of document.querySelectorAll(nameSelector)) {
        if (!txt(name) || !name.getClientRects().length || name.closest("footer,nav")) continue;
        const person = {name: txt(name), phones: [], emails: []};
        let box = name.parentElement;
        for (let i = 0; i < 5 && box && !box.matches("body,main,html"); i++, box = box.parentElement) {
            if (box.querySelectorAll(nameSelector).length !== 1 || box.querySelector("footer,nav")) break;
            for (const a of box.querySelectorAll("a[href^='tel:' i],a[href^='mailto:' i]")) {
                if (!a.getClientRects().length || getComputedStyle(a).visibility !== "visible") continue;
                const val = a.getAttribute("href").split(/[?#]/)[0];
                const dest = /^tel:/i.test(val) ? person.phones : person.emails;
                dest.push(val.replace(/^(tel|mailto):/i, "").trim());
            }
            if (person.phones.length || person.emails.length) break;
        }
        out.brokers.push(person);
    }
    const m = (document.body.innerText || "").match(/Listed by\s*([^\n]+)/);
    out.brokerage = m ? m[1].trim() : "";
    // 套间：取整块文案（前 3 行 = 套间名/单价/面积，块内后面还有
    // Rentable SqFt、Total Monthly Rent —— 单价写 "Undisclosed" 时唯一能拿到月租的地方）
    out.spaces = [...document.querySelectorAll("[data-cy=space]")].map(e =>
        (e.innerText || "").slice(0, 5000));
    return out;
}
"""

# "7203 Van Nuys Blvd" 的下一行 "Los Angeles, CA 91405"
_CITY_LINE_RE = re.compile(r"^(.+?),\s*([A-Z]{2})\s+(\d{5})(?:-\d{4})?$")
_ADDR_JUNK_RE = re.compile(r"^(for lease|for sale|request info|undisclosed|\$)", re.I)


def _addr_from_line(line: str, prev: str) -> str:
    """把「城市, 州 邮编」行 + 上一行（街址）拼成完整地址。

    实测脏数据：
      - "Eight Thousand Sunset, 8000 Sunset Blvd, Los Angeles, CA 90046"：
        楼盘名混进了地址行 → 只取最后三段（街址, 城市, 州 邮编）
      - "West Valley Medical Center, 5353 - 5363 Balboa Blvd, Encino, CA 91316" 同上
      - 上一行就是完整地址 → 直接用，避免「街址, 街址, 城市」重复
    """
    parts = [p.strip() for p in (line or "").split(",") if p.strip()]
    if len(parts) >= 3:
        return ", ".join(parts[-3:])
    prev = (prev or "").strip(" ,")
    if not prev or _ADDR_JUNK_RE.match(prev):
        return line
    if (line or "").lower().startswith(prev.lower()):
        return line
    # 楼盘名和街址挤在同一行 → 从第一个数字开始截
    m = re.search(r"\d", prev)
    if m and m.start() > 0:
        prev = prev[m.start():].strip(" ,")
    return f"{prev}, {line}"


_CARD_USE_RE = re.compile(
    r"^(?:(?:(?:general|medical|creative|executive|traditional|private)\s+)?office(?:\s+(?:space|building|suite))?"
    r"|(?:retail|industrial|warehouse|manufacturing|land|multifamily|apartment|restaurant|"
    r"hospitality|hotel|flex(?:\s+space)?|mixed[- ]use|special\s+purpose|coworking|auto\s+repair|"
    r"self[- ]storage|storage|showroom))"
    r"(?:\s*,\s*(?:office|retail|industrial|warehouse|land|flex|medical\s+office|multifamily|restaurant|mixed[- ]use))*$",
    re.I,
)


def _parse_card_text(text: str) -> dict:
    """解析搜索页卡片文案。实测（英文、未翻译）：

        For Lease
        $2.50/SF/MO
        11751 Mississippi
        Office
        3 spaces available
        945 SqFt - 3,668 SqFt
        11751 Mississippi Ave
        Los Angeles, CA 90025
        Request Info

    地址 = 「城市, 州 邮编」行的上一行（街址）+ 该行本身。
    """
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    price = ""
    addr = ""
    use_type = ""
    for i, line in enumerate(lines):
        low = line.lower()
        if not price:
            if "undisclosed" in low and ("rate" in low or "rent" in low):
                price = ""
            elif line.startswith("$"):
                price = _parse_price(line)
        if not use_type and _CARD_USE_RE.fullmatch(line):
            use_type = line
        if addr:
            continue
        m = _CITY_LINE_RE.match(line)
        if m and i > 0:
            addr = _addr_from_line(line, lines[i - 1])
    # 卡片写 "Undisclosed Rate" 只代表「卡片没价格」，不代表详情页没有：
    # 实测 6210 Charlotte Pike 详情页头部同样是 Undisclosed，但套间块里有
    # "Total Monthly Rent $2,500" —— 所以这个标记只用于日志提示，不再阻止开页。
    undisclosed = "undisclosed" in (text or "").lower()
    return {"address": re.sub(r"\s+", " ", addr).strip(" |,"),
            "price": price,
            "area": _parse_area("\n".join(lines)),
            "use_type": use_type,
            "undisclosed": undisclosed and not price}


def _parse_total_pages(page) -> int:
    try:
        pages = page.evaluate(_PAGES_JS) or 0
    except Exception:
        pages = 0
    return max(int(pages), 1)


def _clean_h1(h1: str) -> str:
    """详情页 h1：「17320 Ventura Blvd, Los Angeles, CA 91316 For Lease」→ 地址。"""
    s = re.sub(r"\s+", " ", h1 or "").strip()
    s = re.sub(r"\s+(for lease|for sale|for auction)\s*$", "", s, flags=re.I)
    return s.strip(" |,")


# API 和详情页共用原有 API 单价上限。超限只能标为存疑，不能将单价猜作总价。
_RATE_MAX_YR = 200.0
_RATE_MAX_MO = 20.0
_AMOUNT = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_SIZE_LINE = re.compile(rf"({_AMOUNT})\s*(?:sq\.?\s*ft\.?|sf)", re.I)
_ACRE_LINE = re.compile(rf"{_AMOUNT}\s*(?:acres?|ac\.?)", re.I)
_RENT_LABEL = re.compile(r"^(?:lease rate|base rent|rent)\b\s*:?\s*", re.I)
_QUOTE = re.compile(
    rf"\$\s*({_AMOUNT})\s*(?:/?\s*(sf|sq\.?\s*ft\.?)\s*)?(?:/|per\s+)\s*"
    r"(mo(?:nth(?:ly)?)?|yr|year(?:ly)?)\b", re.I)


def _num(value) -> float | None:
    """只接受明确的正数。区间、占位零、非法分组均不可用。"""
    raw = str(value or "").strip()
    if not re.fullmatch(rf"\$?\s*{_AMOUNT}", raw):
        return None
    amount = float(raw.lstrip("$ ").replace(",", ""))
    return amount if math.isfinite(amount) and amount > 0 else None


def _money(value: float) -> str:
    return f"${value:,.6f}".rstrip("0").rstrip(".")


def _single_value(data: dict, key: str) -> float | None:
    """Crexi 的套间单价也会只给 Min。明确存在区间时不可把端点当成定值。"""
    lo, hi = _num(data.get(key + "Min")), _num(data.get(key + "Max"))
    if lo and hi and lo != hi:
        return None
    return _num(data.get(key)) or (lo if hi or key.startswith("perSqft") else None)


def _plausible_rate(rate: str) -> bool:
    match = _QUOTE.fullmatch((rate or "").strip())
    if not match or not match[2]:
        return False
    amount = _num(match[1])
    limit = _RATE_MAX_MO if match[3].lower().startswith("mo") else _RATE_MAX_YR
    return amount is not None and amount <= limit


def _suite_quote(size: int, prices: dict) -> dict:
    """在同一套间内核对不同计价单位。含费用总单价和基础单价分开比对。"""
    result = _preferred_quote(size, prices)
    conflicts, raw = [], []
    bases, totals, all_in = [], [], []
    for key, suffix, factor, bucket in (
        ("totalMonthly", "MO", 1, totals), ("totalAnnual", "YR", 1 / 12, totals),
        ("perSqftAnnual", "SF/YR", size / 12, bases), ("perSqftMonthly", "SF/MO", size, bases),
        ("totalRateAnnual", "SF/YR", size / 12, all_in),
        ("totalRateMonthly", "SF/MO", size, all_in),
    ):
        amount = _single_value(prices, key)
        if not amount:
            continue
        rate = f"{_money(amount)}/{suffix}"
        raw.append(f"{key}: {rate}")
        # 单价可能仅显示到美分，总价可能四舍五入到整美元。
        precision = max(2, len(str(amount).partition(".")[2])) if "SF/" in suffix else 0
        bucket.append((rate, amount * factor, 0.5 * 10 ** -precision * factor))
    # 同一套间的年、月总价完全相符时，年单价也可能只是已舍入的月单价乘 12。
    # 只有两对年/月字段分别等值、总价反算落在月单价显示精度内，才沿用月单价误差。
    if not all_in and len(bases) == len(totals) == 2:
        annual, monthly_rate = bases
        if (abs(annual[1] - monthly_rate[1]) < 1e-7
                and abs(totals[0][1] - totals[1][1]) < 1e-7
                and abs(monthly_rate[1] - totals[0][1]) < monthly_rate[2]):
            bases = [monthly_rate]
    for group in ([bases, all_in + totals] if all_in else [bases + totals]):
        for rate, monthly, margin in group[1:]:
            original, expected, rounding = group[0]
            if abs(monthly - expected) > rounding + margin + 0.01:
                message = f"套间报价不一致：{original} 折合 {expected:,.2f} 美元/月，{rate} 折合 {monthly:,.2f} 美元/月"
                conflicts.append(message)
    if all_in:
        result["total_rate"] = all_in[0][0]
        result["quoted_total_monthly"] = round((totals or all_in)[0][1], 2)
        if bases:
            result.update(_preferred_quote(size, {k: v for k, v in prices.items() if k.startswith("perSqft")}))
            if all_in[0][1] + all_in[0][2] < bases[0][1] - bases[0][2]:
                conflicts.append("含费用单价低于基础单价")
        else:
            result.update(monthly=None, price_uncertain=True)
    if conflicts:
        result.update(term_conflicts=conflicts, price_uncertain=True)
    if raw:
        result["raw_price"] = "\n".join(raw)
    return result


def _preferred_quote(size: int, prices: dict) -> dict:
    """显示单价与月租必须来自同一字段。先取总价，再按套间面积换算。"""
    rejected = {}
    for key, unit, factor in (
        ("totalMonthly", "MO", 1),
        ("totalAnnual", "YR", 1 / 12),
        ("perSqftMonthly", "SF/MO", size),
        ("perSqftAnnual", "SF/YR", size / 12),
    ):
        amount = _single_value(prices, key)
        if amount is None:
            continue
        rate = f"{_money(amount)}/{unit}"
        if unit.startswith("SF/") and not _plausible_rate(rate):
            if not rejected:
                rejected = {"rate": rate, "monthly": None, "suspected_total": amount}
            continue
        monthly = round(amount * factor, 2)
        if monthly > 0 and math.isfinite(monthly):
            return {"rate": rate, "monthly": monthly, "suspected_total": None}
    result = rejected or {"rate": "", "monthly": None, "suspected_total": None}
    if any(re.search(r"[1-9]", str(v)) for k, v in prices.items()
           if k.startswith(("perSqft", "totalMonthly", "totalAnnual", "unknownRent"))):
        result["price_uncertain"] = True
    return result


def _labeled_text(lines: list, label: str) -> str:
    """支持同一行或紧接下一行，禁止从后续其它字段借值。"""
    for i, line in enumerate(lines):
        match = re.fullmatch(rf"{label}\s*:?\s*(.*)", line, re.I)
        if match:
            return match[1] or (lines[i + 1] if i + 1 < len(lines) else "")
    return ""


def _visible(value) -> str:
    s = str(value or "").strip()
    return "" if re.search(r"[*•]{2,}|^(?:n/?a|unknown|undisclosed|tbd)$", s, re.I) else s


def _availability(text: str) -> str:
    match = re.search(
        r"\b(?:available(?:\s+(?:on|from|date))?|occupancy)\s*:?\s*"
        r"((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.? (?:\d{1,2},? )?\d{4}"
        r"|\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2}|now|immediate(?:ly)?|(?:within )?\d+ (?:days?|weeks?|months?))\b", text, re.I)
    return match[1] if match else ""


def _unit_description(lines: list) -> str:
    """保留本套间的说明，剔除结构化报价和费用，避免把金额字段当作第二份租金。"""
    notes = []
    for i, value in enumerate(lines[1:], 1):
        if re.fullmatch(r"(?:building description|building highlights|listing contacts|similar properties)", value, re.I):
            break
        if (is_fee_label(lines[i - 1]) or _QUOTE.fullmatch(value) or _SIZE_LINE.fullmatch(value)
                or not re.search(r"[a-z]{2,}", value, re.I)):
            continue
        notes.append(value)
    return "\n".join(notes)


def _check_offer(space):
    """卡片和详情合并前，禁止用无条件的 API 数值覆盖详情页列出的前付条件。"""
    _, _, conflicts = offer_conditions(space, space.get("rate") or "", space.get("monthly"))
    if conflicts:
        space.setdefault("term_conflicts", []).extend(conflicts)
        space["price_uncertain"] = True


def _land_space(name, area_raw, price):
    """Crexi 会把 5.18 Acre 另标为 Rentable SqFt 5，不能据此换算或合并报价。"""
    return dict(name=name, size="", area_raw=area_raw, rate="", raw_price=price,
                monthly=None, price_uncertain=True, use_type="Land",
                term_conflicts=[f"土地面积 {area_raw or '单位待核实'}，无可核实的可租平方英尺"])


def _spaces_from_rows(rows: list) -> list:
    """套间块 → [{name, size, rate, monthly}]。

    块结构（实测 Crexi 6210 Charlotte Pike）：
        Space 6210            ← 套间名
        Undisclosed           ← 单价（可以未披露）
        2,000 SqFt            ← 面积
        ...
        Total Monthly Rent
        $2,500                ← 单价未披露时，这里仍有真实月租，必须用上

    只要拿到面积就保留该套间（单价缺失时 monthly=None，交给 pipeline 转人工），
    不再因为「缺单价」整条丢弃——丢弃会让月租为 $2,500 的房源被当成"无套间"。
    """
    spaces = []
    for raw in rows or []:
        if not raw:
            continue
        lines = (raw if isinstance(raw, list) else
                 [ln.strip() for ln in str(raw).splitlines() if ln.strip()])
        if not lines:
            continue
        acreage = next((line for line in lines[1:3] if _ACRE_LINE.fullmatch(line)), "")
        if acreage:
            name = _labeled_text(lines, r"space\s*/\s*unit\b") or lines[0]
            spaces.append(_land_space(name, acreage, raw_quote("\n".join(lines))))
            continue
        size_text = (_labeled_text(lines, r"rentable\s+sqft")
                     or _labeled_text(lines, r"usable\s+sqft"))
        size = _num(re.sub(r"\s*(?:sq\.?\s*ft\.?|sf)$", "", size_text, flags=re.I))
        if not size_text:
            for line in lines[1:]:
                area = _SIZE_LINE.fullmatch(line)
                if area and (size := _num(area[1])):
                    break
        if not size or not size.is_integer():
            continue
        prices, conflicts = {}, []
        for i, line in enumerate(lines):
            label = re.fullmatch(r"total\s+(monthly|annual)\s+rent\b\s*:?\s*(.*)", line, re.I)
            if label:
                value = label[2] or (lines[i + 1] if i + 1 < len(lines) else "")
                key = "total" + label[1].title()
                if _num(prices.get(key)) and _num(value) and _num(prices[key]) != _num(value):
                    conflicts.append(f"套间重复总租金不一致：{prices[key]} / {value}")
                if _num(value) or key not in prices:
                    prices[key] = value
        if len(lines) >= 3 and (summary := _SIZE_LINE.fullmatch(lines[2])) and _num(summary[1]) != size:
            conflicts.append(f"套间展示面积 {lines[2]} 与可租面积 {size:,.0f} SF 不一致")
        for i, line in enumerate(lines[:-1]):
            label = re.fullmatch(r"(Total )?Rate \(Per SqFt/(MO|YR)\)", line, re.I)
            if not label:
                continue
            quote = _QUOTE.fullmatch(lines[i + 1])
            if not quote or not quote[2]:
                continue
            if (label[2].lower() == "mo") != quote[3].lower().startswith("mo"):
                conflicts.append(f"套间单价周期与字段标签不一致：{line} / {lines[i + 1]}")
            key = ("totalRate" if label[1] else "perSqft") + (
                "Monthly" if quote[3].lower().startswith("mo") else "Annual")
            if _num(prices.get(key)) and _num(prices[key]) != _num(quote[1]):
                conflicts.append(f"套间重复单价不一致：{prices[key]} / {quote[1]}")
            prices[key] = quote[1]
        for i, line in enumerate(lines[1:], 1):
            # 仅首行报价、紧随首行面积的报价或租金标签对应的值。防止拿 CAM/停车费当租金。
            if not (i == 1 or (i == 2 and _SIZE_LINE.fullmatch(lines[1]))
                    or _RENT_LABEL.match(line) or _RENT_LABEL.fullmatch(lines[i - 1])):
                continue
            quote = _QUOTE.fullmatch(_RENT_LABEL.sub("", rent_part(line)))
            if not quote:
                if "$" in line:
                    prices["unknownRent"] = line
                continue
            period = "Monthly" if quote[3].lower().startswith("mo") else "Annual"
            key = f"perSqft{period}" if quote[2] else f"total{period}"
            if _num(prices.get(key)) and _num(prices[key]) != _num(quote[1]):
                conflicts.append(f"套间同口径报价不一致：{prices[key]} / {quote[1]}")
            elif not _num(prices.get(key)):
                prices[key] = quote[1]
        result = _suite_quote(int(size), prices)
        if any(re.fullmatch(r"(?i)(?:from|starting at|and up|per (?:desk|person|seat)|[-–—+])", s)
               for s in lines[1:]):
            result.update(monthly=None, price_uncertain=True)
        name = _labeled_text(lines, r"space\s*/\s*unit\b") or lines[0]
        text = "\n".join(lines)
        # “Space 1”是平台序号。仅接受与本套间面积匹配的明确段首名称，忽略组合出租的相邻套间。
        unit = re.search(rf"^(Suite\s+[\w-]+):\s*±?\s*({_AMOUNT})\s*SF\b", text, re.I | re.M)
        if unit and _num(unit[2]) == size and re.fullmatch(r"Space\s+\d+", name, re.I):
            name = unit[1]
        if conflicts:
            result.setdefault("term_conflicts", []).extend(conflicts)
            result["price_uncertain"] = True
        result.update(name=name, size=str(int(size)), raw_price=raw_quote(text),
                      description=_unit_description(lines),
                      use_type=_visible(_labeled_text(lines, r"space subtype\b")),
                      available_date=_availability(text),
                      lease_status=_labeled_text(lines, r"(?:space )?status\b"))
        _check_offer(result)
        spaces.append(result)
    return spaces


# Crexi 平台占位联系方式：免费账号"View phone number"给的是平台统一转接号
# 888-273-0423，邮箱是平台 support 邮箱——都不是经纪人真实联系方式，
# 必须过滤（否则跨源交叉查询永远被这个假"命中"短路，LoopNet 真号查不到）
_PLATFORM_PHONE_DIGITS = {"8882730423"}


def _is_real_phone(v) -> bool:
    """格式合法且不是 Crexi 平台统一转接号。"""
    s = str(v or "").strip()
    if not re.match(r"^[\d\s()+.\-]{7,}$", s):
        return False
    digits = re.sub(r"\D", "", s)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return (bool(re.fullmatch(r"[2-9]\d{2}[2-9]\d{6}", digits))
            and digits not in _PLATFORM_PHONE_DIGITS and len(set(digits)) > 1)


def _is_real_email(v) -> bool:
    """拒绝打码地址、平台域名及其子域名。"""
    s = str(v or "").strip().lower()
    if not re.fullmatch(r"[\w.+%-]+@[\w.-]+\.[a-z]{2,}", s):
        return False
    local, domain = s.split("@")
    return (not re.fullmatch(r"x{3,}", local)
            and domain != "crexi.com" and not domain.endswith(".crexi.com"))


def _broker_contact(brokers, brokerage="") -> dict:
    """选用一张资料最全的经纪人名片。只保留与该人绑定的联络方式。"""
    best = {"agent": brokerage, "phone": "", "email": ""}
    best_score = -1
    options = []
    numbers_by_name = {}
    owners = {}
    for broker in brokers or []:
        if isinstance(broker, str):
            broker = {"name": broker}
        if not isinstance(broker, dict):
            continue
        name = str(broker.get("name") or "").strip()
        company = str(broker.get("brokerage") or brokerage).strip()
        if not name:
            if not best["agent"]:
                best["agent"] = company
            continue
        phones = [broker.get("phone"), broker.get("phoneNumber")]
        emails = [broker.get("email"), broker.get("emailAddress")]
        for values, key in ((phones, "phones"), (emails, "emails")):
            extra = broker.get(key)
            values.extend(extra if isinstance(extra, (list, tuple)) else [extra])
        numbers = {_phone_key(str(p).strip()): str(p).strip() for p in phones if _is_real_phone(p)}
        numbers.pop("", None)
        numbers_by_name.setdefault(name.casefold(), set()).update(numbers)
        for number in numbers:
            owners.setdefault(number, set()).add((name.casefold(), company.casefold()))
        email = next((e.strip() for e in emails if isinstance(e, str) and _is_real_email(e)), "")
        options.append((name, company, numbers, email))
    for name, company, numbers, email in options:
        phone = ""
        if numbers and len(numbers_by_name[name.casefold()]) == 1 and len(owners[next(iter(numbers))]) == 1:
            phone = next(iter(numbers.values()))
        score = 2 * bool(phone) + bool(email)
        if score > best_score:
            best = {"agent": f"{name}（{company}）" if company else name,
                    "phone": phone, "email": email}
            if company:
                best["brokerage"] = company
            best_score = score
    return best


def _listing_id(url: str) -> str:
    match = re.match(r"^https?://(?:www\.)?crexi\.com/lease/properties/(\d+)(?:[/?#]|$)",
                     str(url), re.I)
    return match[1] if match else ""


def _text_brokers(section: str) -> list:
    """仅识别具名名片中紧邻姓名/执照的联系方式，忽略页脚与同页其他经纪人。"""
    result = []
    cards = re.split(r"(?im)^View Profile\s*$", section)
    for index, card in enumerate(cards):
        lines = [s.strip() for s in card.splitlines() if s.strip()]
        if not lines or not re.fullmatch(r"[^\W\d_][^\d@•*]{1,80}", lines[0]) or " " not in lines[0]:
            continue
        person = {"name": lines[0], "phones": []}
        # Crexi 的 LIC: 与编号可能分两行。八位加州执照须按文本保留首位 0。
        start = 2 if lines[1:2] == ["PRO"] else 1
        if lines[start:start + 1] == ["LIC:"] and len(lines) > start + 1:
            lines[start:start + 2] = ["LIC: " + lines[start + 1]]
        if start < len(lines) and lines[start].startswith("LIC:"):
            license_match = re.fullmatch(r"LIC:\s*((?:[A-Z]{2} )?[A-Z]{0,3}[0-9]{5,9})", lines[start])
            if not license_match:
                result.append(person)
                continue
            person["broker_license"] = license_match[1]
            start += 1
        # 两行掩码后、View Profile 之前的公司只属于当前名片，不借用相邻经纪人的公司。
        if (index < len(cards) - 1 and len(lines) == start + 3
                and re.fullmatch(r"[•*(). \d-]+", lines[start]) and re.search(r"[•*]{2}", lines[start])
                and re.search(r"[•*]{2,}@", lines[start + 1])
                and re.fullmatch(r"[^@•*]{2,120}", lines[-1])):
            person["brokerage"] = lines[-1]
        for line in lines[start:start + 8]:
            if re.fullmatch(r"PRO|LIC:|[A-Z]{2}(?: [A-Z]{2})? [A-Z0-9-]+|.*[•*]{2,}.*", line):
                continue
            if _is_real_phone(line):
                person["phones"].append(line)
            elif _is_real_email(line):
                person["email"] = line
            else:
                break
        result.append(person)
    return result


_SF_UNIT = r"(?:sq\.?\s*ft\.?|sf|square\s+feet)"
_BUILDING_LABEL = rf"(?:total\s+)?building\s+(?:{_SF_UNIT}|(?:area|size)(?:\s*\({_SF_UNIT}\))?)"


def _building_value(label, value):
    """数值和标签至少有一处明确平方英尺，数量、英亩和其它单位均不能代入。"""
    label = str(label).strip().rstrip(":").strip()
    if not re.fullmatch(_BUILDING_LABEL, label, re.I):
        return None
    match = re.fullmatch(rf"({_AMOUNT})\s*({_SF_UNIT})?", str(value).strip(), re.I)
    if not match or not (match[2] or re.search(rf"{_SF_UNIT}\)?$", label, re.I)):
        return None
    amount = _num(match[1])
    return int(amount) if amount and amount.is_integer() else None


def _detail_building(info, lines):
    # 结构化面积标签配对失败时，禁止从扁平正文跨行补值；其它字段不影响正文读取。
    rows = list(info.get("building_rows") or [])
    unpaired = {str(label).strip().rstrip(":").casefold() for label, raw in rows if not raw}
    if "building_rows" not in info:
        rows.append(("Building Area", info.get("building")))  # 旧数据须自带 SF 单位。
    for i, line in enumerate(lines):
        match = re.fullmatch(rf"({_BUILDING_LABEL})(?:(?:\s*:\s*|\s+)(.*))?", line, re.I)
        if match and match[1].casefold() not in unpaired:
            rows.append((match[1], match[2] or (lines[i + 1] if i + 1 < len(lines) else "")))
    return _building_values(rows)


def _building_values(rows):
    values = {value for label, raw in rows if (value := _building_value(label, raw))}
    if len(values) > 1:
        return None, "整栋面积字段不一致：" + " / ".join(f"{v:,} SF" for v in sorted(values))
    return next(iter(values), None), ""


def _building_check(space, building):
    if building:
        space["building_sf"] = building
        if space["size"] and int(space["size"]) > building:
            space.setdefault("term_conflicts", []).append(
                f"套间面积 {int(space['size']):,} SF 超过整栋面积 {building:,} SF")
            space["price_uncertain"] = True


def parse_detail_text(text: str, url: str, *, dom=None) -> dict:
    """实时详情与存档文本共用解析；只在挂牌本身的内容区间取证。"""
    info = dom or {}
    text = re.split(r"(?im)^Similar Properties\s*$", (text or "").replace("\r\n", "\n"), maxsplit=1)[0]
    # 页面导航也可能出现同一标题，只有末尾的挂牌联系人区块才与名片对应。
    body, _, contacts = text.partition("Listing Contacts")
    if "Listing Contacts" in contacts:
        body, _, contacts = text.rpartition("Listing Contacts")
    header, _, details = body.partition("Building Details")
    summary, _, units = details.partition("\nSpaces\n")
    summary_lines = [s.strip() for s in summary.splitlines() if s.strip()]
    building, building_conflict = _detail_building(info, summary_lines)
    use_type = _visible(_labeled_text(summary_lines, r"property type\b"))
    available = _availability(summary)
    raw_rows = info.get("spaces") or []
    # 全文含套间表头和展开信息。按 Space / Unit 锚点识别起点，避免把说明或相邻挂牌当套间。
    rows = re.findall(
        r"(?im)^([^\n]+\n[^\n]+\n[^\n]+(?:SqFt|SF|Acres?|AC\.?)\s*\nSpace / Unit\n.*?)"
        r"(?=^(?:Request Floorplan|View Floorplan|Request Tour|Building description)\s*$"
        r"|^[^\n]+\n[^\n]+\n[^\n]+(?:SqFt|SF|Acres?|AC\.?)\s*\nSpace / Unit\n|\Z)", units, re.S)
    selected_rows = rows if rows and len(rows) >= len(raw_rows) else raw_rows
    spaces = _spaces_from_rows(selected_rows)
    for space in spaces:
        _building_check(space, building)
        if building_conflict:
            space.setdefault("term_conflicts", []).append(building_conflict)
            space["price_uncertain"] = True
        space["use_type"] = space.get("use_type") or use_type
        space["available_date"] = space.get("available_date") or available
    if len(spaces) == len(selected_rows) == 1:
        space = spaces[0]
        available = space["available_date"] or _availability(details)
        space["available_date"] = available
        # 仅收明确租约说明。其它描述中的金额可能是售价或邻近项目投资额。
        for line in details.partition("Building description")[2].splitlines():
            if re.match(r"^Asking\s+\$", line, re.I) and re.search(r"\b(?:NNN|CAM)\b", line, re.I):
                space["raw_price"] += "\n" + line[:240]
    name = re.search(r"(?im)^Listed by ([^\n]+)", header)
    company = (info.get("brokerage") or (name[1] if name else "")).strip()
    visible = _text_brokers(contacts)
    cards = []
    for item in info.get("brokers") or []:
        if not isinstance(item, (dict, str)):
            continue
        card = dict(item) if isinstance(item, dict) else {"name": item}
        name = str(card.get("name") or "").strip().casefold()
        same = [p for p in visible if p["name"].casefold() == name]
        if len(same) == 1:
            if same[0].get("brokerage") and not card.get("brokerage"):
                card["brokerage"] = same[0]["brokerage"]
            values = card.get("phones")
            card["phones"] = [*(values if isinstance(values, (list, tuple)) else [values]), *same[0]["phones"]]
            if not card.get("email"):
                card["email"] = same[0].get("email")
        cards.append(card)
    broker = _broker_contact(cards or visible, company)
    selected = broker["agent"].split("（", 1)[0].strip().casefold()
    matching = [p for p in visible if p["name"].casefold() == selected]
    if len(matching) == 1 and matching[0].get("broker_license"):
        person = matching[0]
        if (not person.get("brokerage") or
                person["brokerage"].casefold() == broker.get("brokerage", "").casefold()):
            broker["broker_license"] = person["broker_license"]
    elif len(matching) > 1 and len({p.get("broker_license") for p in matching}) > 1:
        broker.update(identity_conflict=True, phone="", email="")
    h1 = re.search(r"(?im)^(\d[^\n]+ For Lease)\s*$", header)
    addr = _clean_h1(info.get("h1") or (h1[1] if h1 else ""))
    if not re.search(r"\d", addr):
        addr = ""
    primary = re.search(r"(?im)^(\$[^\n]+|Undisclosed Rate)\s*$", header)
    price = (info.get("price") or (primary[1] if primary else "")).strip()
    quote = _QUOTE.fullmatch(price)
    return {
        "address": addr, "price": price, "raw_price": price, **broker, "area": "",
        "building_area": str(building or ""), "building_sf": building, "use_type": use_type,
        "available_date": available, "contact_form": bool(info.get("contact_form")),
        "contact_hidden": bool(re.search(r"View (?:phone number|email)|[•*]{3,}[-@]", header + contacts, re.I)),
        "contact_action": "Request Info" if "Request Info" in header else "",
        "price_uncertain": not quote or bool(quote[2]) or not _num(quote[1])
                           or bool(spaces and all(not s["size"] for s in spaces)),
        "undisclosed": "undisclosed" in price.lower(), "listing_url": url, "spaces": spaces,
        "term_conflicts": spaces[0].get("term_conflicts", []) if len(spaces) == 1 else (
            [building_conflict] if building_conflict else []),
    }


def _detail_candidate(page, url: str) -> dict:
    """已打开的详情页 → 候选（地址/价格/经纪人/面积/套间表）。"""
    expected = _listing_id(url)
    if not expected or _listing_id(page.url) != expected:
        return {}
    try:
        info = page.evaluate(_DETAIL_JS) or {}
    except Exception:
        info = {}
    return parse_detail_text(info.get("text", ""), url, dom=info)


def _search_candidates_html(city: str, state: str, price_min: int, price_max: int,
                            limit: int = 60, tag: str = "search", page: int = 1) -> dict:
    """（旧实现，仅作接口失效时的兜底）按城市/州搜索 Crexi 出租房源。

    价格区间不交给 Crexi 的筛选项：它的 rate 过滤是「每平方英尺」口径，
    和 SOP 的「每月总租金」不是一回事。这里保持与 LoopNet 相同的做法——
    搜索页只按 城市/州 取候选，月租是否达标由 pipeline 统一判定。
    """
    from ..store import listing_key
    page_no = max(int(page or 1), 1)
    url = _search_url(city, state, page_no)
    shot_path = ""
    pg = None
    try:
        pg = browser.new_page()
        # 卡片渲染时间波动大（实测 5~10s，固定 7s 空等会拿到空页误判"无候选"）：
        # 先短等，再轮询等卡片真的出现（最多 24s），出现即走 —— 比固定空等更稳也更快
        response = open_page(pg, url, client=browser, wait=2000)
        error = check_response("Crexi", response)
        if error:
            return error
        if not _office_search_context(pg.url, city, state):
            return {"status": "fail", "retryable": True, "candidates": [],
                    "screenshot": "", "total_pages": 0, "message": "Crexi 重定向后丢失 Office 筛选"}
        cards: list = []
        for _ in range(12):
            cards = pg.evaluate(_CARDS_JS) or []
            if cards:
                break
            pg.wait_for_timeout(2000)
        shot_path = card_capture.shot(browser.shot, pg, f"{tag}_crexi")
        body = pg.evaluate("() => document.body.innerText")
        low = (body or "").lower()
        if any(k in low for k in _BLOCK_KEYWORDS):
            return {"status": "fail", "blocked": True, **verification_fields(low),
                    "message": "Crexi 搜索页访问受限",
                    "candidates": [], "screenshot": shot_path or "", "total_pages": 0}
        not_found = ("/404" in (pg.url or "")) or any(k in low for k in _NOT_FOUND_KEYWORDS)
        if not_found:
            if page_no == 1:
                return {"status": "warn",
                        "message": f"Crexi 找不到 {city}, {state} 的搜索结果：城市需填具体城市名"
                                   f"（如 Los Angeles），州填两位缩写（如 CA）",
                        "candidates": [], "screenshot": shot_path or "",
                        "total_pages": 0, "not_found": True}
            return {"status": "warn",
                    "message": f"Crexi 第 {page_no} 页不存在（已超出真实总页数）",
                    "candidates": [], "screenshot": shot_path or "",
                    "total_pages": max(page_no - 1, 0), "not_found": True}
        cards = pg.evaluate(_CARDS_JS) or []
        total_pages = _parse_total_pages(pg) if cards else 0
        page_verified = parse_qs(urlsplit(pg.url).query).get("page", ["1"]) == [str(page_no)]
    except Exception as e:
        browser.note_navigation_error(e)
        return {"status": "fail", "retryable": "timeout" in type(e).__name__.lower(),
                "message": "Crexi 搜索页读取失败", "candidates": [],
                "screenshot": shot_path or "", "total_pages": 0}
    finally:
        if pg is not None:
            browser.safe_close(pg)

    candidates, seen = [], set()
    skipped = []
    outside = 0
    for c in cards:
        parsed = _parse_card_text(c.get("text", ""))
        addr = parsed["address"]
        if not addr:
            if page_verified and not c.get("mixed") and _listing_id(c.get("url")):
                skipped.append(c["url"])
                card_capture.missing(c["url"], c)
            continue
        if CITY_STATE_ZIP.search(addr) and not matches_location(addr, city, state):
            outside += 1
            continue
        key = listing_key(addr)
        if key in seen:
            continue
        seen.add(key)
        candidates.append({
            "address": addr,
            "price": parsed["price"],
            "raw_price": raw_quote(c.get("text") or ""),
            "price_uncertain": True,  # 列表面积与单价未必属于同一套间
            "agent": "",
            "phone": "",
            "email": "",
            "area": parsed["area"],
            "undisclosed": parsed.get("undisclosed", False),
            "listing_url": c["url"],
        })
        if len(candidates) >= limit:
            break
    msg = (f"Crexi 第 {page_no}/{total_pages or '?'} 页采集到 {len(candidates)} 个候选房源"
           f"（区间 ${price_min}-${price_max}/月，价格稍后逐条判定）"
           if candidates else
           f"Crexi 第 {page_no} 页未解析到候选地址（卡片结构可能变化，已留档搜索页截图）")
    if cards and outside == len(cards):
        return {"status": "warn", "message": f"Crexi 第 {page_no} 页仅有异地挂牌，排除 {outside} 条",
                "filtered": True, "candidates": [], "screenshot": shot_path or "", "total_pages": total_pages}
    return {"status": "pass" if candidates else "fail", "message": msg, "retryable": not candidates,
            **card_capture.missing_fields(skipped, address_only=not candidates),
            "candidates": candidates, "screenshot": shot_path or "",
            "total_pages": total_pages if candidates else 0}


# ---------------------------------------------------------------------------
# 搜索页改走 Crexi 自己的 JSON 接口（api.crexi.com/universal-search/v2/search）
#
# 为什么必须换（实测 Louisville, KY）：
#   * 搜索页是「地图 + 列表」布局，DOM 里只渲染首屏 8 张卡片，滚动 window /
#     mouse.wheel 都不会加载更多 → 400 条房源我们只看到 8 条，而且总页数
#     也只能从懒渲染的分页条里读到 2 页，最后误报"共 2 页已全部遍历"
#   * 卡片文案只有 $/SF 单价，没有月租
#   * 接口一次给 60 条，每条自带 leaseRateRange.totalMonthly（"$1,200.14"）
#     与 leaseDetails[].leaseRate.totalMonthly（$1,995.00 这种），
#     月租直接可读 —— 判价根本不用开详情页
# ---------------------------------------------------------------------------
_SEARCH_API = "https://api.crexi.com/universal-search/v2/search"
_API_PAGE_SIZE = 60
_API_FETCH_SECONDS = 25.0

_API_FETCH_JS = r"""
async ([url, payload, timeoutMs]) => {
    const controller = new AbortController();
    let timer;
    const expired = new Promise((_, reject) => {
        timer = setTimeout(() => {
            reject(new Error("Crexi API timeout"));
            controller.abort();
        }, timeoutMs);
    });
    try {
        const request = async () => {
            const r = await fetch(url, {method: "POST", signal: controller.signal,
                headers: {"content-type": "application/json", "accept": "application/json"},
                body: JSON.stringify(payload)});
            // 已明确拒绝时无需等待正文，避免正文超时掩盖状态码。
            const login = r.url && /\/(?:login|log-in|sign-in|signin)(?:\/|$)/i.test(new URL(r.url).pathname);
            if ([401, 403, 429].includes(r.status) || login) {
                const denied = {status: r.status, text: ""};
                if (login) denied.auth_required = true;
                const retryAfter = r.headers?.get("retry-after");
                if (retryAfter) denied.retry_after = retryAfter;
                if (r.headers?.get("cf-mitigated") === "challenge") denied.requires_verification = true;
                controller.abort();
                return denied;
            }
            return {status: r.status, text: await r.text()};
        };
        return await Promise.race([request(), expired]);
    } finally {
        clearTimeout(timer);
    }
}
"""

_api_tls = threading.local()


class _ApiBlocked(RuntimeError):
    def __init__(self, http_status=None, retry_after=None, *, auth_required=False, requires_verification=False):
        super().__init__()
        self.http_status = http_status
        self.retry_after = retry_after
        self.auth_required = auth_required or http_status == 401
        self.requires_verification = requires_verification


def _api_remaining_ms(deadline):
    if browser.stop_requested():
        raise RuntimeError("任务已停止")
    remaining = deadline - time.monotonic()
    outer = browser._read_remaining()
    if outer is not None:
        remaining = min(remaining, outer)
    if remaining < 0.001:
        raise browser.ReadDeadlineExceeded("Crexi 接口读取超时")
    return int(remaining * 1000)


def _api_ready(pg):
    url = urlsplit(pg.url or "")
    host = url.hostname or ""
    if url.scheme != "https" or not (host == "crexi.com" or host.endswith(".crexi.com")):
        raise RuntimeError("Crexi 页面跳转至非预期域名")
    title = (pg.title() or "").lower()
    return not any(keyword in title for keyword in _BLOCK_KEYWORDS)


def _open_api_page(pg, deadline, settle_ms):
    response = browser.goto_retry(pg, _BASE, timeout=min(60000, _api_remaining_ms(deadline)),
                                  wait=0, retries=0, return_response=True, wait_until="commit")
    fields = response_fields(response)
    if fields.get("http_status") in (401, 403, 429) or fields.get("auth_required"):
        raise _ApiBlocked(**fields)
    if not response or not 200 <= response.status < 300:
        raise RuntimeError("Crexi 主页未成功响应")
    pg.wait_for_load_state("domcontentloaded", timeout=_api_remaining_ms(deadline))
    for wait in [settle_ms] + [1500] * 8:
        pg.wait_for_timeout(min(wait, _api_remaining_ms(deadline)))
        _api_remaining_ms(deadline)
        if _api_ready(pg):
            return
    raise _ApiBlocked(requires_verification=True)


def _discard_api_page(pg):
    cache = getattr(_api_tls, "cache", None)
    if cache and cache.get("pg") is pg:
        cache["pg"] = None
    browser.safe_close(pg)


def _api_page():
    """返回当前线程专属的 Crexi API 页面。

    Playwright Sync API 的 Page 不能跨线程共享；模块级缓存会把旧任务线程的
    Page 带到新任务，或把对象带入 Uvicorn 的 asyncio 线程，触发 Sync API 报错。
    """
    cache = getattr(_api_tls, "cache", None) or {}
    version = proxy_runtime.generation()
    pg = cache.get("pg")
    # 复用同一个 tab 发接口请求；必须停在 crexi.com 域名并通过挑战。
    if pg is not None:
        try:
            if cache.get("version") == version and not pg.is_closed() and _api_ready(pg):
                return pg
        except Exception:
            pass
        _discard_api_page(pg)
    deadline = time.monotonic() + 75  # 原导航 60 秒 + 首次渲染和页面验证等待
    _api_remaining_ms(deadline)
    pg = browser.new_page()
    try:
        _open_api_page(pg, deadline, 2500)
    except Exception:
        _discard_api_page(pg)
        raise
    _api_tls.cache = {"pg": pg, "version": version}
    return pg


def _item_spaces(item: dict) -> list:
    """将接口 leaseDetails 中每条可用面积与该套间自己的报价配对。"""
    out = []
    building, use_type, available, building_conflict = _api_metadata(item)
    for i, d in enumerate(item.get("leaseDetails") or [], 1):
        if not isinstance(d, dict):
            continue
        name = str(d.get("spaceName") or d.get("name") or f"套间 {i}")
        subtype = _visible(d.get("spaceSubtype"))
        lr = d.get("leaseRate") if isinstance(d.get("leaseRate"), dict) else {}
        # 只核对本套间，不能拿楼盘总占地面积覆盖其中的办公室。
        acres = _single_value(d, "rentableAcres")
        units = [str(d[k]).strip() for k in ("areaUnit", "sizeUnit") if str(d.get(k) or "").strip()]
        if (acres or _num(d.get("rentableAcresMin")) or _num(d.get("rentableAcresMax"))
                or (units and all(re.fullmatch(r"acres?|ac\.?", unit, re.I) for unit in units))
                or ((subtype or use_type).casefold() == "land" and not units)):
            area_raw = f"{acres} Acres" if acres else ""
            out.append(_land_space(name, area_raw, _range_quote(lr)))
            continue
        if any(not re.fullmatch(_SF_UNIT, unit, re.I) for unit in units):
            raw = f"{d.get('rentableSqft') or ''} {' / '.join(units)}".strip()
            out.append(dict(name=name, size="", area_raw=raw, rate="", raw_price=_range_quote(lr),
                            monthly=None, price_uncertain=True, use_type=subtype or use_type,
                            term_conflicts=[f"可租面积单位非平方英尺或存在冲突：{raw}"]))
            continue
        size = _single_value(d, "rentableSqft")
        if not size or not size.is_integer():
            continue
        space = {
            "name": name,
            "size": str(int(size)),
            "description": str(d.get("spaceDescription") or d.get("description") or ""),
            "use_type": subtype or use_type,
            "available_date": _visible(d.get("availableOn") or d.get("availableDate")) or available,
            **_suite_quote(int(size), lr),
        }
        _building_check(space, building)
        if building_conflict:
            space.setdefault("term_conflicts", []).append(building_conflict)
            space.update(monthly=None, price_uncertain=True)
        _check_offer(space)
        out.append(space)
    return out


def _api_metadata(item):
    units = [str(item.get(k) or "").strip() for k in ("buildingAreaUnit", "buildingSizeUnit")]
    building, conflict = None, ""
    if all(not unit or re.fullmatch(_SF_UNIT, unit, re.I) for unit in units):
        building, conflict = _building_values(
            ("Building SqFt", item.get(k)) for k in ("totalBuildingSqft", "buildingSqft"))
    use_type = item.get("propertyType") or item.get("propertyTypes")
    if isinstance(use_type, list):
        use_type = ", ".join(v for v in use_type if isinstance(v, str))
    return (building,
            _visible(use_type) if isinstance(use_type, str) else "",
            _visible(item.get("availableOn") or item.get("availableDate")), conflict)


def _range_quote(rng: dict) -> str:
    """保留挂牌区间及单侧上下限，不能把其中一个端点当成套间报价。"""
    quotes = []
    for field, unit in (("totalMonthly", "/MO"), ("perSqftAnnual", "/SF/YR"),
                        ("perSqftMonthly", "/SF/MO")):
        lo, hi = _num(rng.get(field + "Min")), _num(rng.get(field + "Max"))
        if lo and hi and lo != hi:
            quotes.append(f"{_money(lo)}–{_money(hi)}{unit}")
        elif bool(lo) != bool(hi):
            quotes.append(f"{'From' if lo else 'Up to'} {_money(lo or hi)}{unit}")
    return "\n".join(quotes)


def _candidate_from_item(item: dict) -> dict:
    """接口 item → pipeline 候选结构（地址/月租/面积/经纪人/套间表/详情页链接）。"""
    addrs = item.get("address") or []
    addr = (addrs[0].get("fullAddress") if addrs and isinstance(addrs[0], dict) else "") or ""
    broker = _broker_contact(item.get("brokers"))
    building, use_type, available, building_conflict = _api_metadata(item)
    spaces = _item_spaces(item)
    rng = item.get("leaseRateRange")
    rng = rng if isinstance(rng, dict) else {}
    total_monthly = _single_value(rng, "totalMonthly")
    per_sf = _single_value(rng, "perSqftAnnual")
    per_sf_month = _single_value(rng, "perSqftMonthly")
    priced = [s for s in spaces if s["monthly"] and not s.get("price_uncertain")]
    area = min(priced, key=lambda s: s["monthly"])["size"] if priced else ""
    ms = sorted({s["monthly"] for s in priced})
    price = ""
    if ms:
        price = _money(ms[0]) + (f"–{_money(ms[-1])}" if len(ms) > 1 else "") + "/月"
    elif total_monthly:
        price = f"{_money(total_monthly)}/月"
    elif per_sf:
        price = f"{_money(per_sf)}/SF/YR"
    elif per_sf_month:
        price = f"{_money(per_sf_month)}/SF/MO"
    suite_raw = spaces[0].get("raw_price") if len(spaces) == 1 else ""
    raw = suite_raw or (price if priced else _range_quote(rng) or price)

    # 接口的 id 带类型前缀（"lease-1257003"），详情页路由只认纯数字：
    # 直接用会拼成 /lease/properties/lease-1257003/... → Crexi 把它当搜索词，
    # 跳到一个 0 结果的搜索页（实测绘图上就是 "Lease 1257003 0 Properties"）
    pid, slug = str(item.get("id") or ""), item.get("urlSlug") or ""
    m = re.search(r"(\d+)\s*$", pid)
    pid = m.group(1) if m else pid
    url = f"{_BASE}/lease/properties/{pid}/{slug}" if pid.isdigit() and slug else ""

    return {
        "address": addr,
        "price": price,
        **broker,
        "area": area,
        "building_sf": building, "use_type": use_type, "available_date": available,
        "term_conflicts": spaces[0].get("term_conflicts", []) if len(spaces) == 1 else (
            [building_conflict] if building_conflict else []),
        "raw_price": raw,
        "undisclosed": not bool(raw),
        "price_uncertain": bool(building_conflict) or not bool(priced or total_monthly)
                           or bool(spaces and all(not s["size"] for s in spaces)),
        "listing_url": url,
        "spaces": spaces,
    }


def _api_fetch(pg, payload: dict) -> dict:
    # 页内请求、正文读取和最多一次重载共用截止时刻。外层若有更短的预算，始终优先。
    deadline = time.monotonic() + _API_FETCH_SECONDS
    last: dict = {}
    for attempt in range(2):
        timeout_ms = _api_remaining_ms(deadline)
        try:
            last = pg.evaluate(_API_FETCH_JS, [_SEARCH_API, payload, timeout_ms]) or {}
        except Exception as e:
            if "Crexi API timeout" in str(e):
                raise browser.ReadDeadlineExceeded("Crexi 接口读取超时") from e
            if browser.note_navigation_error(e):
                raise
            last = {"status": 0, "text": ""}
        if last.get("auth_required"):
            raise _ApiBlocked(last.get("status"), last.get("retry_after"), auth_required=True)
        if last.get("status") in (401, 403, 429):
            return last
        if last.get("status") == 200 and last.get("text"):
            # 只检查 HTML 文档开头；JSON 房源描述中的同名词句不是验证证据。
            prefix = last["text"][:4096]
            if re.match(r"^[\s\ufeff]*(?:<!doctype\s+html|<html)(?:\s|>)", prefix, re.I):
                flags = verification_fields(prefix)
                if flags:
                    raise _ApiBlocked(200, **flags)
            _api_remaining_ms(deadline)
            return last
        _api_remaining_ms(deadline)
        if attempt:
            break
        # 页内 fetch 失败多半是页面被挑战页顶掉/跨域 → 重建一次页面上下文再试
        try:
            _open_api_page(pg, deadline, 5000)
        except Exception:
            _discard_api_page(pg)
            raise
    if not last.get("status") or last.get("status") == 200:
        raise RuntimeError("Crexi 接口未读取到完整响应")
    return last


def _api_failure(exc):
    blocked = isinstance(exc, _ApiBlocked)
    fields = {}
    if blocked:
        message = "Crexi 接口页面验证未通过"
        if exc.auth_required:
            fields["auth_required"] = True
            message = "Crexi 接口需要登录"
        if exc.requires_verification:
            fields["requires_verification"] = True
        if exc.http_status == 200:
            fields["http_status"] = 200
        if isinstance(exc.http_status, int) and exc.http_status in (401, 403, 429):
            fields["http_status"] = exc.http_status
            message = f"Crexi 接口访问受限，HTTP {exc.http_status}"
            if isinstance(exc.retry_after, str) and exc.retry_after:
                fields["retry_after"] = exc.retry_after
    elif browser.note_navigation_error(exc):
        message = "Crexi 网络连接失败"
    elif isinstance(exc, (browser.ReadDeadlineExceeded, TimeoutError)):
        message = "Crexi 接口读取超时，待重试"
    else:
        message = "Crexi 接口读取失败，待重试"
    return {"status": "fail", "blocked": blocked, "retryable": not blocked, "message": message,
            "candidates": [], "screenshot": "", "total_pages": 0, **fields}


def _office_filters(payload):
    """只采信搜索页实际发出的 Office 类型条件，不猜测私有 API 字段名。"""
    def office(value):
        if isinstance(value, str):
            return value.casefold() == "office"
        if isinstance(value, list):
            return len(value) == 1 and office(value[0])
        if isinstance(value, dict):
            if len(value) != 1 or str(next(iter(value))).casefold() != "office":
                return False
            subtypes = next(iter(value.values()))
            return (subtypes is True or isinstance(subtypes, list) and all(
                isinstance(s, str) and s.casefold() not in {"retail", "industrial", "land", "restaurant"}
                for s in subtypes))
        return False

    filters = payload.get("filters") if isinstance(payload, dict) else None
    if not isinstance(filters, dict):
        return {}
    return {k: deepcopy(v) for k, v in filters.items()
            if k != "address" and ("type" in k.casefold() or "property" in k.casefold())
            and isinstance(v, dict) and str(v.get("mode", "")).casefold() == "include"
            and any(v.get(name) for name in ("values", "structuredValues"))
            and all(office(v[name]) for name in ("values", "structuredValues") if v.get(name))}


def _api_search(pg, city: str, state: str, page_no: int, size: int) -> dict:
    payload = {
        "excludeFilters": [], "excludeSort": [], "ids": [], "boundingBox": None,
        "filters": {"address": {"mode": "Include",
                                "structuredValues": [f"{city}, {state}"],
                                "type": "Plain", "values": []}},
        "from": (page_no - 1) * size, "searchTypes": ["Lease"], "size": size,
        "sorting": {"searchAttributes.crexiSearchRank": "Descending",
                    "listingAttributes.dateActivated": "Descending"},
    }
    # 2026-12-22 已从官网实际成功请求核实，不再额外导航探测筛选。
    payload["filters"]["propertyAttributes.type"] = {
        "mode": "Include", "structuredValues": ["Office"], "type": "Plain", "values": [],
    }
    return _api_fetch(pg, payload)


def search_candidates(city: str, state: str, price_min: int, price_max: int,
                      limit: int = 60, tag: str = "search", page: int = 1) -> dict:
    """按城市/州采集 Crexi 出租房源（走官方 JSON 接口，一页 60 条）。

    接口不可用时尝试旧搜索页；明确限流或访问被拒时停止。
    """
    import json as _json
    from ..store import listing_key

    page_no = max(int(page or 1), 1)
    size = _API_PAGE_SIZE
    try:
        pg = _api_page()
        res = _api_search(pg, city, state, page_no, size)
    except Exception as e:
        return _api_failure(e)
    if res.get("status") in (401, 403, 429):
        return _api_failure(_ApiBlocked(res["status"], res.get("retry_after"),
                                        requires_verification=res.get("requires_verification")))
    if not res.get("status"):
        return _api_failure(RuntimeError("接口无响应"))
    if res.get("status") != 200:
        fb = _search_candidates_html(city, state, price_min, price_max,
                                     limit=limit, tag=tag, page=page_no)
        fb["message"] = f"（接口返回 {res['status']}，已回退搜索页解析）" + fb.get("message", "")
        return fb

    def incomplete(reason):
        return {"status": "fail", "retryable": True, "candidates": [], "screenshot": "",
                "total_pages": 0, "message": f"Crexi 接口第 {page_no} 页{reason}，无法确认本页结果"}

    try:
        data = _json.loads(res.get("text") or "{}")
    except (TypeError, ValueError):
        return incomplete("响应不是有效 JSON")
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return incomplete("缺少有效挂牌列表")
    items = data["items"]
    if "filters" in data and "propertyAttributes.type" not in _office_filters(data):
        return incomplete("未确认 Office 筛选回执")
    count = data.get("totalCount")
    total = int(count) if re.fullmatch(r"[0-9]{1,18}", str(count)) else None
    total_pages = math.ceil(total / size) if total else 0
    if not items:
        if total is None or page_no <= total_pages or (page_no > 1 and total == 0):
            return incomplete("返回空列表，总数缺失或与页码不符")
        return {"status": "warn", "not_found": True, "total_pages": total_pages,
                "message": f"Crexi 第 {page_no} 页无结果（共 {total} 条 / {total_pages} 页）",
                "candidates": [], "screenshot": ""}
    if total is not None and page_no > total_pages:
        return incomplete("返回挂牌与总数不符")
    outside = 0
    candidates, seen = [], set()
    skipped = []
    for it in items:
        if not isinstance(it, dict) or not isinstance(it.get("address"), list):
            return incomplete("挂牌或地址结构异常")
        # Crexi 接口会混入外州的推荐/赞助房源（实测搜 Louisville 出现 Newark, NJ）→
        # 按州过滤，避免跨州房源混进任务
        addrs = it.get("address") or []
        st = (addrs[0].get("stateCode") if addrs and isinstance(addrs[0], dict) else "") or ""
        if st and state and str(st).upper() != state.upper():
            outside += 1
            continue
        c = _candidate_from_item(it)
        addr = c["address"]
        if not addr:
            link = c["listing_url"]
            if _listing_id(link) and len(addrs) == 1 and isinstance(addrs[0], dict):
                # 接口没有截图，仅保留本挂牌地址原字段，不能使用搜索条件填补缺项。
                raw = addrs[0]
                lines = [raw.get(field) for field in ("streetAddress", "address1", "address", "city",
                                                       "stateCode", "zipCode", "zip")]
                text = "\n".join(dict.fromkeys(v.strip() for v in lines if isinstance(v, str) and v.strip()))
                if text:
                    skipped.append(link)
                    card_capture.missing(link, {"url": link, "text": text})
            continue
        if CITY_STATE_ZIP.search(addr) and not matches_location(addr, city, state):
            outside += 1
            continue
        key = listing_key(addr)
        if key in seen:
            continue
        seen.add(key)
        candidates.append(c)
        if len(candidates) >= limit:
            break

    if not candidates and outside != len(items):
        return {**incomplete("未解析到有效地址"),
                **card_capture.missing_fields(skipped, address_only=True)}

    tested = sum(1 for c in candidates if any(s.get("monthly") for s in c["spaces"]))
    msg = (f"Crexi 接口第 {page_no}/{total_pages or '?'} 页采集到 {len(candidates)} 个候选"
           f"（该条件共 {total or '?'} 条房源；其中 {tested} 个自带月租，可直接判价）")
    return {"status": "pass", "filtered": not candidates, "message": msg, "candidates": candidates,
            **card_capture.missing_fields(skipped),
            "screenshot": "", "total_pages": total_pages}


def candidates_from_urls(urls: list, *, fetch_detail=None) -> dict:
    """手动房源链接兜底：逐条打开 Crexi 详情页解析候选。"""
    return manual_details(urls, fetch_detail or fetch_broker_info, client=browser, screenshot=True)


_PHOTOS_JS = r"""
() => [
    document.querySelector("meta[property='og:image']")?.content,
    ...Array.from(document.images, i => i.currentSrc || i.src)
].filter(Boolean)
"""


def _lease_photos(urls, listing_id, limit=8):
    """限定当前挂牌编号；遇到同一文件的展示图和缩略图，优先图库中的大图。"""
    if not listing_id:
        return []
    images = {}
    for u in urls:
        if not isinstance(u, str):
            continue
        match = re.fullmatch(
            r"https://(?:www\.)?crexi\.com/images/([^/]+)/lease-assets/(\d+)/([^/?#]+)(?:\?[^#]*)?", u, re.I)
        if not match or match[2] != listing_id:
            continue
        size = re.search(r"(?:^|,)width=(\d+)", match[1])
        width = int(size[1]) if size else 0
        if size and width < 320:
            continue
        if match[3] not in images or width > images[match[3]][0]:
            images[match[3]] = (width, u)
    return [u for _, u in images.values()][:limit]


def _photo_urls(pg, limit: int = 8, *, expected_id: str = "") -> list:
    try:
        expected = expected_id or _listing_id(pg.url)
        if not expected:
            return []
        urls = pg.evaluate(_PHOTOS_JS) or []
        if _listing_id(pg.url) != expected:
            return []
        return _lease_photos(urls, expected, limit)
    except Exception:
        return []


def fetch_broker_info(listing_url: str, *, screenshot=False) -> dict:
    """详情页补抓 价格/经纪人/面积 + 各套间面积与单价（spaces）+ 房源图 URL。
    电话/邮箱未登录打码 → 返回空串（不猜、不伪造）。

    顺带取图：价格过关后直接下这些 URL，省掉再开一次同一张详情页（约 10s/条）。
    """
    info = {"address": "", "price": "", "agent": "", "phone": "", "email": "", "area": "",
            "spaces": [], "photo_urls": []}
    if not listing_url:
        return info
    expected = _listing_id(listing_url)
    if not expected:
        # 无法核实挂牌 ID，不能把取详情失败当成房东未公开报价。
        return {**info, "status": "fail", "detail_stage": "挂牌编号", "detail_error": "编号缺失"}
    empty = info.copy()
    pg = None
    stage = "新建页面"
    try:
        pg = browser.new_page()
        stage = "导航"
        # 不再固定空等：实测价格/套间表约 2.4s 就绪，改为"等元素出现即走"。
        # 慢代理/慢网络下页面渲染和 Cloudflare 过渡页都要更久：最多等 ~22s，
        # 期间若卡在 "just a moment" 过渡页，等待它自己放行后再继续等元素。
        response = open_page(pg, listing_url, client=browser, wait=800)
        error = check_response("Crexi", response)
        if error:
            return {**info, "status": "fail", **response_fields(response),
                    "blocked": bool(error.get("blocked")), "gone": bool(error.get("not_found"))}
        # 只等「套间表」元素：价格元素先出现时套间/经纪人还没渲染完（实测会解析出空中介、
        # 价格里混进 "| 507 days on market"），所以以 space 为准，等到就走
        stage = "套间等待"
        for attempt in range(22):
            try:
                title = str(pg.title() or "").lower()
                text = pg.evaluate("() => document.body?.innerText.slice(0, 1200) || ''")
                if isinstance(text, dict):
                    text = text.get("text")
                body = text if isinstance(text, str) else ""
                error = check_access("Crexi", None, title, body)
                if error:
                    transition = any(word in title for word in ("just a moment", "checking your browser"))
                    if transition and attempt < 21 and "access denied" not in body.lower():
                        pg.wait_for_timeout(1000)
                        continue
                    return {**info, "blocked": bool(error.get("blocked")), "gone": bool(error.get("not_found")),
                            **verification_fields(title + "\n" + body[:600])}
                if re.search(r"\b(?:this (?:listing|property|space) (?:has been removed|is no longer "
                             r"(?:available|for lease|on the market|listed))|listing (?:not found|removed|expired)|"
                             r"property (?:not found|no longer available)|error 404)\b",
                             title + "\n" + body[:600], re.I):
                    return {**info, "gone": True}
                ready = pg.evaluate("() => document.querySelectorAll('[data-cy=space]').length")
            except Exception as exc:
                if attempt == 21:
                    return {**info, "status": "fail", **detail_exception(stage, exc)}
                ready = 0
            if ready:
                break
            pg.wait_for_timeout(1000)
        stage = "挂牌解析"
        cand = _detail_candidate(pg, listing_url)
        # 慢连接下套间占位元素可能先于挂牌正文出现。复用当前页，不发起第二次导航。
        for _ in range(6):
            if not cand or any(cand.get(k) for k in ("address", "spaces", "price", "agent")):
                break
            if browser.stop_requested():
                return {**empty, "status": "fail"}
            pg.wait_for_timeout(1000)
            cand = _detail_candidate(pg, listing_url)
        if not cand:
            info["gone"] = True  # 已重定向，禁止后续步骤重开错页采图。
            return info
        if not any(cand.get(k) for k in ("address", "spaces", "price", "agent")):
            body = pg.evaluate("() => document.body?.innerText.slice(0, 1200) || ''")
            title = str(pg.title() or "")
            error = check_access("Crexi", None, title, body if isinstance(body, str) else "")
            return {**empty, **(error or {"status": "fail", "retryable": True,
                                         "detail_stage": stage, "detail_error": "正文未就绪",
                                         "message": "Crexi 详情正文未加载完成，待重试"})}
        if screenshot:
            info["screenshot"] = browser.shot(pg, "manual_crexi", pending_fonts=True)
        info["price_uncertain"] = cand["price_uncertain"]
        for k in ("address", "price", "agent", "area", "phone", "email", "raw_price", "building_sf",
                  "building_area", "undisclosed", "brokerage", "broker_license", "identity_conflict",
                  "use_type", "available_date", "contact_form", "contact_hidden", "contact_action", "term_conflicts"):
            info[k] = cand.get(k, "")
        info["spaces"] = cand.get("spaces") or []
        stage = "联系方式"
        supplement_phone(pg, listing_url, info)
        if info["agent"] and not info.get("identity_conflict"):
            info["profile_url"] = extract_profile_url(pg, info["agent"], listing_url)
            info["broker_url"] = extract_broker_url(pg, info["agent"], listing_url)
        # 图片多为懒加载：轻滚一屏再取 URL（实测 800ms 大图基本齐）
        try:
            pg.mouse.wheel(0, 900)
            pg.wait_for_timeout(800)
        except Exception:
            pass
        stage = "房源图片"
        info["photo_urls"] = _photo_urls(pg, expected_id=expected)
        stage = "挂牌复核"
        # 懒加载和滚动可能使整页换成别的挂牌，此时不能沿用已解析的任何字段。
        if _listing_id(pg.url) != expected:
            return {**empty, "gone": True}
        loaded_photos.expect(pg, info)
    except Exception as exc:
        browser.note_navigation_error(exc)
        return {**empty, "status": "fail", **detail_exception(stage, exc)}
    finally:
        if pg is not None:
            browser.safe_close(pg)
    return info


def store_norm(addr: str) -> str:
    """跨源核对仅去明确标出的房号和楼层，保留 Highway 31、County Road 42 等路号。"""
    from .. import store
    street = re.sub(r"\b(?:suite|ste|room|rm|unit|apt)\b\.?\s*#?\s*[\w-]+", " ", addr, flags=re.I)
    street = re.sub(r"\b(?:\d+(?:st|nd|rd|th)?\s*(?:floor|fl)|(?:floor|fl)\s*\d+)\b",
                    " ", street, flags=re.I)
    return " ".join(store._SUFFIX_MAP.get(t, t) for t in store.normalize_precise(street).split())


def _building_parts(address: str) -> tuple | None:
    """忽略可选街区和房号，街道、城市、州必须明确；邮编另行核对。"""
    parts = [p.strip() for p in str(address or "").split(",") if p.strip()]
    if len(parts) < 3 or not re.match(r"^\d+\S*\s+\S+", parts[0]):
        return None
    state = re.fullmatch(r"([A-Z]{2})(?:\s+(\d{5})(?:-\d{4})?)?", parts[-1], re.I)
    if not state:
        return None
    return store_norm(parts[0]), parts[-2].casefold(), state[1].upper(), state[2]


def same_building(a: str, b: str) -> bool:
    left, right = _building_parts(a), _building_parts(b)
    return bool(left and right and left[:3] == right[:3]
                and (not left[3] or not right[3] or left[3] == right[3]))


def lookup_suites_by_address(address: str) -> dict:
    """按楼栋地址在 Crexi 接口查同楼盘的套间级月租（跨数据源自动兜底）。

    用途：LoopNet 详情页被反爬拦截 / 没解析到套间表时，按整栋面积折算月租
    会误杀预算内的小套间（整层 1,440 SF 超预算 ≠ 里面的 Ste 302A 336 SF 超预算）。
    Crexi 接口直接给 leaseDetails[].totalMonthly，不用开详情页就能拿到套间价。

    只使用同一楼栋的挂牌，不按门牌号猜测。允许仅找到经纪人信息的结果。"""
    import json as _json
    q = (address or "").strip()
    if not _building_parts(q):
        return {}
    try:
        pg = _api_page()
    except Exception as e:
        return _api_failure(e)
    parts = [p.strip() for p in q.split(",") if p.strip()]
    query = f"{parts[0]}, {parts[-2]}"  # 街址+城市，跳过中间可选的街区名
    payload = {
        "excludeFilters": [], "excludeSort": [], "ids": [], "boundingBox": None,
        "filters": {"address": {"mode": "Include",
                                "structuredValues": [query],
                                "type": "Plain", "values": []}},
        "from": 0, "searchTypes": ["Lease"], "size": 20,
        "sorting": {"searchAttributes.crexiSearchRank": "Descending",
                    "listingAttributes.dateActivated": "Descending"},
    }
    try:
        res = _api_fetch(pg, payload)
        if res.get("status") in (401, 403, 429):
            return _api_failure(_ApiBlocked(res["status"], res.get("retry_after"),
                                            requires_verification=res.get("requires_verification")))
        if res.get("status") != 200:
            return _api_failure(RuntimeError(f"接口返回 {res.get('status')}"))
        data = _json.loads(res.get("text") or "{}")
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ValueError("接口缺少有效挂牌列表")
    except Exception as e:
        return _api_failure(e)
    best = None
    for it in data.get("items") or []:
        if not isinstance(it, dict):
            continue
        cand = _candidate_from_item(it)
        if not same_building(q, cand["address"]):
            continue
        if best is None or cand["spaces"]:
            best = cand
        if any(s["monthly"] for s in cand["spaces"]):
            break
    if not best:
        return {}
    return {key: best[key] for key in ("spaces", "listing_url", "address", "agent", "phone", "email")}
