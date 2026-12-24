"""步骤1（数据源）：OfficeSpace.com 办公空间出租采集。

实测结构（Louisville, KY）：
  * 列表页 /<state>/<city>，例如 /ky/louisville（页头显示 "9 Results"）
  * 详情链接：/<state>/<city>/<数字ID>-<slug>
      例 /ky/louisville/2339802-10200-linn-station-rd-2nd-floor
  * 卡片文案含 "1 Space, 1 ppl"、面积 SF、价格（$/MO 为主）
  * 站内筛选项本身就用 $X/MO 表达价格 → 卡片价格多为「每月总价」
"""
import json
import re
import unicodedata
import sqlite3
import time
from contextlib import closing
from urllib.parse import parse_qs, unquote, urlsplit

from .. import loaded_photos, browser, card_capture, store, config
from ..terms_quality import raw_quote, rent_part
from ..lease_policy import office_use
from .contact_quality import (_phone_key, extract_profile_url, has_direct_contact, identity,
                              personal_name, sanitize_contact)
from . import commercialcafe, paginate
from .cbre import _has_contact_form, _lease_metadata, _USE_LINE, _area_terms, _AREA_LINE
from .loopnet import monthly_price
from . import listing_access

_BASE = "https://www.officespace.com"
DETAIL_IS_PRICE_SOURCE = True
# 无页码标记时，按相邻页实际返回的挂牌 ID 判重，不缓存推算的末页。
SEQUENTIAL_PAGES = True
_PROFILE = "chrome_profile_feeds"
# 兼容旧记录。新采集的空字段保持为空。
OFFICIAL_CONTACT = "请联系该官网工作人员"

_CARDS_JS = r"""
() => {
    const out = [];
    const listing = a => a.origin === location.origin &&
        /^\/[a-z]{2}\/[a-z0-9-]+\/\d{3,}-/i.test(a.pathname);
    for (const a of document.querySelectorAll("a[href]")) {
        if (!listing(a) || a.closest("footer,nav")) continue;
        let el = a, best = a.innerText || "";
        for (let i = 0; i < 6 && el; i++) {
            el = el.parentElement;
            // 列表剩两条时，共同父节点的文本也可能很短。不能串到相邻卡片。
            if (!el || [...el.querySelectorAll("a[href]")].some(b =>
                    listing(b) && b.pathname !== a.pathname)) break;
            const t = el.innerText || "";
            if (t.length > best.length && t.length < 800) best = t;
        }
        out.push({url: a.origin + a.pathname, text: best});
    }
    return out;
}
"""

_SCROLL_JS = r"""
() => {
    const panels = new Set();
    for (const a of document.querySelectorAll("a[href]")) {
        if (!/^\/[a-z]{2}\/[a-z0-9-]+\/\d{3,}-/i.test(a.pathname)) continue;
        for (let el = a.parentElement; el && el !== document.body; el = el.parentElement) {
            if (el.clientHeight && el.scrollHeight > el.clientHeight &&
                /auto|scroll|overlay/.test(getComputedStyle(el).overflowY)) {
                panels.add(el);
                break;
            }
        }
    }
    if (!panels.size && document.scrollingElement) panels.add(document.scrollingElement);
    let moved = false;
    for (const el of panels) {
        const before = el.scrollTop;
        el.scrollTop += Math.max(1, Math.floor(el.clientHeight * 0.85));
        moved = moved || el.scrollTop > before;
    }
    return moved;
}
"""

_PAGES_JS = r"""
() => {
    const nums = [...document.querySelectorAll("a[href*='page=']")]
        .map(a => { const m = /page=(\d+)/.exec(a.getAttribute("href") || ""); return m ? +m[1] : 0; })
        .filter(n => n > 0);
    const body = document.body.innerText || "";
    // 只用明确的总数。分页区间、同页多组互相矛盾的计数都不能证明末页。
    const totals = new Set([...body.matchAll(/(?:^\s*|\bof\s+)(\d[\d,]*)\s+results?\b(?!\s+(?:of|out of)\b)/gim)]
        .map(m => Number(m[1].replace(/,/g, ""))));
    const hasMore = [...document.querySelectorAll('a[href],button,[role="button"]')].some(el => {
        if (!el.getClientRects().length || getComputedStyle(el).visibility !== "visible" ||
            el.matches(":disabled") || el.closest('.disabled,[aria-disabled="true"],form,article,header,footer,[class*="carousel" i],[class*="slider" i],[class*="card" i]'))
            return false;
        const label = (el.getAttribute("aria-label") || el.title || el.innerText || "").trim();
        const pager = el.closest('[class*="pagination" i],[class*="pager" i],[aria-label*="pagination" i]');
        if (el.rel === "next" || /^next page$/i.test(label) ||
            /^(?:load|show|view) more (?:listings|results|properties|spaces)$/i.test(label) ||
            (/^(?:load|show|view) more$/i.test(label) &&
                (pager || el.closest('[class*="results" i],[class*="listings" i]')))) return true;
        return !!pager && (/^(?:next|›|»|>|→)$/i.test(label) ||
            [(el.innerText || "").trim(), label].some(s => /^(?:page )?(?:[2-9]|\d{2,})$/i.test(s)));
    });
    return {maxPage: nums.length ? Math.max(...nums) : 0, hasMore,
            total: totals.size === 1 ? [...totals][0] : 0};
}
"""

# 保留城市页自己的筛选和翻页状态。不要点击楼盘轮播箭头、表单或经纪人按钮。
_ADVANCE_JS = r"""
target => {
    const pager = '[class*="pagination" i],[class*="pager" i],[aria-label*="pagination" i]';
    const choices = [];
    let end = false;
    for (const el of document.querySelectorAll('a[href],button,[role="button"]')) {
        if (!el.getClientRects().length || getComputedStyle(el).visibility !== "visible" ||
            el.closest('form,article,header,footer,[class*="carousel" i],[class*="slider" i],[class*="card" i]'))
            continue;
        const a = el.closest('a[href]');
        if (a && (a.origin !== location.origin || a.target === "_blank" ||
                  a.pathname.replace(/\/$/, "") !== location.pathname.replace(/\/$/, ""))) continue;
        const inPager = el.closest(pager);
        const label = (el.getAttribute("aria-label") || el.title || el.innerText || "").trim();
        const number = inPager && [(el.innerText || "").trim(), label].some(
            s => s === String(target) || s.toLowerCase() === "page " + target);
        const next = el.rel === "next" || /^next page$/i.test(label) ||
            (inPager && /^(?:next|›|»|>|→)$/i.test(label));
        const more = /^(?:load|show|view) more (?:listings|results|properties|spaces)$/i.test(label) ||
            (/^(?:load|show|view) more$/i.test(label) &&
             (inPager || el.closest('[class*="results" i],[class*="listings" i]')));
        if (!next && !number && !more) continue;
        if (el.matches(":disabled") || el.closest('.disabled,[aria-disabled="true"]')) {
            if (next && inPager) end = true;
            continue;
        }
        choices.push({el, priority: number ? 0 : next ? 1 : 2, mode: more ? "more" : "next"});
    }
    if (!choices.length) return end ? "end" : "";
    const choice = choices.sort((a,b) => a.priority - b.priority)[0];
    choice.el.click();
    return choice.mode;
}
"""

