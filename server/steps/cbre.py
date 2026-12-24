"""步骤1（数据源）：CBRE 官方挂牌（Properties for Lease）。

实测结构（2026-11）：
  * 列表页 https://www.cbre.com/properties/properties-for-lease/commercial-space
    是 React SPA，首屏渲染慢（要等 8~12s）；筛选参数用 ?location=<City>, <ST>
  * 卡片文案（一行一条，非常规整）：
        Medical For Lease
        San Martin Medical Arts Pavilion
        8285 West Arby Avenue
        Las Vegas, NV 89113
        455 - 3,685 sqft
        $2.15/sqft/mo
        Ryan Martin
        Tonya Gottesman
    即：类型 → 楼名 → 街址 → 城市州邮编 → 面积 → 单价 → 经纪人(1~2 人)
  * 价格多为 $X.XX/sqft/mo（每尺每月），也有 $/sqft/yr

注意：CBRE 的城市筛选偶尔不生效（会退回默认城市）。所以这里**强制校验**
地址里的州/城市与请求一致，不匹配的卡片直接丢弃，避免把外州房源混进任务。
"""
import re
import time
from urllib.parse import quote, urlsplit, urlunsplit, parse_qsl, urlencode
from ..lease_policy import office_use

from .. import loaded_photos, browser, card_capture
from ..browser import note_navigation_error
from ..terms_quality import raw_quote, rent_part
from .contact_quality import extract_profile_url, identity, sanitize_contact
from .listing_phone import ambiguous_contacts, supplement_phone
from ..addrutil import CITY_STATE_ZIP as _CITY_STATE, matches_location
from . import commercialcafe, listing_access
from .loopnet import monthly_price

_BASE = "https://www.cbre.com"
# 详情页是唯一可信的价格口径：列表卡片只给「区域/楼栋级」的 $/sqft/mo，
# 真正的可租面积与套间在详情页的 Spaces Available 表里（实测 21976）。
DETAIL_IS_PRICE_SOURCE = True
SEQUENTIAL_PAGES = True
_PROFILE = "chrome_profile_feeds"

# 卡片链接：CBRE 用 Coveo 列表，每张卡是 <a class="cbre-c-pl-property-card-link">，
# href 形如 /properties/properties-for-lease/commercial-space/details/US-SMPL-217104/...
# 注意别写成 "properties/details"（中间隔着 properties-for-lease/commercial-space，
# 实测这条相邻匹配恒为 0，导致记录里一直没有房源网址）。
_CARDS_JS = r"""
() => {
    const out = [];
    const seen = new Set();
    const add = (url, text) => {
        if (!url || seen.has(url)) return;
        seen.add(url);
        out.push({url, text: (text || "").slice(0, 400)});
    };
    for (const a of document.querySelectorAll(
            "a.cbre-c-pl-property-card-link, a[href*='/commercial-space/details/'],"
            + " a[href*='/properties-for-lease/'][href*='/details/']")) {
        const href = a.getAttribute("href") || "";
        if (!/details\//i.test(href) || a.origin !== location.origin) continue;
        let card = a.closest("[class*='CoveoResult']") || a.parentElement || a;
        // CoveoResultList 也会匹配上述选择器，不能把相邻物业的字段拼进来。
        while (card !== a && [...card.querySelectorAll("a[href*='/details/']")]
               .some(other => other.pathname !== a.pathname)) {
            let child = a;
            while (child.parentElement !== card) child = child.parentElement;
            card = child;
        }
        add(a.origin + a.pathname, card.innerText);
    }
    if (out.length) return out;
    // 兜底：没有卡片链接时退回纯文本（新配置/降级页面可能只剩文本）
    for (const el of document.querySelectorAll("article, li, div")) {
        const t = el.innerText || "";
        if (t.length < 40 || t.length > 400) continue;
        if (!/\bsqft\b|\bSF\b/i.test(t) || !/\$/.test(t)) continue;
        if (!/[A-Z]{2}\s*\d{5}/.test(t)) continue;
        const key = t.slice(0, 80);
        if (seen.has(key)) continue;
        seen.add(key);
        out.push({url: "", text: t.slice(0, 400)});
    }
    return out;
}
"""

# 卡片/详情页就绪判定（用于「纯文字页面」自愈：资源被拦时 reload 一次即正常）
_EMPTY = re.compile(r"\b(?:no matching results|no (?:results|properties) found|"
                    r"there are no results which match your criteria)\b|^\s*(?:no|0) results\s*$", re.I | re.M)


def _list_ready_js(state: str) -> str:
    """就绪 = 「目标州的卡片已出现」且「Lease 筛选已生效」。

    只判「有卡片」会踩两个坑：
    1) Coveo 先渲染默认城市的结果，location 筛选后到 → 抓到外州房源被全部丢弃；
    2) transactiontype 筛选后到 → 先渲染的是 All Transaction Types，
       会把 For Sale 的房源一起抓进来（实测 LA 先 24 条含在售，筛选生效后 18 条）。
    """
    st = re.sub(r"[^A-Za-z]", "", state or "")
    return ("() => {"
            "if (/No matching results|No results found|No properties found|^(?:No|0) results$/im.test(document.body.innerText)) return true;"
            "const lease = document.querySelector('#pl-facet-select-transactiontype-isLetting');"
            "if (lease && !lease.checked) return false;"
            "return [...document.querySelectorAll(\"a.cbre-c-pl-property-card-link\")]"
            ".some(a => new RegExp(',\\\\s*" + st + "\\\\s*\\\\d{5}')"
            ".test(((a.closest(\"[class*='CoveoResult']\") || a).innerText || '')));"
            "}")
_DETAIL_READY = ("() => document.querySelectorAll(\"button[class*='brokerContactLink']\").length > 0"
                 " || (document.body.innerText || '').includes('Spaces Available')")


class _PageError(Exception):
    """保留首航或刷新返回的结构化错误，避免把拒绝访问当成未渲染。"""
    def __init__(self, result):
        self.result = result
        super().__init__(result.get("message", "CBRE 页面不可用"))


class _ListTimer:
    """同一次列表读取的导航、筛选、重载和渲染共用等待预算，不影响详情读取。"""
    def __init__(self):
        self.started = self.since = time.monotonic()
        self.stage = "创建页面"
        self.times = {}

    def wait(self, stage, requested):
        now = time.monotonic()
        remaining = int(1000 * (65 - (now - self.started)))
        if remaining <= 0 or browser.stop_requested():
            raise TimeoutError("CBRE 列表等待已结束")
        self.mark(stage)
        return min(remaining, requested)

    def mark(self, stage):
        if stage != self.stage:
            now = time.monotonic()
            self.times[self.stage] = self.times.get(self.stage, 0) + now - self.since
            self.stage, self.since = stage, now

    def describe(self, result):
        now = time.monotonic()
        elapsed = now - self.started
        self.times[self.stage] = self.times.get(self.stage, 0) + now - self.since
        result = dict(result, stage_ms={k: round(v * 1000) for k, v in self.times.items()})
        if result.get("status") == "fail":
            result["message"] += f"（阶段 {self.stage} {now - self.since:.1f} 秒，共 {elapsed:.1f} 秒）"
            if result.get("retryable") and elapsed >= 45:
                # 慢失败不再叠加流水线的整页即时重试，保留未完成进度。
                result["retryable"] = False
                result["message"] += "，本轮不立即重读"
        slow = [f"{k} {v:.1f} 秒" for k, v in self.times.items() if v >= 2]
        if slow:
            result["message"] += "；分段累计 " + "、".join(slow)
        return result