_MULTIPLE = re.compile(r"\b(?:[2-9]|\d{2,})\s+spaces?\b", re.I)
_ROOM = re.compile(
    r"^(?:(?:suite|ste\.?|unit|space)(?:\s+|#|(?=\d))#?\s*"
    r"(?!(?:available|details|size|types?|use|rate|number|for|rental)\b)[\w-]+|"
    r"#\w+|\d+(?:st|nd|rd|th)\s+floor|floor\s+\d+|(?:ground|lower|upper)\s+floor)\b", re.I)
_STOP = re.compile(r"^(?:description|property (?:overview|details)|amenities|contact (?:an? |the )?"
                   r"(?:expert|broker|agent)|location|map|nearby listings|similar listings)\b", re.I)
# 联合办公房源页面根本不写平方英尺，只写「1 Space, 6 - 20 ppl」。
# 既然月租已经直接给了，就不需要面积去乘单价——面积列照实写人数。
# 结尾不能加 \b：拼接文案里是 "6 - 20 pplContact us" / "1 pplFrom $1,000"，ppl 后面直接跟字母
_PPL_RE = re.compile(r"(?<!\d)(?<!\d[,，])(\d{1,3})\s*(?:[-–—]\s*(\d{1,3}))?\s*ppl", re.I)
_PPL_NOTE = re.compile(r"(?i)^\s*\*?\s*OfficeSpace\.com\s+is suggesting\b|"
                       r"\b1\s+person\s*=\s*[\d,]+\s*(?:sf|sqft)\b")


def _capacity(text: str) -> str:
    """只保留当前单元唯一的容量或区间。不能把人数上限当成确定人数。"""
    values = set()
    for m in _PPL_RE.finditer(text or ""):
        low, high = int(m[1]), int(m[2] or m[1])
        if not 0 < low <= high:
            return ""
        values.add(str(low) if low == high else f"{low}–{high}")
    return values.pop() if len(values) == 1 else ""


def _ppl_of(text: str) -> int:
    """兼容旧记录的数字上限。"""
    ppl = int(_capacity(text).split("–")[-1] or 0)
    return ppl if ppl <= 200 else 0


def _slug(text: str) -> str:
    # 保留重音元音的基本字母，例如 San José 不能被截成 san-jos。
    text = unicodedata.normalize("NFKD", (text or "").strip().lower())
    return re.sub(r"[^a-z0-9]+", "-", "".join(c for c in text if not unicodedata.combining(c))).strip("-")


def _list_url(city: str, state: str, page: int) -> str:
    url = f"{_BASE}/{_slug(state)}/{_slug(city)}"
    return f"{url}?page={page}" if page > 1 else url


def _missing_cache(url, status=None):
    """仅缓存确定的 URL 404/410 六小时，不表示城市无房源，不提交翻页进度。"""
    from pathlib import Path
    path = Path(config.DATA_DIR) / "officespace_missing.sqlite3"
    try:
        if status is None and not path.is_file():
            return None
        with closing(sqlite3.connect(path, timeout=1)) as db, db:
            if status in (404, 410):
                db.execute("CREATE TABLE IF NOT EXISTS missing(url TEXT PRIMARY KEY, code INTEGER, expires REAL)")
                db.execute("DELETE FROM missing WHERE expires<=?", (time.time(),))
                db.execute("INSERT OR REPLACE INTO missing VALUES (?,?,?)", (url, status, time.time()+21600))
            else:
                row = db.execute("SELECT code FROM missing WHERE url=? AND expires>?",
                                 (url, time.time())).fetchone()
                return row[0] if row else None
    except (OSError, sqlite3.Error):
        return None


def _missing_list(url, page, status=None, *, cached=False):
    # 404 只能证明本次 URL 未找到。不能据此认定城市无房源或上一页是末页。
    path = urlsplit(url).path
    where = f"城市入口 {path}" if page == 1 else f"{path} 第 {page} 页"
    reason = f"HTTP {status}" if status else "页面提示不存在"
    error = listing_access.failure(f"OfficeSpace {where} {reason}，未确认列表完整，保留待补查",
                                   retryable=False)
    if status:
        error["http_status"] = status
    if cached:
        error["message"] += "（同一链接六小时内不重复请求）"
    elif status in (404, 410):
        _missing_cache(url, status)
    return error


def _list_error(response, url, page):
    error = listing_access.check_response("OfficeSpace", response)
    if error and error.get("not_found"):
        return _missing_list(url, page, error.get("http_status"))
    return error


_STREET_SUFFIX = (r"Street|St|Avenue|Ave|Drive|Dr|Road|Rd|Boulevard|Blvd|Parkway|Pkwy|"
                  r"Highway|Hwy|Lane|Ln|Place|Pl|Court|Ct|Circle|Cir|Pike|Trail|Trl|Way")
# 地址在拼接文案里的两种形态：「209, 10th Avenue South」（门牌后带逗号，最可信）
# 和「501 Union Street」（无逗号）。带逗号的优先，否则会把楼名一起吞进来
# （实测 "560 Flex by Cummins Station209, 10th Avenue"）。
_ADDR_COMMA_RE = re.compile(
    rf"(\d{{1,6}},\s+[A-Za-z0-9][A-Za-z0-9 .,'\-]{{1,45}}?\s(?:{_STREET_SUFFIX})(?![A-Za-z]))",
    re.I)
_ADDR_RE = re.compile(
    rf"(\d{{1,6}},?\s+[A-Za-z0-9][A-Za-z0-9 .,'\-]{{1,45}}?\s(?:{_STREET_SUFFIX})(?![A-Za-z]))",
    re.I)

_STREET_RX = re.compile(rf"\b(?:{_STREET_SUFFIX}|Tr)\b", re.I)
_CARD_TERMS = re.compile(r"\d+\s+spaces?\b|\d+\s*ppl|contact\s+us|\$", re.I)
_ADDRESS_TAIL = re.compile(
    r"(?i)(?:[ \t]+(?:north|south|east|west|[ns][ew]?|[ew])\b)?"
    r"(?:[ \t,]+(?:(?:suite|ste\.?|unit)[ \t]+#?|#)[a-z]?\d[\w-]*)?[ \t]*$")


def _addr_from_url(url: str) -> str:
    """卡片文案常被楼名/价格挤成一团，URL slug 反而是最干净的地址来源：
    /ky/louisville/2339802-10200-linn-station-road-2nd-floor → 10200 Linn Station Road 2nd Floor"""
    m = re.search(r"/[a-z]{2}/[a-z0-9\-]+/\d+-([^/?#]+)", url or "")
    if not m:
        return ""
    slug = unquote(m.group(1)).replace("-", " ")
    # 地址与套间号之间会插入运营商代号，例如 Alton Parkway (PLM) Suite 450。
    slug = re.sub(r"(?i)\s+\([a-z]{2,6}\)(?=\s+(?:suite|ste|unit)\b|$)", "", slug)
    words = slug.split()
    return " ".join(w if w.isdigit() else w.capitalize() for w in words).strip()


# 「3rd Floor / Floor 2 / 2nd Fl」不是通信地址的一部分：留在街址里会让 Smarty
# 把它当街道后缀解析（实测报「街道后缀发生变化（Floor → St）」，把 500 Church
# Street 这种真实写字楼误判为无效地址）。
_FLOOR_RE = re.compile(
    r",?\s*(?:\d{1,2}(?:st|nd|rd|th)\s+(?:floor|fl)\.?|floor\s+\d{1,2})\b", re.I)


def _strip_floor(addr: str) -> str:
    return re.sub(r"\s{2,}", " ", _FLOOR_RE.sub("", addr or "")).strip(" ,")


def _parse_card(text: str, url: str = "", city: str = "", state: str = "") -> dict:
    """解析列表卡片。

    卡片文案是**拼接**出来的（无分隔符），例如：
        "Strive Nashville501, Union Street Suite 4003 Spaces, 1 - 6 ppl|
         (up to 3,188 SF)Coworking from $180/MO..."
    所以地址优先取 URL slug（/…/2236088-4235-hillsboro-pike-suite-300 →
    "4235 Hillsboro Pike Suite 300"，最干净且带 Suite），slug 只有门牌号时
    （/…/2387843-501 → "501"）再退回正文正则。
    城市/州在卡片上根本不显示，必须由调用方补上（否则 Smarty 必然查不到）。
    """
    text = text or ""
    if url and city and state and not urlsplit(url).path.casefold().startswith(f"/{_slug(state)}/{_slug(city)}/"):
        return {"address": "", "price": "", "area": "", "area_ppl": 0,
                "undisclosed": True, "price_uncertain": True}
    slug_addr = _addr_from_url(url)
    number = re.match(r"^\d{1,6}\b", slug_addr)
    addr = ""
    if number and _STREET_RX.search(slug_addr):
        addr = slug_addr
    else:
        # 只在标题中找街址。人数、报价和描述中的 place / Court 不能用于定位。
        header = _CARD_TERMS.split(text, maxsplit=1)[0]
        m_addr = _ADDR_COMMA_RE.search(header) or _ADDR_RE.search(header)
        if m_addr and (not number or re.match(r"\d+", m_addr[1])[0] == number[0]):
            # 门牌号短链接没有方向和套间。只取地址同一行，不能吞掉紧邻的房源数量。
            tail = text[m_addr.end():].split("\n", 1)[0].rstrip()
            if _ADDRESS_TAIL.fullmatch(tail):
                addr = m_addr[1] + tail
            else:
                direction = re.match(r"(?i)[ \t]+(?:north|south|east|west|[ns][ew]?|[ew])\b", tail)
                addr = m_addr[1] + (direction[0] if direction else "")
            addr = re.sub(r"\s+", " ", addr).strip(" ,")
            addr = _ADDR_FIX.sub(r"\1 ", addr)
        elif (re.fullmatch(r"\d{1,6} [A-Za-z][A-Za-z .'-]{1,39}", slug_addr)
              and any(_slug(line) == _slug(slug_addr) for line in header.splitlines())):
            # 90 Discovery 这类不带道路后缀的地址须在链接和卡片标题中一致。
            addr = slug_addr
    # 卡片常把人数、面积区间和起租价写在同一行。仅保留清晰的面积供展示；
    # 价格必须由同一挂牌详情确认，绝不能用区间的一端计算月租。
    price, area, _ = _terms(text)
    addr = _strip_floor(addr)
    capacity = _capacity(text)
    if addr and state and not re.search(rf",\s*{re.escape(state)}\b", addr, re.I):
        addr = f"{addr}, {city}, {state}" if city else f"{addr}, {state}"
    uses = [match["use"] for line in text.splitlines()
            if (match := _USE_LINE.fullmatch(line.strip()))]
    use_type = " / ".join(dict.fromkeys(uses))
    return {"address": addr, "price": price, "area": area or (f"{capacity} PPL" if capacity else ""),
            "use_type": use_type, "office_status": office_use(use_type),
            "area_ppl": _ppl_of(text), "undisclosed": not price, "price_uncertain": True, "raw_price": raw_quote(text)}


def _listing_id(url: str) -> str:
    parts = urlsplit(url or "")
    if parts.scheme not in {"http", "https"} or parts.hostname not in {"officespace.com", "www.officespace.com"}:
        return ""
    match = re.match(r"^/[a-z]{2}/[a-z0-9-]+/(\d{3,})(?:-|/|$)", parts.path, re.I)
    return match[1] if match else ""


def _collect_cards(pg, limit: int | None) -> dict:
    """虚拟列表会回收滚出视窗的节点。每次移动前合并一屏，以挂牌号去重。"""
    found = {}
    idle = 0
    for _ in range(120):
        if browser.stop_requested():
            break
        before = len(found)
        for card in pg.evaluate(_CARDS_JS) or []:
            key = _listing_id(card.get("url"))
            if key and (key not in found or len(card.get("text") or "") > len(found[key].get("text") or "")):
                found[key] = card
        if limit and len(found) >= limit:
            break
        moved = pg.evaluate(_SCROLL_JS)
        idle = 0 if moved or len(found) > before else idle + 1
        if idle >= (4 if found else 6):
            break
        pg.wait_for_timeout(350 if moved else 900)
    return found