def _open(pg, url: str, ready: str, tries: int = 3, wait: int = 7000,
          retry_wait: int = 5000, *, query=None, timer=None) -> bool:
    """打开页面并确认真的渲染出来了；没渲染就 reload（CBRE 首次访问会拦 CSS/JS）。

    实测：首次 goto 时 mediaassets.cbre.com 的 pre-optimized-min.css/js 被
    ERR_BLOCKED_BY_RESPONSE.NotSameOrigin 拦掉 → 页面只剩纯文字、0 张卡片；
    reload 一次就完全正常（样表 9 → 18）。所以这里必须有自愈重试。
    """
    for i in range(tries):
        if query and query.get("error"):
            raise _PageError(query["error"])
        response = None
        navigation_ms = browser.navigation_timeout(timer.wait("重载" if i else "导航", 20000) if timer else 60000)
        start = time.monotonic()
        try:
            if i == 0:
                response = pg.goto(url, timeout=navigation_ms, wait_until="commit")
            else:
                response = pg.reload(timeout=navigation_ms, wait_until="commit")
            classify = listing_access.detail_error if ready == _DETAIL_READY else listing_access.check_response
            if error := classify("CBRE", response):
                if error.get("not_found"):  # CBRE 列表 404 不能证明已到末页。
                    error = listing_access.failure(error["message"], http_status=error["http_status"])
                raise _PageError(error)
            if response is not None:
                remaining = max(1, navigation_ms - int(1000 * (time.monotonic() - start)))
                if timer:
                    remaining = timer.wait("页面结构加载", min(remaining, 8000))
                pg.wait_for_load_state("domcontentloaded", timeout=browser.navigation_timeout(remaining))
        except (browser.ReadDeadlineExceeded, _PageError):
            raise
        except Exception as exc:
            if note_navigation_error(exc) or (timer and response is None):
                raise
        delay = wait if i == 0 else retry_wait
        content_ms = browser.navigation_timeout(timer.wait("首屏渲染", delay) if timer else delay)
        try:
            pg.wait_for_function(ready, timeout=content_ms, polling=500)
        except Exception:
            pass
        browser.navigation_timeout(1)  # 截止后不再启动新的页面脚本。
        if query and query.get("error"):
            raise _PageError(query["error"])
        if timer:
            timer.wait("首屏渲染", 1)
        try:
            if pg.evaluate(ready):
                return True
            if ready == _DETAIL_READY:
                body = pg.locator("body").inner_text(timeout=browser.navigation_timeout(1000))
                if isinstance(body, str) and commercialcafe._blocked(body):
                    raise _PageError(listing_access.failure("CBRE 详情页访问受限", blocked=True,
                                                            **listing_access.verification_fields(body)))
            else:
                body = pg.evaluate("() => document.body.innerText") or ""
                if commercialcafe._blocked(body):
                    raise _PageError(listing_access.failure("CBRE 列表访问受限", blocked=True,
                                                            **listing_access.verification_fields(body)))
                if query and query.get("office_response") is not None:
                    # 当前页 Office 请求已返回。即使 DOM 仍空，也先核对正文和卡片，
                    # 避免重载打断正在渲染的结果，或把重载前的响应带入新文档。
                    return True
                if _EMPTY.search(body):
                    return True
        except (_PageError, browser.ReadDeadlineExceeded):
            raise
        except Exception:
            pass
    return False

def _listing_id(url: str) -> str:
    p = urlsplit(url or "")
    if p.scheme not in {"http", "https"} or p.hostname not in {"www.cbre.com", "cbre.com"}:
        return ""
    m = re.search(r"/details/([\w-]+)(?:/|$)", p.path, re.I)
    return m[1].casefold() if m else ""


def _address_at(lines: list, i: int) -> str:
    match = _CITY_STATE.search(lines[i])
    if not match:
        return ""
    street = lines[i][:match.start()].strip(" ,") or (lines[i - 1] if i else "")
    # 保留多个门牌和明确的房号，不把楼名或邮编单独当成街道。
    if not re.match(r"^\d+\S*\s+\S+", street) or re.search(r"\$|\b(?:sf|sqft)\b", street, re.I):
        return ""
    return f"{street}, {match[1].strip()}, {match[2].upper()} {match[3] or ''}".rstrip()


def _parse_card(text: str, city: str, state: str) -> dict:
    lines = _detail_lines(text)
    head = " ".join(lines[:2]).lower()
    if re.search(r"\bfor sale\b", head) and "lease" not in head:
        return {}
    positions = [i for i, line in enumerate(lines) if _CITY_STATE.search(line)]
    if len(positions) != 1:
        return {}
    i = positions[0]
    addr = _address_at(lines, i)
    if not matches_location(addr, city, state):
        return {}
    # 卡片只有楼栋级面积、宣传起价。即便字段完整也要由同一挂牌的详情确认。
    fields = lines[i + 1:]
    # 卡片也可能把 Suite 101 和 800 SF 写在同一行，先隔开套号。
    price, area, ambiguous = _area_terms("\n".join(_SUITE_LINE.sub("", s) for s in fields))
    titles = {s.casefold() for s in lines[:i]}
    agent = next((s for s in fields if _person_like(s) and s.casefold() not in titles), "")
    return {"address": re.sub(r"\s+", " ", addr), "price": "" if ambiguous else price,
            "area": area, "agent": agent, "undisclosed": not price, "price_uncertain": True,
            "raw_price": raw_quote("\n".join(fields)), **_lease_metadata(lines)}


def _card_address(card):
    """这里只判断卡片是否已渲染地址，城市和用途仍由采集阶段逐条核对。"""
    lines = _detail_lines(card.get("text", ""))
    positions = [i for i, line in enumerate(lines) if _CITY_STATE.search(line)]
    return _address_at(lines, positions[0]) if len(positions) == 1 else ""


def _local_results_heading(body, city, state):
    # CBRE 范围搜索会列出周边城市。只有标题已切到目标城市，才能提前结束全异地页。
    heading = re.search(r"(?im)^\s*[1-9][\d,]*\s+propert(?:y|ies)\s+for lease in or near\s+([^\r\n]+)", body)
    return bool(heading and matches_location(heading[1].strip(), city, state))


def _stable_cards(pg, city: str, state: str, *, timer=None, query=None) -> tuple:
    """旧页也可能连续稳定。先等当前查询的挂牌全部出现，再核对连续两帧。"""
    previous = None
    expected = (query or {}).get("office_ids")
    last = 18 if expected else 10
    for attempt in range(last + 1):
        if timer:
            timer.wait("挂牌渲染", 1)
        if query and query.get("error"):
            raise _PageError(query["error"])
        cards = pg.evaluate(_CARDS_JS) or []
        try:
            low = (pg.evaluate("() => document.body.innerText") or "").lower()
        except Exception:
            low = ""
        if query and query.get("error"):
            raise _PageError(query["error"])
        if commercialcafe._blocked(low):
            raise _PageError(listing_access.failure("CBRE 挂牌渲染期间访问受限", blocked=True,
                                                    **listing_access.verification_fields(low)))
        if query and query.get("office_response") is not query.get("validated_office_response"):
            return [], "loading"  # 由外层先校验新响应，不能沿用上一轮的挂牌标识。
        if expected:
            cards = [c for c in cards if isinstance(c, dict) and _listing_id(c.get("url", "")) in expected]
        if attempt == last and previous != cards:
            # 最后一次采样仍在换页，不能把瞬时空白或部分挂牌记作完整页。
            return [], "loading"
        # 当前查询为空时，残留的本市卡片也不能提前结束等候。地图联动可能再返回同页结果。
        if (attempt >= 2 and cards and cards == previous and not _EMPTY.search(low)
                and not (query and query.get("office_empty"))):
            if expected:
                # 主键都出现不代表每张卡都已加载地址。全为周边城市也可确认渲染完毕。
                if expected == {_listing_id(c.get("url", "")) for c in cards}:
                    addresses = [_card_address(c) for c in cards]
                    # 个别缺地址最多多等 4 秒，随后沿用补录流程，其余挂牌继续。
                    if ((all(addresses) or (attempt >= 6 and any(addresses)))
                            and (any(matches_location(a, city, state) for a in addresses)
                                 or _local_results_heading(low, city, state))):
                        break
            elif any(_parse_card(c.get("text", "") if isinstance(c, dict) else str(c), city, state)
                     for c in cards):
                break
        previous = cards
        if attempt < last:
            pg.wait_for_timeout(timer.wait("挂牌渲染", 1000) if timer else 1000)
    return cards, low


def _observe_query(response, query):
    """只关注当前页面自身发起的房源查询，地图、字体、广告的拒绝不影响挂牌。"""
    url = urlsplit(response.url)
    if url.hostname not in {"www.cbre.com", "cbre.com"} or url.path != "/listings-api/propertylistings/query":
        return
    params = dict(parse_qsl(url.query))
    if params.get("PageSize") and params["PageSize"] != "24":
        return  # 地图点位查询不是挂牌分页，不能用它的拒绝判定列表失败。
    if query.get("expected_page") is not None and (
            params.get("Common.UsageType") != "Office" or params.get("Common.Aspects") != "isLetting"
            or params.get("PageSize") != "24" or params.get("Page") != str(query["expected_page"])):
        return
    if response.status in (401, 403, 429):
        query["error"] = listing_access.check_response("CBRE 房源查询", response)
    elif response.status == 200:
        query["received"] = True
        query["office_response"] = response