def _fresh_ids(cards, session, city, state):
    """重叠页可能补齐同一挂牌的地址。仅已识别的挂牌可直接跳过。"""
    fresh = set()
    for card in cards:
        key = _listing_id(card.get("url"))
        if not key or key in session["identified"]:
            continue
        if key not in session["seen"] or _parse_card(card.get("text", ""), card["url"], city, state)["address"]:
            fresh.add(key)
    return fresh


def _wait_for_change(pg, session, city, state, target):
    """新卡片和高亮页码可能分开更新，出现过冲突时必须等到明确的目标页。"""
    previous = None
    conflict = None
    for _ in range(22):
        if session.get("error") or browser.stop_requested():
            return False
        pg.wait_for_timeout(600)
        if session.get("error") or browser.stop_requested():
            return False
        try:
            cards = pg.evaluate(_CARDS_JS)
            body = pg.evaluate("() => document.body.innerText") or ""
            if commercialcafe._blocked(body):
                session["error"] = session.get("error") or listing_access.failure(
                    "OfficeSpace 翻页期间访问受限", blocked=True, **listing_access.verification_fields(body))
                return False
            if target:
                marker = paginate.current_page(pg)
                if marker and marker != target:
                    conflict = marker
                if conflict and marker != target:
                    previous = None
                    continue
        except Exception:
            previous = None  # 导航期间旧文档已释放，等新文档。
            continue
        ids = _fresh_ids(cards, session, city, state)
        if ids and ids == previous:
            return True
        previous = ids
    if conflict and not session.get("error"):
        session["error"] = listing_access.failure(
            f"OfficeSpace 请求第 {target} 页，曾显示第 {conflict} 页，页码与新挂牌未同时稳定，保留待补查")
    return False


def search_pages(city, state, price_min, price_max, limit=None, tag="search"):
    """一次顺序遍历独占标签页。调度器停止、切换代理和关闭生成器时均释放。"""
    session = {"seen": set(), "identified": set()}
    try:
        number = 1
        while True:
            result = search_candidates(city, state, price_min, price_max, limit=limit, tag=tag,
                                       page=number, _session=session)
            yield result
            if (result.get("last_page") or result.get("not_found") or result.get("blocked")
                    or result["status"] == "fail" or not result.get("page_ids")):
                return
            session["seen"].update(result["page_ids"])
            number += 1
    finally:
        if "pg" in session:
            browser.safe_close(session["pg"])


def search_candidates(city: str, state: str, price_min: int, price_max: int,
                      limit: int | None = 40, tag: str = "search", page: int = 1, *, _session=None) -> dict:
    page_no = max(int(page or 1), 1)
    if _session is None:
        with closing(search_pages(city, state, price_min, price_max, limit, tag)) as reader:
            for number, result in enumerate(reader, 1):
                if number == page_no or result["status"] == "fail" or result.get("not_found"):
                    return result
        return listing_access.failure(f"OfficeSpace 未到达第 {page_no} 页")
    # 站点可能在同一页追加卡片。调度批次仍递增，但下次点击须按真实页码推进。
    target = page_no - _session.get("appended_batches", 0)
    if not _slug(city) or not re.fullmatch(r"[a-z]{2}", _slug(state)):
        return listing_access.failure("OfficeSpace 城市或州名无法生成有效列表链接，保留待补查")
    url = _list_url(city, state, target)
    if missing := _missing_cache(url):
        return _missing_list(url, target, missing, cached=True)
    _session["request"] = (url, target)
    shot = ""
    pages = 0
    cards: list = []
    mode = ""
    try:
        if page_no == 1:
            pg = _session["pg"] = browser.new_page_in(_PROFILE)

            def watch(response):
                if (response.status >= 400 and response.request.is_navigation_request()
                        and response.frame == pg.main_frame):
                    error = _list_error(response, *_session["request"])
                    if error and (error.get("blocked") or not _session.get("error")):
                        _session["error"] = error

            pg.on("response", watch)
        else:
            pg = _session["pg"]
            if _session.get("error"):
                return _session["error"]
            if browser.stop_requested():
                return listing_access.failure("OfficeSpace 已停止读取", cancelled=True)
            if not listing_access.same_detail(pg.url, url):
                return listing_access.failure("OfficeSpace 已离开指定城市列表，停止翻页")
            # 调度等待期间独立滚动区可能已异步追加下一批，不再点击第二次。
            appended = _fresh_ids(pg.evaluate(_CARDS_JS), _session, city, state)
            if _session.get("error"):
                return _session["error"]
            mode = "more" if appended else pg.evaluate(f"() => ({_ADVANCE_JS})({target})") or ""
            if _session.get("error"):
                return _session["error"]
            if mode == "end":
                return listing_access.failure("OfficeSpace 已到达末页", status="warn", not_found=True)
        if not mode:
            # 无控件时保留旧站点的 URL 探测，但返回的卡片必须通过新旧 ID 校验。
            response = listing_access.open_page(pg, url, client=browser, wait=2500)
            error = _list_error(response, url, target)
            if not (error and error.get("blocked")):
                error = _session.get("error") or error
            if error:
                return error
        changed = page_no == 1 or _wait_for_change(pg, _session, city, state, None if mode == "more" else target)
        if _session.get("error"):
            return _session["error"]
        if browser.stop_requested():
            return listing_access.failure("OfficeSpace 已停止读取", cancelled=True)
        found = _collect_cards(pg, None if mode == "more" else limit)
        if _session.get("error"):
            return _session["error"]
        if browser.stop_requested():
            return listing_access.failure("OfficeSpace 已停止读取", cancelled=True)
        cards = [card for key, card in found.items() if key not in _session["identified"]]
        shot = card_capture.shot(browser.shot, pg, f"{tag}_officespace")
        if _session.get("error"):
            return _session["error"]
        try:
            low = (pg.evaluate("() => document.body.innerText") or "").lower()
        except Exception:
            low = ""
        if _session.get("error"):
            return _session["error"]
        if commercialcafe._blocked(low):
            return {"status": "fail", "blocked": True, **listing_access.verification_fields(low),
                    "message": "OfficeSpace 被拦截（验证码/限流）",
                    "candidates": [], "screenshot": shot, "total_pages": 0}
        if "page not found" in low:
            return {**_missing_list(url, target), "screenshot": shot}
        if not found:
            return commercialcafe._empty_search_page("OfficeSpace", page_no, low, shot)
        if not listing_access.same_detail(pg.url, url):
            return listing_access.failure("OfficeSpace 未停留在指定城市列表，未采用该页", screenshot=shot)
        try:
            pgn = pg.evaluate(_PAGES_JS) or {}
        except Exception:
            pgn = {}
        total = int(pgn.get("total") or 0)
        pages = int(pgn.get("maxPage") or 0)
        info = paginate.check(pg, target)
        if _session.get("error"):
            return _session["error"]
        if mode == "more":
            # 仅凭“加载更多”不能推断页码。前后两次均证实仍在同一页才计入偏移。
            if (info["actual"] and info["actual"] not in (target - 1, target)
                    or _session.get("last_marker") and not info["actual"]):
                return listing_access.failure("OfficeSpace 追加挂牌后页码不连续或消失，保留待补查", screenshot=shot)
            if info["actual"] == target - 1 == _session.get("last_marker"):
                _session["appended_batches"] = _session.get("appended_batches", 0) + 1
            info["page_ok"] = None
        elif info["page_ok"] is False:
            return listing_access.failure(
                f"OfficeSpace 请求第 {target} 页，实际仍显示第 {info['actual']} 页，未确认末页", screenshot=shot)
        _session["last_marker"] = info["actual"]
        fresh = _fresh_ids(cards, _session, city, state)
        if not fresh and not (info["page_ok"] and pages > target):
            return listing_access.failure(
                f"OfficeSpace 第 {page_no} 页重复同一批挂牌，未确认末页，保留待补查", screenshot=shot)
        if fresh and not changed:
            return listing_access.failure(f"OfficeSpace 第 {page_no} 页新挂牌尚未稳定，保留待补查", screenshot=shot)
    except Exception as e:
        return _session.get("error") or {**listing_access.navigation_error("OfficeSpace", e), "screenshot": shot}

    candidates, seen, skipped = [], set(), []
    for c in cards:
        ident = _listing_id(c["url"])
        p = _parse_card(c.get("text", ""), c.get("url", ""), city, state)
        addr = p["address"]
        if not addr or not re.search(r"\d", addr):
            if urlsplit(c["url"]).path.casefold().startswith(f"/{_slug(state)}/{_slug(city)}/"):
                skipped.append(ident)
                card_capture.missing(ident, c)
            continue
        _session["identified"].add(ident)
        key = (store.listing_key(addr), store.canonical_listing_url(c.get("url", "")))
        if key in seen:
            continue
        seen.add(key)
        candidates.append({**p, "agent": "", "phone": "", "email": "",
                           "listing_url": c.get("url", ""), "spaces": []})
        if limit and len(candidates) >= limit:
            break

    msg = (f"OfficeSpace 第 {page_no}/{pages or '?'} 页采集到 {len(candidates)} 个候选"
           if candidates else f"OfficeSpace 第 {page_no} 页没有新增本市挂牌")
    if skipped:
        msg += f"，{len(skipped)} 条本市挂牌缺地址，保留待补查"
    if page_no > 1:
        msg += "（" + {"more": "列表追加", "next": "分页控件", "": "URL 翻页"}[mode] + "）"
        if target != page_no:
            msg += f"（第 {page_no} 批，站点请求页码 {target}）"
    # 地图可能显示邻市推荐。只有全部链接均来自本市、数量精确吻合且无可用后页时
    # 才缓存单页；缺失地址、上限截断或有冲突的分页信号都必须保留继续翻页的机会。
    single_page = (page_no == 1 and not skipped and 0 < total == len(found) and pages <= 1
                   and not pgn.get("hasMore") and not (limit and len(found) >= limit)
                   and all(urlsplit(card["url"]).path.casefold().startswith(f"/{_slug(state)}/{_slug(city)}/")
                           for card in found.values()))
    return {"status": "pass" if candidates else "warn", "message": msg, "filtered": not candidates,
            "candidates": candidates, "screenshot": shot, "total_pages": pages,
            "page_ok": info["page_ok"], "page_ids": list(found),
            "skipped_count": len(skipped), "skipped_listing_ids": skipped,
            "rescue_address_only": bool(skipped and not candidates and (page_no == 1 or info["page_ok"] or mode == "more")),
            "last_page": single_page}


# 详情页：只取 <main>，并在 Nearby Listings 处截断。
# 为什么不能全文扫 $：详情页底部 Nearby Listings 会列出 3~5 个无关房源
# （实测 2352980-810 抓到 $55-$500/MO、$89-$235/MO、$300-$675/MO 全是别人的），
# 全文正则会把这些价格当成目标房源，直接算错预算判定。
_DETAIL_JS = r"""
() => {
    const root = document.querySelector("main") || document.body;
    let t = root.innerText || "";
    const cut = t.search(/Nearby Listings|Similar Listings|Nearest Districts|People also viewed/i);
    if (cut >= 0) t = t.slice(0, cut);
    const contacts = [];
    for (const card of root.querySelectorAll('[itemtype$="/Person"],.agent,.broker,.contact-card,[class*="broker-card"],[class*="agent-card"]')) {
        if (card.closest('footer,nav,form,[class*="related"],[class*="nearby"]')) continue;
        const names = card.querySelectorAll('[itemprop="name"],.agent-name,.broker-name,.contact-name');
        if (names.length !== 1 || !names[0].getClientRects().length) continue;
        const links = [...card.querySelectorAll('a[href^="tel:" i],a[href^="mailto:" i]')]
            .filter(a => !a.closest('form') && a.getClientRects().length && getComputedStyle(a).visibility === "visible" &&
                         !/[*•]|support|customer service/i.test(a.innerText))
            .map(a => a.getAttribute("href"));
        const text = card.querySelector("input,textarea,form") ? "" : card.innerText;
        if (links.length || text) contacts.push({name: names[0].innerText.trim(), links, text});
    }
    // 主相册在 main 外；main 内经常只有经纪人头像和附近其他房源的轮播。
    const imgs = [...document.images]
        .filter(i => /^Photo\s+\d+\s+of\s+/i.test(i.alt || "") &&
                     !i.closest('[class*="related"],[class*="nearby"]') &&
                     !/^\/[a-z]{2}\/[^/]+\/\d+-/i.test(i.closest('a[href]')?.pathname || ''))
        .map(i => i.currentSrc || i.src || "");
    if (!imgs.length) imgs.push(document.querySelector('meta[property="og:image"]')?.content || "");
    const contact_form = [...root.querySelectorAll('form')].some(f => f.getClientRects().length &&
        !f.closest('footer,nav,[class*="related"],[class*="nearby"]') &&
        f.querySelector('input[type=email],input[name*="email" i]') &&
        f.querySelector('textarea,input[type=tel]') && /inquir|contact|send/i.test(f.innerText));
    return {text: t, imgs, contacts, contact_form};
}
"""