def _apply_office_filter(pg, city, state, page_no, query, *, timer=None):
    """使用官网真实的 Property Type/Office 控件，避免猜测 URL 参数。"""
    def timeout(stage, ms=5000):
        return timer.wait(stage, ms) if timer else ms

    def direct():
        if query.get("expected_page") == page_no and query.get("error"):
            raise _PageError(query["error"])
        return query.get("office_response")

    direct_response = direct()
    if direct_response is None:
        # 列表先于筛选栏挂载时，单次 is_visible 会选错桌面/移动控件。
        # 在同一页面短暂等候，已匹配的查询一旦返回就不再点选或导航。
        for attempt in range(33):
            timeout("Office 筛选控件")
            if attempt % 4 == 0:
                body = pg.evaluate("() => document.body.innerText")
                if isinstance(body, str) and commercialcafe._blocked(body):
                    raise _PageError(listing_access.failure("CBRE 筛选期间访问受限", blocked=True,
                                                            **listing_access.verification_fields(body)))
            filters = pg.get_by_role("button", name="Filters", exact=True).first
            desktop = not filters.is_visible()
            opener = pg.get_by_text("All Property Types", exact=True).first if desktop else filters
            if desktop and not opener.is_visible():
                opener = pg.get_by_text("Office", exact=True).first
            visible = opener.is_visible()
            direct_response = direct()
            if direct_response is not None or visible:
                break
            if attempt == 32:
                raise TimeoutError("CBRE Office 筛选控件未就绪")
            pg.wait_for_timeout(timeout("Office 筛选控件", 250))
    if direct_response is None:
        opener.click(timeout=timeout("Office 筛选控件"))
        office = pg.get_by_label("Office", exact=True)
        already_selected = desktop and office.is_checked(timeout=timeout("Office 筛选控件"))
        direct_response = direct()
        if direct_response is None:
            query.clear()
            query["expected_page"] = 1
    sent = []
    completed = query.get("finished_requests", [])
    requested_page = [page_no if direct_response is not None else 1]

    def remember(request):
        parsed = urlsplit(request.url)
        params = dict(parse_qsl(parsed.query))
        if (parsed.path == "/listings-api/propertylistings/query"
                and params.get("Common.UsageType") == "Office"
                and params.get("Common.Aspects") == "isLetting"
                and params.get("PageSize") == "24"
                and params.get("Page") == str(requested_page[0])):
            sent.append(request)

    def current_response(response):
        return (urlsplit(response.url).hostname in {"www.cbre.com", "cbre.com"}
                and any(response.request is request for request in sent))

    def finished(request):
        completed.append(request)

    def accepted(response):
        error = listing_access.check_response("CBRE Office 查询", response)
        if error and error.get("blocked"):
            raise _PageError(error)
        if response.status != 200:
            raise _PageError(listing_access.failure("CBRE Office 查询未成功，未采用旧列表", retryable=True))
        content_type = response.headers.get("content-type", "").lower()
        if "json" not in content_type:
            raise _PageError(listing_access.failure("CBRE Office 查询未返回 JSON", retryable=True))
        # 按同一请求对象等正文结束，不能使用跨文档重置的 performance 时间。
        deadline = time.monotonic() + timeout("Office 查询正文", 10000) / 1000
        while not any(response.request is request for request in completed):
            if browser.stop_requested() or time.monotonic() >= deadline:
                raise TimeoutError("CBRE Office 查询正文未完成")
            pg.wait_for_timeout(timeout("Office 查询正文", 50))
        try:
            payload = response.json()
        except ValueError:
            raise _PageError(listing_access.failure("CBRE Office 查询 JSON 无效", retryable=True)) from None
        def result_container(value):
            if not isinstance(value, dict) or value.get("error"):
                return None
            for name in ("Documents", "items", "results", "listings", "properties", "propertyListings", "documents", "hits"):
                if isinstance(value.get(name), list):
                    rows = value[name]
                    # 官网查询的 Documents 是按查询分组的二维数组，组内才是挂牌。
                    if name == "Documents" and rows and all(isinstance(group, list) for group in rows):
                        rows = [row for group in rows for row in group]
                    return rows, value
            for name in ("data", "response", "payload", "result", "d"):
                found = result_container(value.get(name))
                if found is not None:
                    return found
            return None
        container = result_container(payload)
        if container is None:
            raise _PageError(listing_access.failure("CBRE Office 响应缺少可确认的主结果集", retryable=True))
        items, metadata = container
        ids, counts = set(), []
        for key, item in metadata.items():
            if str(key).casefold() in {"documentcount", "total", "totalcount", "totalresults", "resultcount", "totalhits"} and type(item) is int:
                counts.append(item)
        def collect(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if str(key).casefold() not in {"recommendations", "facets", "similar", "related", "brokers", "contacts"}:
                        collect(item)
            elif isinstance(value, list):
                for item in value:
                    collect(item)
            elif isinstance(value, str):
                if re.fullmatch(r"US-[A-Z]+-\d+", value, re.I):
                    ids.add(value.casefold())
                ident = _listing_id(value)
                if ident:
                    ids.add(ident)
        for item in items:
            previous = ids
            ids = set()
            if "Documents" in metadata:
                # 官网原生记录有明确主键；不把关联楼栋/经纪人的其它ID当挂牌。
                primary = item.get("Common.PrimaryKey") if isinstance(item, dict) else None
                if isinstance(primary, str) and re.fullmatch(r"US-[A-Z]+-\d+", primary, re.I):
                    ids.add(primary.casefold())
            else:
                collect(item)
            if not ids:
                raise _PageError(listing_access.failure("CBRE Office 主列表存在未识别条目，当前页未采用", retryable=True))
            ids.update(previous)
        total = metadata.get("DocumentCount")
        beyond = type(total) is int and total >= 0 and requested_page[0] > max(1, (total + 23) // 24)
        empty = not items and (beyond or bool(counts) and all(count == 0 for count in counts))
        if items and (beyond or any(count == 0 for count in counts)):
            raise _PageError(listing_access.failure("CBRE Office 条目与总数矛盾", retryable=True))
        if not ids and not empty:
            raise _PageError(listing_access.failure("CBRE Office 响应无法确认房源标识", retryable=True))
        # 核对官网主结果总数、当前页号和主键数。不能按本市保留条数或短页猜末页。
        last_page = ("Documents" in metadata and type(total) is int and total > 0
                     and all(count == total for count in counts)
                     and 0 < len(ids) <= 24 and len(ids) == len(items) == total - 24 * (requested_page[0] - 1))
        query.update(office_ids=ids, office_empty=empty, office_last=last_page)
        query["validated_office_response"] = response
        query["received"] = True

    if direct_response is not None:
        accepted(direct_response)
        return
    pg.on("request", remember)
    pg.on("requestfinished", finished)
    try:
        if desktop:
            # 桌面分类下拉框在勾选时自动提交，不存在 Apply 按钮。
            with pg.expect_response(current_response, timeout=timeout("Office 查询响应", 15000)) as pending:
                if already_selected:
                    current = urlsplit(pg.url)
                    params = [(k, v) for k, v in parse_qsl(current.query, keep_blank_values=True)
                              if k not in {"propertytype", "transactiontype", "page"}]
                    params.extend((("propertytype", "Office"), ("transactiontype", "isLetting")))
                    pg.goto(urlunsplit((current.scheme, current.netloc, current.path, urlencode(params), "")),
                            timeout=timeout("Office 筛选导航", 15000), wait_until="commit")
                else:
                    office.check(timeout=timeout("Office 筛选控件"))
                    if not office.is_checked(timeout=timeout("Office 筛选控件")):
                        raise RuntimeError("CBRE Office 筛选未选中")
                timeout("Office 查询响应")
        else:
            office.check(timeout=timeout("Office 筛选控件"))
            if not office.is_checked(timeout=timeout("Office 筛选控件")):
                raise RuntimeError("CBRE Office 筛选未选中")
            with pg.expect_response(current_response, timeout=timeout("Office 查询响应", 15000)) as pending:
                pg.get_by_role("button", name="Apply", exact=True).last.click(timeout=timeout("应用筛选"))
                timeout("Office 查询响应")
        accepted(pending.value)
        if page_no > 1:
            current = urlsplit(pg.url)
            params = [(k, v) for k, v in parse_qsl(current.query, keep_blank_values=True) if k != "page"]
            if not any(re.search(r"\boffice\b", v, re.I) for _, v in params):
                raise RuntimeError("CBRE 未提供可确认的 Office 翻页条件")
            params.append(("page", str(page_no)))
            filtered = urlunsplit((current.scheme, current.netloc, current.path, urlencode(params), ""))
            query.clear()
            query["expected_page"] = page_no
            sent.clear()
            completed.clear()
            requested_page[0] = page_no
            with pg.expect_response(current_response, timeout=timeout("翻页响应", 15000)) as next_page:
                _open(pg, filtered, _list_ready_js(state), tries=1, wait=1000, query=query, timer=timer)
                timeout("翻页响应")
            accepted(next_page.value)
    finally:
        pg.remove_listener("request", remember)
        pg.remove_listener("requestfinished", finished)


def search_candidates(city: str, state: str, price_min: int, price_max: int,
                      limit: int | None = 40, tag: str = "search", page: int = 1) -> dict:
    timer = _ListTimer()
    result = _search_page(city, state, limit, tag, page, timer)
    return timer.describe(result)


def _search_page(city, state, limit, tag, page, timer):
    page_no = max(int(page or 1), 1)
    # transactiontype=isLetting 是 CBRE 的「Lease」筛选项；不带这个参数时
    # 页面默认 transactiontype=allTypes，会把「For Sale」的房源一起返回
    # （实测 Nashville 第 1 页混进 Industrial For Sale）。
    url = (f"{_BASE}/properties/properties-for-lease/commercial-space"
           f"?location={quote(city + ', ' + state, safe='')}&transactiontype=isLetting&propertytype=Office")
    if page_no > 1:
        url += f"&page={page_no}"
    shot = ""
    texts: list = []
    missing_cards = 0
    pg = None
    try:
        pg = browser.new_page_in(_PROFILE)
        query = {"expected_page": page_no, "finished_requests": []}
        pg.on("response", lambda response: _observe_query(response, query))
        pg.on("requestfinished", lambda request: query.setdefault("finished_requests", []).append(request)
              if urlsplit(request.url).path == "/listings-api/propertylistings/query" else None)
        # 首次访问 CBRE 常只拿到「纯文字」骨架（CSS/JS 被跨源拦截），_open 会 reload 自愈；
        # 就绪条件用「目标州的卡片已出现」，避免抓到筛选生效前的默认城市结果
        # 列表首屏实测要 12s 左右（Nashville t=4s 0 张、t=8s 0 张、t=12s 25 张），
        # 等待时间给不够就会误判成「本页没有房源」
        _open(pg, url, _list_ready_js(state), tries=2, wait=13000, retry_wait=9000, query=query, timer=timer)
        try:
            _apply_office_filter(pg, city, state, page_no, query, timer=timer)
        except Exception as exc:
            if query.get("error"):
                return query["error"]
            if (type(exc).__name__ != "TimeoutError" or timer.stage != "Office 筛选控件"
                    or query.get("expected_page") != page_no or query.get("office_response") is None):
                raise
            # 控件操作期间原始同页响应已到达。下方沿用同一套正文及挂牌匹配校验。
        settled = False
        for attempt in range(3):
            latest = query.get("office_response")
            if latest is not None and latest is not query.get("validated_office_response"):
                _apply_office_filter(pg, city, state, page_no, query, timer=timer)
            texts, low = _stable_cards(pg, city, state, timer=timer, query=query)
            if query.get("error"):
                return query["error"]
            if query.get("office_response") is not query.get("validated_office_response"):
                continue  # 定位/地图联动可能在首次列表之后再发一轮同页查询。
            rendered = {_listing_id(c.get("url", "")) for c in texts if isinstance(c, dict)}
            settled = ("office_ids" not in query or query["office_ids"].issubset(rendered)
                       and not (query["office_empty"] and (texts or "loading" in low)))
            break
        if not settled:
            expected = query.get("office_ids", set())
            matched = {_listing_id(c.get("url", "")) for c in texts if isinstance(c, dict)} & expected
            if query.get("office_empty"):
                return listing_access.failure("CBRE Office 查询为空，但页面仍有旧挂牌或仍在加载，保留本页待补查",
                                              retryable=True)
            if (not matched or query.get("office_response") is not query.get("validated_office_response")
                    or _EMPTY.search(low) or "loading" in low):
                return listing_access.failure(
                    f"CBRE Office 新结果尚未完整渲染，未采用旧列表（匹配 {len(matched)}/{len(expected)} 条）",
                    retryable=True)
            # 只保留连续两帧稳定且与本页查询主键吻合的卡片，缺失部分不参与末页判断。
            texts = [c for c in texts if isinstance(c, dict) and _listing_id(c.get("url", "")) in matched]
            missing_cards = len(expected - matched)
        # 通用截图最多另等 20 秒，不能因留档耗尽最后的页面预算。
        if timer.wait("列表截图", 20000) == 20000:
            shot = card_capture.shot(browser.shot, pg, f"{tag}_cbre", pending_fonts=True)
        if query.get("error"):
            return query["error"]
        if query.get("office_response") is not query.get("validated_office_response"):
            return listing_access.failure("CBRE 截图期间列表已更新，保留本页待补查", retryable=True)
        timer.mark("核对挂牌")
        blocked = commercialcafe._blocked(low)
        if blocked or (not texts and "page not found" in low):
            return {"status": "fail", "blocked": blocked, **listing_access.verification_fields(low),
                    "message": "CBRE 页面异常（404/拦截），请检查城市名或稍后重试",
                    "candidates": [], "screenshot": shot, "total_pages": 0}
    except _PageError as e:
        return e.result
    except Exception as e:
        return {**listing_access.navigation_error("CBRE", e), "screenshot": shot}
    finally:
        if pg is not None:
            browser.safe_close(pg)

    candidates, seen, page_ids = [], set(), set()
    skipped = []
    outside = 0
    for card in texts:
        text = card.get("text", "") if isinstance(card, dict) else str(card)
        link = card.get("url", "") if isinstance(card, dict) else ""
        ident = _listing_id(link)
        if link and not ident:
            continue
        page_ids.add(ident or " ".join(text.split()).casefold())
        locality = next((s for s in _detail_lines(text) if _CITY_STATE.search(s)), "")
        if locality and not matches_location(locality, city, state):
            outside += 1
            continue
        p = _parse_card(text, city, state)
        if not p:
            lines = _detail_lines(text)
            if (ident and not re.search(r"\bfor sale\b", text, re.I)
                    and sum(bool(_CITY_STATE.search(line)) for line in lines) <= 1
                    and office_use(_lease_metadata(lines)["use_type"]) != "exclude"):
                skipped.append(link)
                card_capture.missing(link, card)
            continue
        if office_use(p.get("use_type")) == "exclude":
            continue
        key = re.sub(r"[^a-z0-9]+", "", p["address"].lower())
        if key in seen:
            continue
        seen.add(key)
        candidates.append({**p, "phone": "", "email": "", "listing_url": link, "spaces": []})
        if limit and len(candidates) >= limit:
            break

    # 有原始卡片但全是周边物业时，下一页仍可能有目标城市的房源。
    if not texts or (not candidates and outside != len(texts)):
        empty = not texts and bool(_EMPTY.search(low)) and not re.search(r"\bloading\b", low)
        msg = "已确认没有匹配结果" if empty else "未读取到房源，页面是否加载完成无法确认"
        return {"status": "warn" if empty else "fail", "message": f"CBRE 第 {page_no} 页{msg}",
                **card_capture.missing_fields(skipped, address_only=bool(not empty and "loading" not in low
                                              and (page_no == 1 or "office_ids" in query))),
                "candidates": [], "screenshot": shot, "total_pages": 0,
                "not_found": empty, "retryable": not empty}
    msg = f"CBRE 第 {page_no} 页采集到 {len(candidates)} 个 {city}, {state} 房源，排除 {outside} 个异地挂牌"
    if missing_cards:
        msg += f"，本页匹配 {len(matched)}/{len(expected)} 条，缺失部分待补查"
    return {"status": "pass" if candidates and not missing_cards else "warn", "message": msg,
            "candidates": candidates, "missing_cards": missing_cards,
            **card_capture.missing_fields(skipped),
            "screenshot": shot, "total_pages": 0, "page_ids": sorted(page_ids),
            "outside_city": outside, "filtered": not candidates,
            "last_page": bool(query.get("office_last") and page_ids == query.get("office_ids"))}


# ---------- 详情页解析 ----------
# 实测（2026-11，US-SMPL-21976 Lakeview II）正文结构：
#   Lakeview II                     ← 楼名
#   15 Century Boulevard            ← 街址
#   Nashville, TN 37214             ← 城市 州 邮编
#   For Lease
#   10,746 - 40,000 sqft
#   Lease Price | $24.50            ← 未给计价周期，不能据此推算月租
#   ...
#   Sizes and Measurements
#   Minimum Space Available | 10,746 sqft
#   Total Space Available | 40,000 sqft
#   Spaces Available | Show Space Details
#   Suite 104 | 3,689 sqft | Status | Available | Lease Type | Direct
#   Suite 202 | 2,240 sqft | ...
#   Pricing Information | Lease Type | Direct | Lease Rate | $24.50
#   Get in touch | Frank Thomasson | Phone | Email | Ryan Coulter | ...

_DETAIL_JS = r"""
() => {
    const t = document.body.innerText || "";
    const id = (location.pathname.match(/\/details\/([\w-]+)/i) || [])[1];
    const imgs = [...new Set([...document.images].flatMap(i => [i.currentSrc, i.src, i.dataset.src])
        .concat(performance.getEntriesByType("resource").filter(e => e.initiatorType === "img").map(e => e.name))
        .filter(s => s && /^https?:/i.test(s)).filter(s => {
            const {hostname, pathname} = new URL(s);
            return id && /^(?:www\.|mediaassets\.)?cbre\.com$/i.test(hostname)
                && pathname.toLowerCase().includes("/fileassets/" + id.toLowerCase() + "/")
                && !/\.(?:svg|pdf)$/i.test(pathname);
        }))];
    const contact_form = [...document.querySelectorAll("form")].some(f =>
        f.getClientRects().length && !f.closest("footer,nav") &&
        f.querySelector('input[type=email],input[name*="email" i]') &&
        f.querySelector('textarea,input[type=tel]') && /contact|inquir|broker/i.test(f.innerText));
    return {text: t, imgs, contact_form};
}
"""

_SUITE_LINE = re.compile(
    r"^(?:building\s+[\w-]+,\s*(?:suite|unit)\s*#?[\w-]+|"
    r"spec\s+suite\s+#?[\w-]+|(?:partial|entire)\s+\d+(?:st|nd|rd|th)\s+floor|"
    r"(?:first|second|third|fourth|fifth|ground|\d+(?:st|nd|rd|th))\s+floor\s+suite(?:\s+#?[\w-]+)?|"
    r"(?:suite|ste\.?|unit|floor|building|space)(?:\s+|#|(?=\d))#?\s*(?!(?:type|use|available|size|status|details|area|plan)\b)"
    r"[\w-]+|#\w+|(?:\d+(?:st|nd|rd|th)|ground|lower|upper)\s+floor)\b", re.I)
_PERSON = re.compile(r"^[A-Z][a-zA-Z.'-]+(?:\s+[A-Z][a-zA-Z.'-]+){1,3}$")
# 经纪人卡片偶尔把楼名/公司名放在姓名位置（"Manhattan Beach Towers"、"The Torrance"），
# 这类词不可能是人名，混进来会让「中介」字段和电话邮箱对不上
_ORG_WORDS = re.compile(
    r"\b(towers?|buildings?|plaza|cent(?:er|re)|group|compan(?:y|ies)|partners?|"
    r"realty|propert(?:y|ies)|associates|brokers?|brokerage|capital|holdings|"
    r"investments?|management|llc|inc|ltd|corp|trust|(?:business|industrial|office|corporate) park)\b", re.I)


def _person_like(name: str) -> bool:
    return (bool(name) and bool(_PERSON.fullmatch(name))
            and not re.fullmatch(r"(?i)(?:(?:your|full|first|last) name|send message|submit inquiry|"
                                 r"associated contacts?|customer (?:service|support)|privacy policy|help desk)", name)
            and not _ORG_WORDS.search(name)
            and not re.search(r"\b(phone|email|fax|call|pricing|undisclosed|contact|available|lease|sale|sqft|price|"
                              r"rate|negotiable|upon request|details|spaces?|schedule|tour|ask|request)\b",
                              name, re.I))


def _detail_lines(body: str) -> list:
    body = re.split(r"(?im)^\s*(?:other properties|similar properties|nearby properties|"
                    r"related properties|you may also like)\b", body or "", maxsplit=1)[0]
    # 周期有时单独显示在金额的下一行。只连接明确的单位，不为裸金额猜测周期。
    body = re.sub(r"(?i)(?<=\d)\s+(?=(?:per\s+|/\s*)(?:sf|sq(?:uare)?\.?\s*f|month|year|mo\b|yr\b))",
                  " ", body)
    body = re.sub(r"(?i)\s+per\s+(?=(?:sf|sq(?:uare)?\.?\s*f|month|year|mo\b|yr\b))", "/", body)
    # 仅连接明确在千位逗号后折行的面积，不能把相邻字段的数字拼起来。
    body = re.sub(rf"(?<=\d)([,，])[^\S\n]*\n\s*(?=\d[\d,，\s]*{commercialcafe._SF}\b)",
                  r"\1", body, flags=re.I)
    lines = [ln.strip() for ln in re.split(r"[\n|]", body) if ln.strip()]
    return _join_rent_units(lines)


_ADDR_TAIL = re.compile(
    r"(\d{1,6}\s+[A-Za-z0-9][A-Za-z0-9 .,'#-]*?"
    r"(?:Street|St|Avenue|Ave|Boulevard|Blvd|Road|Rd|Drive|Dr|Parkway|Pkwy|"
    r"Highway|Hwy|Lane|Ln|Place|Pl|Court|Ct|Circle|Cir|Pike|Trail|Trl|Way))", re.I)


def _clean_street(line: str) -> str:
    """从一行里取最靠后的完整街址。

    详情页标题会把楼名和街址粘成一行：CBRE 的 "5514 Satsuma 5514 Satsuma Avenue"
    —— 直接整行当地址会变成 "5514 Satsuma 5514 Satsuma Avenue, Los Angeles, CA"，
    Smarty 查不到。从每个「门牌号」起点试匹配，取最靠右（最短）的那个。
    """
    best = ""
    for m in re.finditer(r"(?<!\d)\d{1,6}\s+", line or ""):
        tail = (line or "")[m.start():].strip()
        mm = _ADDR_TAIL.fullmatch(tail)
        if mm:
            best = mm.group(1).strip(" ,")
    return best


_NAV_WORDS = re.compile(r"search results|skip to|properties for|for lease|about cbre|"
                        r"^\s*(?:office|retail|industrial|medical)\b", re.I)


def _detail_address(lines: list) -> tuple:
    """返回 (楼名, 地址)，保留房号，忽略错误页面中的其他物业。"""
    for i, ln in enumerate(lines):
        if re.match(r"^(?:spaces available|get in touch|pricing information)$", ln, re.I):
            break
        match = _CITY_STATE.search(ln)
        if not match:
            continue
        addr = _address_at(lines, i)
        if not addr and i:
            street = _clean_street(lines[i - 1])
            addr = f"{street}, {ln}" if street else ""
        if not addr:
            continue
        name = ""
        if i >= 2:
            cand = lines[i - 2]
            if len(cand) < 60 and not re.search(r"\d{3,}", cand) and not _NAV_WORDS.search(cand):
                name = cand
        return name, addr
    return "", ""


_RENT = re.compile(r"^(?:lease (?:rate|price)|rent(?:al rate)?|base rent|asking (?:rent|rate))\b(?!\s+type\b)\s*:?\s*(.*)$", re.I)
_PERIOD = r"(?:mo|month|yr|year)"
_RENT_HEADER = re.compile(rf"\(\s*(?:\$|USD)\s*/\s*{commercialcafe._SF}\s*/\s*({_PERIOD})\s*\)\s*:?", re.I)
_SF_AMOUNT = re.compile(rf"\$\s*\d+(?:\.\d+)?\s*/\s*{commercialcafe._SF}", re.I)


def _join_rent_units(lines: list) -> list:
    """只拼接租金字段内紧邻的明确单位，保留分段报价的限制条件。"""
    result = []
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        label = _RENT.match(line)
        if label and result and _EXTRAS.search(result[-1]) and re.match(r"(?i)^asking rate\b", line):
            # 停车等费用栏也使用 Asking Rate，连同独立金额行一起排除。
            if i < len(lines) and (not label[1] or _RENT_HEADER.fullmatch(label[1])) and re.match(r"^\$?\d", lines[i]):
                i += 1
            continue
        if label and i < len(lines):
            header = _RENT_HEADER.fullmatch(label[1])
            if header and re.fullmatch(r"\$?\s*(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?", lines[i]):
                line = "Lease Rate $" + lines[i].lstrip("$") + "/SF/" + header[1]
                i += 1
            else:
                value = label[1] or lines[i]
                after = i if label[1] else i + 1
                if (_SF_AMOUNT.fullmatch(value) and after < len(lines)
                        and (period := re.fullmatch(rf"/\s*({_PERIOD})", lines[after], re.I))):
                    line = "Lease Rate " + value + "/" + period[1]
                    i = after + 1
        result.append(line)
    return result


_CONTINUATION = re.compile(
    r"^(?:[-−–—+/$]|(?:to|through|from|up to|starting|starts at|and up|or more|or higher|"
    r"and above|minimum|maximum|per (?:seat|desk|person))\b(?! space available)|"
    r"\d[\d,.]*$)", re.I)


def _continued(lines: list, after: int, *, area=False) -> bool:
    if after >= len(lines):
        return False
    line = lines[after]
    if area:
        if line.startswith("$"):
            return False
        if _AREA_LINE.fullmatch(line):
            return True
    return bool(_CONTINUATION.match(line))


_PRICING = re.compile(r"^(?:pricing information|get in touch|about\b|location\b|contact us\b)", re.I)
_AVAILABLE = re.compile(r"^spaces available\b", re.I)
# 先取完整数字串，再校验分组。直接搜索合法数字会把“12，232”误读为 232。
_AREA_VALUE = r"(\d(?:(?:[\d.,，．'’\u200b]|[^\S\r\n])*\d)?)"
_AREA_LINE = re.compile(rf"^(?:size\s*:?\s*)?{_AREA_VALUE}\s*{commercialcafe._SF}$", re.I)
_AREA_TOKEN = re.compile(rf"(?<![\d.,，]){_AREA_VALUE}(?=\s*{commercialcafe._SF}\b)", re.I)
_NOT_RENT = re.compile(r"\b(?:upon request|contact (?:a )?broker|contact for|undisclosed|negotiable)\b", re.I)
_EXTRAS = re.compile(r"\b(?:additional rent|electricity|utilities|supplemental rent|maintenance|"
                     r"janitorial|operating expenses|taxes|parking|insurance|CAM|deposit|fees?)\b", re.I)


def _area_digits(raw: str) -> str:
    if "\t" in raw:  # 表格的相邻列
        return ""
    value = re.sub(r"\s*[,，]\s*", ",", raw)
    if not re.fullmatch(r"[1-9]\d*|[1-9]\d{0,2}(?:(?:,\d{3})+|(?:\s+\d{3})+)", value):
        return ""
    return re.sub(r"[,\s]", "", value)


def _area_terms(text: str) -> tuple[str, str, bool]:
    """只规范面积，保留原始报价、套间编号及区间标记。错误分组不能参与核价。"""
    # 没有逗号的独立数字行可能属于别的字段，不能擅自拼接或只取后一行。
    invalid = bool(re.search(rf"(?im)^\d+[,，]?\n{_AREA_VALUE}\s*{commercialcafe._SF}\b", text))

    def normalize(match):
        nonlocal invalid
        digits = _area_digits(match[1])
        prefix = text[text.rfind("\n", 0, match.start()) + 1:match.start()]
        if not digits or re.search(r"(?i)\b(?:floor|level|suite|ste\.?|unit|room|building)\s*[:#]?\s*$", prefix):
            invalid = True
        return digits or match[1]

    price, area, uncertain = commercialcafe._terms(_AREA_TOKEN.sub(normalize, text))
    return price, "" if invalid else area, uncertain or invalid


def _rate_fields(lines: list) -> list:
    """只取租金标签自己的值，不在后续套间或停车费用里寻找第一个美元数。"""
    values = []
    for i, line in enumerate(lines):
        match = _RENT.match(line)
        if not match:
            continue
        value = match[1] or (lines[i + 1] if i + 1 < len(lines) else "")
        after = i + (1 if match[1] else 2)
        if _continued(lines, after):
            value += " and up"
        values.append(rent_part(value))
    return values


def _overview(lines: list) -> list:
    result = []
    in_table = False
    # 页头导航也有 About Us。只在当前挂牌地址之后识别详情分区。
    start = next((i + 1 for i, line in enumerate(lines)
                  if _CITY_STATE.search(line) and _address_at(lines, i)), 0)
    for line in lines[start:]:
        if line.casefold() == "location description":
            continue
        if _AVAILABLE.match(line):
            in_table = True
        if _PRICING.match(line):
            if not line.lower().startswith("pricing information"):
                break
            in_table = False
        if not in_table:
            result.append(line)
    return result


def _detail_rate(lines: list) -> str:
    summary = _overview(lines)
    values = _rate_fields(summary)
    if not values or any(_NOT_RENT.search(v) or _EXTRAS.search(v) for v in values):
        return ""
    if commercialcafe._BY_SEAT.search("\n".join(summary)):
        return ""
    rate, _, uncertain = commercialcafe._terms("\n".join(values))
    return "" if uncertain or any(re.search(r"\+|\band up\b", v, re.I) for v in values) else rate


_USE = (r"(?:virtual offices?|(?:dedicated|hot|shared|open|coworking) desks?(?: - co-?working)?|"
        r"desk space|meeting rooms?|conference rooms?|open workspace|"
        r"co-?working(?: spaces?)?|(?:private|serviced|shared|executive|medical|general|traditional) offices?|"
        r"office(?: space)?|medical|healthcare|flex(?: space)?|industrial|warehouse|retail|land|"
        r"restaurant|mixed[- ]use|laboratory|life sciences|showroom|residential|hospitality)")
_USE_LINE = re.compile(rf"(?P<use>{_USE}(?:\s*(?:[,/&]|and|or)\s*{_USE})*)(?: for (?:sale/)?lease)?", re.I)
_BUILDING_AREA = _AREA_VALUE + r"\s*(?:sf|sq\.?\s*ft\.?|square (?:foot|feet))"
_AVAILABLE_DATE = re.compile(
    r"(?im)^(?:available(?: (?:date|on|from))?|date available|availability(?: date)?|possession)"
    r"\s*:?\s*(now|immediate(?:ly)?|today|asap|upon (?:request|execution)|negotiable|tbd|"
    r"\d{1,2}/(?:\d{1,2}/)?\d{4}|\d{4}-\d{2}-\d{2}|q[1-4] \d{4}|"
    r"(?:in )?\d+(?:\s*[-–]\s*\d+)? (?:days?|weeks?|months?)(?: (?:after|from) lease signing)?|"
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? (?:\d{1,2},? )?\d{4})$")


def _lease_metadata(lines: list) -> dict:
    """按同一套间或楼栋的独立字段取原文。Available 状态本身没有起租时间。"""
    # CBRE 将用途和日期合并为一个标题，如 Office For Lease - Available Immediately。
    lines = [field for line in lines for field in re.split(
        r"(?i)(?<= lease)\s+[-–—]\s+(?=available\b)|(?<=/lease)\s+[-–—]\s+(?=available\b)", line)]
    body = "\n".join(lines)
    uses = []
    for i, line in enumerate(lines):
        label = re.fullmatch(r"(?:property type|space (?:type|use)|use type|primary use)\b\s*:?\s*(.*)", line, re.I)
        if label:
            value = label[1] or (lines[i + 1] if i + 1 < len(lines) else "")
            if re.fullmatch(r"[A-Za-z][A-Za-z /,&()-]{1,70}", value) and value.lower() not in ("status", "available", "size", "price"):
                uses.append(value)
        elif match := _USE_LINE.fullmatch(line):
            uses.append(match["use"])
    dates = set(_AVAILABLE_DATE.findall(body))
    # 只认有明确楼栋限定的面积，不能用 Total Space Available 或容量换算。
    areas = re.findall(rf"(?im)^(?:total )?(?:building (?:size|area|square footage)|property size)\s*:?\s*{_BUILDING_AREA}$", body)
    areas += re.findall(rf"(?im)^(?:total )?building(?: size)? \(?sf\)?\s*:?\s*{_AREA_VALUE}$", body)
    areas += re.findall(rf"(?i)\b(?:a|an|the) {_BUILDING_AREA} (?:office )?building\b", body)
    totals = {int(size) for a in areas if (size := _area_digits(a))}
    return {"use_type": " / ".join(dict.fromkeys(uses)),
            "available_date": dates.pop() if len(dates) == 1 else "",
            "building_sf": totals.pop() if len(totals) == 1 else None}


def _detail_metadata(lines: list, spaces=None) -> dict:
    metadata = _lease_metadata(_overview(lines))
    if spaces:
        uses = dict.fromkeys(s["use_type"] for s in spaces if s.get("use_type"))
        if not metadata["use_type"] or (len(uses) > 1 and not re.search(r"[/&,]|\b(?:and|or)\b", metadata["use_type"], re.I)):
            metadata["use_type"] = " / ".join(uses)
        if len(spaces) == 1:
            metadata["available_date"] = spaces[0]["available_date"]
    return metadata


def _has_contact_form(text: str) -> bool:
    return bool(re.search(
        r"(?im)^(?:your name|first name)\s*$[\s\S]{0,500}^(?:send (?:message|inquiry)|submit inquiry)$",
        text))


def _detail_spaces(lines: list, rate: str) -> list:
    """套间单独核价。整栋单价可用于未另标价的套间，整栋总价不能复制到每一间。"""
    blocks = []
    in_table = False
    for ln in lines:
        if _AVAILABLE.match(ln):
            in_table = True
            continue
        if not in_table:
            continue
        if _PRICING.match(ln):
            break
        label = _SUITE_LINE.match(ln)
        if label:
            # “Suite B110 is contiguous with Suite B115, ...” 是合并面积说明，
            # 不创建第二个 B110，也不让说明中的 RSF 覆盖挂牌单元的实际面积。
            if re.match(r"(?i)^\s+(?:is|can be|may be)\s+(?:contiguous|combined|joined)\b",
                        ln[label.end():]):
                continue
            blocks.append([label[0], ln[label.end():].strip()])
        elif blocks:
            blocks[-1].append(ln)
    out = []
    overview = _overview(lines)
    building = _lease_metadata(overview)
    unknown_period = not rate and any("$" in s for s in _rate_fields(overview))
    for name, *values in blocks:
        text = "\n".join(values)
        if re.search(r"(?im)^\s*(?:status\s*:?\s*)?(?:leased|unavailable|not available|occupied|withdrawn)\b", text):
            continue
        # 明确单列的费用及其紧随的金额不属于基础租金。
        rent_lines = [rent_part(v) for i, v in enumerate(values) if not _EXTRAS.search(rent_part(v))
                      and not (i and _EXTRAS.search(values[i - 1]) and v.startswith("$"))]
        rent_text = "\n".join(rent_lines)
        # 单套间有时只标 $23/sqft。只有本挂牌明确的同额每平方英尺
        # 报价才能补足周期，不能把裸金额、不同费率或其他套间的单价套过来。
        if len(blocks) == 1 and "/SF/" in rate and rent_text.count("$") == 1:
            partial = re.search(r"(?im)^\$([\d,]+(?:\.\d+)?)\s*/\s*(?:sf|sqft)$", rent_text)
            tail = rent_text[partial.end():].strip() if partial else ""
            if (partial and partial[1] == rate[1:].split("/")[0]
                    and (not tail or re.match(r"(?i)^(?:status|lease type)\b", tail))):
                rent_text = rent_text[:partial.start()] + rate + rent_text[partial.end():]
        local, size, uncertain = _area_terms(rent_text)
        own_rate = bool(_rate_fields(rent_lines) or _NOT_RENT.search(rent_text) or "$" in rent_text)
        if not own_rate and ("/SF/" in rate or len(blocks) == 1):
            local = rate
        uncertain = bool(uncertain or not size or (not own_rate and unknown_period)
                         or any(("$" in line and _continued(rent_lines, i + 1))
                                or (_AREA_LINE.fullmatch(line) and _continued(rent_lines, i + 1, area=True))
                                for i, line in enumerate(rent_lines))
                         or re.search(r"(?im)^(?:and up\b|\+|starting at\b|/\s*(?:mo|yr)\b)", rent_text)
                         or re.search(r"\$[^\n]*(?:\+|\band up\b)", rent_text, re.I)
                         or (local and _NOT_RENT.search(rent_text)))
        monthly = monthly_price(local, size) if local and not uncertain else None
        metadata = _lease_metadata(values)
        out.append({"name": name, "size": size, "rate": local,
                    **{k: metadata[k] or v for k, v in building.items()},
                    "monthly": round(monthly, 2) if monthly else None,
                    "price_uncertain": uncertain, "raw_price": raw_quote(text) if own_rate else
                    raw_quote("\n".join([rate, text]))})
    return out


def _detail_area(lines: list, spaces: list) -> str:
    if spaces:
        return spaces[0]["size"] if len(spaces) == 1 else ""
    if any(_AVAILABLE.match(ln) for ln in lines):
        return ""  # 有套间表但解析失败或均已出租，不能套用楼栋面积。
    # 不采用最小面积或范围端点。只有可租总面积明确且无分租冲突才可计算。
    sizes = set()
    for i, line in enumerate(lines):
        match = re.match(r"^(?:(?:total|minimum|maximum) space available|(?:total )?available space|space available|available (?:area|size))\b\s*:?\s*(.*)$", line, re.I)
        if match:
            value = match[1] or (lines[i + 1] if i + 1 < len(lines) else "")
            area = _AREA_LINE.fullmatch(value)
            if _continued(lines, i + (1 if match[1] else 2), area=True):
                return ""
            if not area or not (size := _area_digits(area[1])):
                return ""
            sizes.add(size)
    if not any(re.match(r"^(?:total space available|(?:total )?available space|space available|available (?:area|size))\b", ln, re.I) for ln in lines):
        return ""
    return sizes.pop() if len(sizes) == 1 else ""


def suite_quote_issue(spaces: list, overview: str) -> str:
    """只解释未核价的套间，不参与计价或放行。"""
    quotes = [s.get("raw_price") or "" for s in spaces]
    if any(re.search(r"\$\s*[\d,.]+(?:/sqft)?\s*(?:[-–—]|to)\s*\$?\d", q, re.I)
           for q in [overview or "", *quotes] if not _EXTRAS.search(q)):
        return "仅有报价区间，无法确认套间月租"
    if any(_SF_AMOUNT.fullmatch(line.strip()) for q in quotes for line in q.splitlines()):
        return "套间每平方英尺报价未注明按月或按年"
    if not any("$" in q for q in quotes) and "$" not in (overview or ""):
        return "未读取到套间租金，需询价"
    if any("$" in q and not (s.get("size") or s.get("area")) for s, q in zip(spaces, quotes)):
        return "套间报价缺少可确认的对应面积"
    return "套间报价单位、范围或面积无法核实"


def _detail_agents(lines: list, limit: int = 2) -> str:
    if "Get in touch" not in lines:
        return ""
    start = lines.index("Get in touch") + 1
    names = []
    for ln in lines[start:start + 14]:
        if ln.startswith(("Search Results", "Contact For Details", "Other properties")) or re.match(
                r"(?i)^(?:your|first|full) name\b", ln):
            break
        if _person_like(ln):
            names.append(ln)
        if len(names) >= limit:
            break
    return " / ".join(names)


def _associated_contacts(lines: list) -> list:
    """只认 Associated Contacts 下连续的姓名和直联值。姓名、头像缩写或表单会截断名片。"""
    contacts = []
    for i, line in enumerate(lines):
        if line.rstrip(":").casefold() != "associated contacts":
            continue
        j = i + 1
        while j < len(lines):
            name = re.sub(r"(?i),\s*(?:ccim|sior)$", "", lines[j])
            if not _person_like(name):
                break
            j += 1
            if j < len(lines) and re.fullmatch(r"Lic:\s*[0-9]{8}", lines[j], re.I):
                j += 1
            values = []
            while j < len(lines):
                value = re.sub(r"(?i)^(?:phone|tel|email|mailto)\s*:\s*", "", lines[j])
                if not re.fullmatch(r"\+?[\d(). -]{10,22}|[\w.+'-]+@[\w.-]+\.[a-zA-Z]{2,}", value):
                    break
                values.append(value)
                j += 1
            if values:
                fields = commercialcafe._broker_fields("", [{"name": name, "text": "\n".join(values)}])
                sanitize_contact(fields)
                if fields["phone"] or fields["email"]:
                    contacts.append({"name": name, "phone": fields["phone"], "email": fields["email"]})
            if j < len(lines) and re.fullmatch(r"[A-Z]{2,4}", lines[j]):
                j += 1
    return contacts


def _contact_fields(lines: list, revealed: list) -> dict:
    """同名重复出现时整张选取信息最完整的一张，不跨卡拼字段。"""
    by_name, values = {}, []
    building = _detail_address(lines)[0].casefold()
    for card in [*_associated_contacts(lines), *revealed]:
        if card["name"].casefold() == building or not _person_like(card["name"]):
            continue
        key = identity(card["name"])[0]
        card = dict(card)
        sanitize_contact(card)
        values.append((key, card.get("phone", ""), card.get("email", "")))
        score = 2 * bool(card["phone"]) + bool(card["email"])
        if score > by_name.get(key, (0,))[0]:
            by_name[key] = (score, card)
    contacts = [card for _, card in by_name.values()]
    best = max(by_name.values(), key=lambda pair: pair[0])[1] if contacts else {}
    body = "\n".join(lines)
    form = _has_contact_form(body) or bool(re.search(
        r"(?im)^name\*?\nemail\*?\n(?:role\n)?(?:company\n)?telephone\*?\nmessage\nsend$", body))
    if ambiguous_contacts(values):
        return {"contacts": [], "contact_verified_card": False, "identity_conflict": True,
                "agent": "", "phone": "", "email": "", "contact_form": form}
    return {"contacts": contacts, "contact_verified_card": bool(best),
            "agent": best.get("name") or next((name for name in _detail_agents(lines).split(" / ")
                                                if name.casefold() != building), ""),
            "phone": best.get("phone", ""), "email": best.get("email", ""),
            "contact_form": form}


def _visible_lines(pg) -> list:
    try:
        body = pg.evaluate("() => document.body.innerText")
        return _detail_lines(body) if isinstance(body, str) else []
    except Exception:
        return []


def _reveal_contacts(pg) -> list:
    """逐个展开经纪人卡片的电话/邮箱。

    实测（US-SMPL-217104）：电话/信封是 <button class="...brokerContactLink">，
    里面只有 svg 图标、没有文字，而且 `vis=false`（offsetWidth=0），
    普通 click 必然 TimeoutError；必须先 dispatchEvent('click') 才会把
    `<a href="tel:...">` / `<a href="mailto:...">` 填上真实值。
    同一时刻页面上只保留「刚刚展开的那一个」经纪人的链接，所以必须点一个读一个。
    """
    out = []
    try:
        brokers = pg.query_selector_all("[class*='brokerCard__broker']")
    except Exception:
        return out
    for el in brokers:
        try:
            cls = el.get_attribute("class") or ""
            if "__brokers" in cls or "__brokerInfo" in cls:
                continue
            lines = [x.strip() for x in (el.inner_text() or "").splitlines() if x.strip()]
            if not lines:
                continue
            name = re.sub(r"(?i),\s*(?:ccim|sior)$", "", lines[0])
            # 嵌套节点会把 "Phone  Email" 当成一行姓名一起抓进来，必须排除
            if not _person_like(name):
                continue
            if any(_person_like(line) for line in lines[1:]):
                continue
            # 先保留已公开的链接，逐个读取可能互相覆盖的电话和邮箱。绝不触发表单。
            read_links = """card => [...card.querySelectorAll('a[href^="tel:" i],a[href^="mailto:" i]')]
                .filter(a => !a.closest('footer,nav,form') && a.getClientRects().length &&
                    getComputedStyle(a).visibility === "visible" && !/[*•]|support|customer service/i.test(a.innerText))
                .map(a => a.getAttribute("href"))"""
            links = el.evaluate(read_links)
            if not all(any(h.lower().startswith(s) for h in links) for s in ("tel:", "mailto:")):
                for btn in el.query_selector_all("button[class*='brokerContactLink']"):
                    if not btn.evaluate("""b => !b.form && !b.closest('form,nav,footer') && !b.disabled &&
                            (!b.hasAttribute('type') || b.type === 'button') &&
                            !/submit|send|inquir|request/i.test(b.innerText + ' ' + b.getAttribute('aria-label'))"""):
                        continue
                    btn.dispatch_event("click")
                    pg.wait_for_timeout(700)
                    # CBRE 也会在卡片之外打开具名弹层。以弹层自己的姓名归属，
                    # 切勿把上一位尚未消失的号码挂给本次所点的经纪人。
                    out.extend(_associated_contacts(_visible_lines(pg)))
                    links.extend(el.evaluate(read_links))
            plain = "" if el.query_selector("form,input,textarea") else "\n".join(lines[1:])
            fields = commercialcafe._broker_fields("", [{"name": name, "links": links, "text": plain}])
            sanitize_contact(fields)
            tel, mail = fields["phone"], fields["email"]
            if tel or mail:
                out.append({"name": name, "phone": tel, "email": mail})
        except Exception:
            continue
    return out


def _detail_fields(data: dict) -> dict:
    """离线与浏览器共用的单个 CBRE 挂牌正文解析入口。"""
    lines = _detail_lines(data.get("text", ""))
    if not lines:
        return {"status": "fail"}
    if re.search(r"\bfor sale\b", " ".join(lines[:8]), re.I) and not re.search(
            r"\blease\b", " ".join(lines[:8]), re.I):
        return {"gone": True}
    building, address = _detail_address(lines)
    if not address:
        return {"unverified_address": True}
    rate = _detail_rate(lines)
    spaces = _detail_spaces(lines, rate)
    area = _detail_area(lines, spaces)
    info = {"building": building, "address": address, "spaces": spaces, "price": rate,
            "raw_price": raw_quote("\n".join(_overview(lines))), "area": area,
            "price_uncertain": bool(spaces or not rate or not area),
            "photo_urls": list(data.get("imgs") or []),
            **_detail_metadata(lines, spaces), **_contact_fields(lines, [])}
    info["contact_form"] = bool(data.get("contact_form") or info["contact_form"])
    return info


def _refresh_detail_photos(pg, listing_url: str, existing: list) -> list:
    """补读异步图库；最多两次快照、一次短等待，始终限定同一挂牌。"""
    photos = list(dict.fromkeys(existing or []))
    expected = _listing_id(listing_url)
    if not expected:
        return photos
    for attempt in range(2):
        if len(photos) >= 3 or _listing_id(pg.url) != expected:
            break
        try:
            if attempt:
                pg.wait_for_timeout(400)
            if _listing_id(pg.url) != expected:
                break
            snapshot = pg.evaluate(_DETAIL_JS) or {}
            if _listing_id(pg.url) != expected:
                break
            photos = list(dict.fromkeys([*photos, *(snapshot.get("imgs") or [])]))
        except Exception:
            break
    return photos


def fetch_broker_info(listing_url: str) -> dict:
    """打开 CBRE 详情页，解析套间表/单价/面积/经纪人 + 点击展开电话邮箱。"""
    info = {"price": "", "agent": "", "phone": "", "email": "", "area": "",
            "spaces": [], "photo_urls": [], "address": "", "building": "",
            "contacts": [], "contact_verified_card": False}
    if not _listing_id(listing_url):
        return info
    pg = browser.new_page_in(_PROFILE)
    try:
        _open(pg, listing_url, _DETAIL_READY, tries=3, wait=8000)
        if _listing_id(pg.url) != _listing_id(listing_url):
            info["gone"] = True
            return info
        # 联系按钮和租金标题早于套间表出现。等同一挂牌的报价及表格稳定。
        body, previous = "", None
        for attempt in range(9):
            body = pg.evaluate("() => document.body.innerText") or ""
            if commercialcafe._blocked(body):
                return {**info, "blocked": True, **listing_access.verification_fields(body)}
            snapshot = _detail_lines(body)
            rate = _detail_rate(snapshot)
            table = _detail_spaces(snapshot, rate)
            address = _detail_address(snapshot)[1]
            current = (address, rate, table, _detail_area(snapshot, table))
            if address and current == previous and (
                    (rate and table and any(s["monthly"] for s in table))
                    or (attempt >= 4 and rate and current[-1])
                    or (attempt >= 4 and _NOT_RENT.search(body))):
                break
            previous = current
            if attempt < 8:
                pg.wait_for_timeout(1000)
        try:
            extra = pg.evaluate(_DETAIL_JS) or {}
        except Exception:
            extra = {}
        if _listing_id(pg.url) != _listing_id(listing_url):
            info["gone"] = True
            return info
        info.update(_detail_fields({**extra, "text": body or extra.get("text", "")}))
        if not info["address"] or info.get("identity_conflict"):
            return info
        revealed = _reveal_contacts(pg)
        # 最后一次点击可能比名片 DOM 更新更晚。仅以最终快照补联系人，不覆盖已稳定的套间表。
        final = _visible_lines(pg)
        if not info["contacts"] and not revealed and "Get in touch" in final:
            for _ in range(3):
                if _associated_contacts(final) or _listing_id(pg.url) != _listing_id(listing_url):
                    break
                pg.wait_for_timeout(400)
                final = _visible_lines(pg) or final
        if _listing_id(pg.url) != _listing_id(listing_url):
            return {"gone": True, "contacts": [], "contact_verified_card": False}
        if final and _detail_address(final)[1] not in ("", info["address"]):
            return {"unverified_address": True, "contacts": [], "contact_verified_card": False}
        contacts = _contact_fields(final, [*info["contacts"], *revealed])
        contacts["contact_form"] |= info["contact_form"]
        if contacts.get("identity_conflict"):
            info.update(contacts)
            return info
        contacts["agent"] = contacts["agent"] or info["agent"]
        info.update(contacts)
        info["photo_urls"] = _refresh_detail_photos(pg, listing_url, info["photo_urls"])
        if _listing_id(pg.url) != _listing_id(listing_url):
            return {"gone": True, "contacts": [], "contact_verified_card": False}
        supplement_phone(pg, listing_url, info)
        if info.get("agent"):
            info["profile_url"] = extract_profile_url(pg, info["agent"], listing_url)
        loaded_photos.expect(pg, info)
    except _PageError as e:
        return {**info, **e.result}
    except Exception:
        info["status"] = "fail"
    finally:
        browser.safe_close(pg)
    return info


def candidates_from_urls(urls: list, *, fetch_detail=None) -> dict:
    """手动贴 CBRE 详情页链接：解析出地址/单价/套间表/电话/邮箱后交给 pipeline。

    注意：手动链接不经过列表页，所以价格与联系方式全都从详情页取。
    """
    links = [u for u in urls or () if u and u.strip()]
    result = listing_access.manual_details(
        links, fetch_detail or fetch_broker_info, client=browser,
        accept=lambda d: d.get("price") or d.get("spaces"))
    out = result["candidates"]
    for info in out:
        info["undisclosed"] = False
    if result.get("blocked") or result.get("cancelled") or result.get("failed_count"):
        return result
    problems = len(links) - len(out)
    if not out:
        return {"status": "fail", "screenshot": "",
                "message": f"CBRE 链接未解析出价格/套间（{problems} 条），"
                           f"请确认是 cbre.com/properties/details 详情页链接",
                "candidates": []}
    msg = f"手动链接解析出 {len(out)} 个 CBRE 候选"
    if problems:
        msg += f"（{problems} 条未解析到价格/套间，已跳过）"
    return {"status": "pass", "message": msg, "candidates": out, "screenshot": ""}