# "810, Dominican Drive, Nashville, TN 37228" → "810 Dominican Drive, Nashville, TN 37228"
_ADDR_FIX = re.compile(r"^(\d{1,6})\s*,\s*")
# 站点把面积写成 "11 SF"（1 人套间被算成 11 平方英尺）——低于此值视为脏数据
_MIN_SANE_AREA = 50


def _terms(text: str) -> tuple[str, str, bool]:
    """只在一个房源或套间块内配对明确报价与面积。容量范围不等于面积范围。"""
    text = "\n".join(line for line in text.splitlines() if not _PPL_NOTE.search(line))
    text = _PPL_RE.sub(" ", text)
    # 同行的 From 只修饰租金，仍应识别前面准确写出的 2,250 SF。
    text = re.sub(r"(?i)(?<=sf)\s*\)?\s*(?=(?:from|starting at|starts at|\$))", "\n", text)
    price, size, uncertain = _area_terms(text)
    # 空格、大小写及千位分隔符由报价解析器统一处理；11 SF 等站点占位值不入库。
    if size and int(size) < _MIN_SANE_AREA:
        size = ""
    if _MULTIPLE.search(text) or re.search(r"\b(?:from|starts? at|up to|as low as)\s*[\d$]", text, re.I):
        uncertain = True
    if re.search(r"\$[^\n]*(?:\+|\band up\b|\bor more\b|\bstarting\b)", text, re.I):
        uncertain = True
    if any(len(re.findall(rf"(?im)^{label}\s*(?:$|:)", text)) > 1 for label in ("price", "size")):
        uncertain = True  # 重复的匿名套间字段不能互相借用。
    if re.search(r"\b(?:up to|maximum|minimum)\s*[\d,]+\s*(?:sq\.?\s*ft|sf)\b", text, re.I):
        size = ""
    return price, size, uncertain


def _rent_table(lines: list) -> list:
    """部分页面先显示楼栋概况，再显示排序栏和租赁表。描述中的套间不入表。"""
    for i, line in enumerate(lines):
        if line.casefold() in {"price", "size"} or _PPL_NOTE.search(line):
            break
        if re.match(r"(?i)^sort by\s*:", line):
            lines = lines[i + 1:]
            break
    rows = []
    description = False
    for line in lines:
        if _PPL_NOTE.search(line) or line.startswith("*OfficeSpace.com"):
            break
        if re.match(r"(?i)^description\b", line):
            description = True
        elif _STOP.match(line):
            break
        elif re.fullmatch(r"(?i)show (?:more|less)", line):
            description = False
        if not description:
            rows.append(line)
    return rows


def _table_spaces(lines: list) -> list:
    """实站按房号、Size、Can fit、Price 排列。只读取同一行的租赁字段。"""
    result = []
    for i, name in enumerate(lines):
        if name.startswith("*OfficeSpace.com") or _STOP.match(name):
            break
        if not (name == "整租" or _ROOM.fullmatch(name) or re.fullmatch(r"\d{1,6}[A-Za-z]?", name)
                or _USE_LINE.fullmatch(name)):
            continue
        # 同一套间的用途可能在房号之前或之后。后一种情况下不能再把用途当第二套房。
        if _USE_LINE.fullmatch(name) and i and (_ROOM.fullmatch(lines[i - 1]) or lines[i - 1].isdigit()):
            continue
        start = i - 1 if i and _USE_LINE.fullmatch(lines[i - 1]) else i
        j = i + 1
        if j < len(lines) and _USE_LINE.fullmatch(lines[j]) and not _USE_LINE.fullmatch(name):
            j += 1
        if j + 2 >= len(lines) or lines[j].casefold() != "size":
            continue
        size = lines[j + 1]
        j += 2
        capacity = ""
        if lines[j].rstrip("*").casefold() == "can fit":
            people = _PPL_RE.fullmatch(lines[j + 1]) if j + 1 < len(lines) else None
            if not people:
                continue
            capacity = _capacity(people[0])
            j += 2
        if j + 1 >= len(lines) or lines[j].casefold() != "price":
            continue
        # 人数折算说明、商场总面积及其他房间的报价都不属于当前行。
        quote = rent_part(lines[j + 1])
        rate, area, ambiguous = _terms(size + "\n" + quote)
        if not _AREA_LINE.fullmatch(size):
            area = ""
        ambiguous = ambiguous or not commercialcafe._PRICE_RE.fullmatch(quote) or not area or not rate
        if j + 2 < len(lines) and not re.match(
                r"(?i)^(?:show (?:more|less)|description|private office|workspace|coworking|"
                r"property details|\*OfficeSpace\.com|last updated|lease type|available|availability|date available|"
                r"space (?:type|use))\b", lines[j + 2]):
            # 分行的起租价、工位单位或状态等未知限定不能被忽略。
            if not (_ROOM.fullmatch(lines[j + 2]) or _USE_LINE.fullmatch(lines[j + 2])
                    or re.fullmatch(r"\d{1,6}[A-Za-z]?", lines[j + 2])):
                ambiguous = True
        block = lines[start:j + 2]
        for k, extra in enumerate(lines[j + 2:], j + 2):
            if (_ROOM.fullmatch(extra) or extra.isdigit() or _STOP.match(extra) or extra.startswith("*OfficeSpace.com")
                    or (_USE_LINE.fullmatch(extra) and k + 1 < len(lines) and
                        (_ROOM.fullmatch(lines[k + 1]) or lines[k + 1].lower() in ("size", "can fit*")))):
                break
            block.append(extra)
            if (commercialcafe._UNAVAILABLE.search(extra) or commercialcafe._BY_SEAT.search(extra)
                    or re.match(r"(?i)^(?:and up\b|\+|starting at\b)", extra)):
                ambiguous = True
        monthly = monthly_price(rate, area) if not ambiguous else None
        if name[0].isdigit() and " " not in name:
            name = "Suite " + name
        result.append({"name": name, "size": area, "capacity": capacity, "rate": rate, **_lease_metadata(block),
                       "raw_price": lines[j + 1],
                       "monthly": round(monthly, 2) if monthly else None,
                       "price_uncertain": ambiguous})
    return result


def _detail_fields(data: dict) -> dict:
    text = re.split(r"(?i)nearby listings|similar listings|nearest districts|people also viewed",
                    data.get("text") or "", maxsplit=1)[0]
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    addr = next((_strip_floor(_ADDR_FIX.sub(r"\1 ", ln)) for ln in lines[:12]
                 if re.fullmatch(r"\d{1,6}.*,\s*[A-Z]{2}(?:\s+\d{5}(?:-\d{4})?)?", ln)), "")
    table = next((i for i, line in enumerate(lines)
                  if re.fullmatch(r"\d+ spaces? available", line, re.I)), None)
    first_room = next((i for i, s in enumerate(lines) if _ROOM.match(s)), len(lines))
    metadata = _lease_metadata(lines[:table if table is not None else first_room])
    # Property Details 在套间表下方，建筑总面积只作矛盾校验。
    metadata["building_sf"] = _lease_metadata(lines)["building_sf"]
    if table is not None:
        count = int(lines[table].split()[0])
        rows = _rent_table(lines[table + 1:])
        row_metadata = _lease_metadata(rows)
        unnamed = count == 1 and rows and rows[0].casefold() == "size"
        spaces = _table_spaces(["整租", *rows] if unnamed else rows) if count else []
        # 旧页没有列标签时保留明确的套间行，不能把残缺的表格当成整租。
        if count and not spaces and not any(s.casefold() in {"size", "price"} for s in rows):
            start = next((i for i, line in enumerate(rows) if _ROOM.match(line)), None)
            if start is not None and not any(_STOP.match(s) for s in rows[:start]):
                spaces = _freeform_terms(rows[start:], addr)[-1]
        if len(spaces) > count:
            spaces = []
        size = spaces[0]["size"] if count == 1 and len(spaces) == 1 else ""
        price, capacity, uncertain = "", "", True
        if count == 1 and not spaces and not any(s.casefold() == "size" for s in rows):
            # 会议室可能只有人数和询价按钮。人数独立展示，不根据页尾说明推算面积。
            fits = [rows[i + 1] for i, line in enumerate(rows[:-2])
                    if line.rstrip("*").casefold() == "can fit" and _PPL_RE.fullmatch(rows[i + 1])
                    and rows[i + 2].casefold() == "price"]
            if len(fits) == 1:
                capacity = _capacity(fits[0])
    else:
        price, size, capacity, uncertain, spaces = _freeform_terms(lines, addr)
    for space in spaces:
        for key, value in metadata.items():
            if not space.get(key):
                space[key] = value
    if table is not None and count:
        # 工位、虚拟办公室常只给人数和询价入口。保留用途，不用人数推算面积或月租。
        metadata["use_type"] = row_metadata["use_type"] or metadata["use_type"]
        if count == 1:
            metadata["available_date"] = row_metadata["available_date"] or metadata["available_date"]
    elif spaces:
        uses = dict.fromkeys(s["use_type"] for s in spaces if s.get("use_type"))
        metadata["use_type"] = " / ".join(uses) or metadata["use_type"]
        if len(spaces) == 1:
            metadata["available_date"] = spaces[0]["available_date"]
    contact_form = bool(data.get("contact_form") or _has_contact_form(text))
    public = re.split(r"(?im)^\s*(?:your|first|full) name\b", text, maxsplit=1)[0]
    public_lines = {line.strip() for line in public.splitlines() if line.strip()}
    contacts = [c for c in data.get("contacts") or [] if str(c.get("name") or "").strip() in public_lines]
    broker_text = re.sub(r"(?im)^contact an? (?:expert|broker|agent)$", "Contact Listing Broker", public)
    broker = commercialcafe._broker_fields(broker_text, contacts)
    if re.search(r"@(?:[\w.-]+\.)?officespace\.com$", broker["email"], re.I):
        broker["email"] = ""
    label = f"{capacity} PPL" if capacity else ""
    return {"address": addr, "area": size or label, "area_ppl": _ppl_of(label),
            "price": price, "price_uncertain": uncertain or not size or not price,
            "spaces": spaces, **metadata, "contact_form": contact_form, **broker}


def _freeform_terms(lines: list, addr: str) -> tuple:
    # 只从可租部分读报价。每个明确房号是一个边界，不能隔着下一间找价格。
    blocks = []
    summary = []
    for line in lines:
        if _STOP.match(line) or line.startswith("*OfficeSpace.com") or _PPL_NOTE.search(line):
            break
        room = _ROOM.match(line)
        if room:
            blocks.append([room[0], line[room.end():]])
        elif blocks:
            blocks[-1].append(line)
        else:
            summary.append(line)
    header = "\n".join(summary)
    capacity = _capacity(header) if not blocks else ""
    price, size, uncertain = _terms(header)
    if blocks:
        price, size, uncertain = "", "", True
    else:
        unit = re.search(r"\b(?:suite|ste\.?|unit)\s*#?\s*[\w-]+", addr, re.I)
        blocks = [[unit[0] if unit else "整租", *summary]]
    spaces = []
    for block in blocks:
        terms = "\n".join(block[1:])
        rate, area, ambiguous = _terms(terms)
        if not (rate or area or ambiguous):
            continue
        monthly = monthly_price(rate, area) if rate and not ambiguous else None
        spaces.append({"name": block[0], "size": area, "capacity": _capacity(terms),
                       "rate": rate, **_lease_metadata(block[1:]),
                       "raw_price": raw_quote(terms),
                       "monthly": round(monthly, 2) if monthly else None,
                       "price_uncertain": ambiguous})
    return price, size, capacity, uncertain, spaces


def _gallery_urls(urls):
    """只接受房源图库中的 OfficeSpace 图片，按相片 ID 合并原图和站内尺寸代理。"""
    photos = {}
    for url in urls or ():
        if not isinstance(url, str):
            continue
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if parsed.netloc in ("www.officespace.com", "officespace.com") and parsed.path == "/api/image":
            src = parse_qs(parsed.query).get("url", [""])[0]
        else:
            src = url
        photo = re.fullmatch(r"https://images\.officespace\.com/images/(\d+)/r/(\d{1,6})/s/.+", src, re.I)
        if parsed.scheme != "https" or not photo:
            continue
        width = int(photo[2])
        # 缩略图可能先于大图出现。保留首个位置，比较完同 ID 的全部尺寸再截取。
        if width >= 320 and (photo[1] not in photos or width > photos[photo[1]][0]):
            photos[photo[1]] = (width, url)
    return [url for _, url in photos.values()][:8]


def _listing_agents(html, key):
    # Next.js 可能把同一条 JSON 拆进多个 Flight 数据块，先还原字符串再解析，
    # 不执行网页脚本，不扫描描述、推荐房源或页面中孤立的号码。
    chunks = []
    decoder = json.JSONDecoder()
    for match in re.finditer(r'<script\b[^>]*>\s*self\.__next_f\.push\(\[1,\s*(?=")', html):
        try:
            chunk, _ = decoder.raw_decode(html, match.end())
        except (ValueError, RecursionError):
            return
        chunks.append(chunk)
    payload = "".join(chunks)
    for match in re.finditer(r'(?<!\\)"list":\s*(?=\{)', payload):
        try:
            building, _ = decoder.raw_decode(payload, match.end())
        except (ValueError, RecursionError):
            continue
        if str(building.get("id")) != key or building.get("off_market"):
            continue
        path = building.get("building_path")
        if not isinstance(path, str) or not path.startswith("/") or _listing_id(_BASE + path) != key:
            continue
        agents = building.get("agents")
        if isinstance(agents, list):
            for agent in agents:
                if isinstance(agent, dict):
                    yield agent, str(building.get("address") or "").strip()


def _agent_row(item: dict) -> dict:
    name = str(item.get("name") or "").strip()
    if not personal_name(name) or identity(name)[0] == "your name":
        return {}
    company = item.get("company")
    company = str(company.get("name") or "").strip() if isinstance(company, dict) else ""
    phone = item.get("phone")
    if isinstance(phone, dict):
        ext = str(phone.get("extension") or "").strip()
        phone = str(phone.get("phone") or "").strip() + (f" x{ext}" if ext else "")
    row = {"agent": f"{name}（{company}）" if company else name,
           "phone": phone, "email": item.get("email")}
    sanitize_contact(row)
    if not has_direct_contact(name, "", row["email"]):
        row["email"] = ""
    return row


def embedded_contact(html, url, expected_agent=""):
    """只接受同一挂牌 agents 数组中的具名记录。无原姓名时要求唯一经纪人。"""
    try:
        key = _listing_id(url)
    except ValueError:
        return {}
    if not key or not isinstance(html, str):
        return {}
    # 老导出曾把表单标签当公司，仅移除这一种确知的脏后缀。
    expected = re.sub(r"(?i)[（(]\s*your name\s*[)）]\s*$", "", expected_agent or "").strip()
    if expected == OFFICIAL_CONTACT:
        expected = ""
    target = identity(expected)
    candidates = {}
    saw_agent = False
    for item, address in _listing_agents(html, key):
        row = _agent_row(item)
        if not row:
            continue
        saw_agent = True
        who = identity(row["agent"])
        if expected and who[:len(target)] != target:
            continue
        fingerprint = (str(item.get("id") or ""), who, _phone_key(row["phone"]), row["email"].lower())
        candidates[fingerprint] = {**row, "address": address}
    if not candidates:
        return {"identity_conflict": True} if expected and saw_agent else {}
    if len(candidates) != 1:
        return {"identity_conflict": True}
    row = next(iter(candidates.values()))
    return row if row["phone"] or row["email"] else {}


def fetch_broker_info(listing_url: str) -> dict:
    info = {"price": "", "agent": "", "phone": "", "email": "", "area": "",
            "area_ppl": 0, "spaces": [], "photo_urls": [], "address": "",
            "area_raw": ""}
    try:
        expected = _listing_id(listing_url)
    except ValueError:
        return info
    if not expected:
        return info
    empty = info.copy()
    pg = browser.new_page_in(_PROFILE)
    try:
        response = listing_access.open_page(pg, listing_url, client=browser, wait=2000)
        if error := listing_access.detail_error("OfficeSpace", response):
            return {**info, **error}
        data, text = {}, ""
        for _ in range(6):
            data = pg.evaluate(_DETAIL_JS) or {}
            text = data.get("text") or ""
            if commercialcafe._blocked(text):
                return {**info, "blocked": True, **listing_access.verification_fields(text)}
            if re.search(r"(?im)^\s*price\s*\n\s*\$", text) or (
                    "$" in text and not re.search(r"\d+ spaces? available", text, re.I)
                    and re.search(r"\b(?:size|sf|sqft|ppl)\b", text, re.I)):
                break
            pg.wait_for_timeout(1500)
        # 只允许同一站点且同一挂牌 ID。跳回搜索或别的挂牌时丢弃整页。
        low = text.lower()
        if (expected != _listing_id(pg.url)
                or any(k in low for k in ("start a new search below", "no longer available", "listing not found"))):
            info["gone"] = True
            return info
        if not low.strip():
            info["blocked"] = True
            return info
        info.update(_detail_fields(data))
        # 即使可见名片信息齐全也要交叉核对。无公司名的同名卡片可能属于另一人。
        contact = embedded_contact(pg.content(), listing_url, info["agent"])
        if contact.get("identity_conflict") or any(
                info[field] and contact.get(field) and normalize(info[field]) != normalize(contact[field])
                for field, normalize in (("phone", _phone_key), ("email", str.casefold))):
            info.update(identity_conflict=True, agent="", phone="", email="")
        elif contact.get("agent"):
            info["agent"] = contact["agent"]
            for field in ("phone", "email"):
                info[field] = info[field] or contact[field]
        if info.get("agent"):
            info["profile_url"] = extract_profile_url(pg, info["agent"], listing_url)
        info["photo_urls"] = _gallery_urls(data.get("imgs") or [])
        # 展开联系方式或读取相册期间可能发生异步跳转。
        if _listing_id(pg.url) != expected:
            return {**empty, "gone": True}
        loaded_photos.expect(pg, info)
    except Exception:
        return {**empty, "status": "fail"}
    finally:
        browser.safe_close(pg)
    return info


def candidates_from_urls(urls: list, *, fetch_detail=None) -> dict:
    links = [u for u in urls or () if u and u.strip()]
    result = listing_access.manual_details(
        links, fetch_detail or fetch_broker_info, client=browser,
        accept=lambda d: d.get("price") or d.get("spaces"))
    out = result["candidates"]
    for info in out:
        info["undisclosed"] = not (info.get("price") or any(
            s.get("monthly") for s in info.get("spaces") or []))
    if result.get("blocked") or result.get("cancelled") or result.get("failed_count"):
        return result
    problems = len(links) - len(out)
    if not out:
        return {"status": "fail", "screenshot": "",
                "message": f"OfficeSpace 链接未解析出地址/价格（{problems} 条），"
                           f"请确认是 officespace.com/<州>/<城市>/<id> 详情页链接",
                "candidates": []}
    msg = f"手动链接解析出 {len(out)} 个 OfficeSpace 候选"
    if problems:
        msg += f"（{problems} 条未解析出地址或价格，已跳过）"
    return {"status": "pass", "message": msg, "candidates": out, "screenshot": ""}
