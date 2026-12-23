"""CommercialSearch 复用 CommercialCafe 的卡片解析，按页面控件顺序换页。"""
from contextlib import closing
import re
from urllib.parse import urlsplit

from .. import browser, card_capture, store
from ..addrutil import matches_location
from . import commercialcafe as _cc
from . import listing_access

_BASE = "https://www.commercialsearch.com"
DETAIL_IS_PRICE_SOURCE = True
SEQUENTIAL_PAGES = True

# 站点可能忽略 ?Page=。保留原标签页的筛选状态，仅操作结果列表的翻页控件。
_NEXT_JS = r"""
target => {
    const pager = '[class*="pagination" i], [class*="pager" i], [aria-label*="pagination" i]';
    const options = [];
    let end = false;
    for (const el of document.querySelectorAll('a,button,[role="button"],[data-page]')) {
        if (!el.getClientRects().length || getComputedStyle(el).visibility !== "visible" ||
            el.closest('footer,header,[class*="carousel" i],[class*="slider" i]')) continue;
        const label = (el.getAttribute("aria-label") || el.title || el.innerText || "").trim();
        const inPager = el.closest(pager);
        const more = /^(?:load|show|view) more (?:listings|results|properties)$/i.test(label) ||
            (/^(?:load|show|view) more$/i.test(label) &&
             (inPager || el.closest('[class*="results" i],[class*="listings" i]')) &&
             !el.closest('aside,form,article,[class*="filter" i],[class*="facet" i],[class*="card" i]'));
        const number = inPager && [el.dataset.page, label, (el.innerText || "").trim()]
            .some(s => s === String(target) || new RegExp("^page\\s+" + target + "$", "i").test(s || ""));
        const next = el.rel === "next" || /^next page$/i.test(label) ||
            (inPager && (/^(?:next|[›»>→])$/i.test(label) || /next/i.test(el.className)));
        if (!more && !next && !number) continue;
        if (el.matches(':disabled,[aria-disabled="true"]') || el.closest('.disabled,[aria-disabled="true"]')) {
            if (next) end = true;
            continue;
        }
        const a = el.closest("a[href]");
        if (a && (a.origin !== location.origin || a.target === "_blank" ||
            !/^\/(?:office|commercial-real-estate)\/us\//i.test(a.pathname))) continue;
        options.push({el, priority: number ? 0 : next ? 1 : 2, kind: more ? "more" : "next"});
    }
    if (!options.length) return end ? "end" : "";
    const best = options.sort((a, b) => a.priority - b.priority)[0];
    best.el.click();
    return best.kind;
}
"""


def _on_site(url: str) -> bool:
    parts = urlsplit(url or "")
    return (parts.scheme in {"http", "https"} and
            parts.hostname in {"www.commercialsearch.com", "commercialsearch.com"})


def _detail_url(url: str) -> bool:
    return _on_site(url) and urlsplit(url).path.startswith("/commercial-property/")


def _card_snapshot(raw):
    """按挂牌链接核对完整性。重复展示可以合并，同一链接指向不同地址时不能选其一。"""
    keys, cards = set(), {}
    for card in raw:
        if not _detail_url(card.get("url")):
            continue
        key = store.canonical_listing_url(card["url"])
        keys.add(key)
        address = _cc._address(card.get("text") or "")
        if not address:
            cards.setdefault(key, card)
            continue
        if key in cards:
            old_address = _cc._address(cards[key].get("text") or "")
            if old_address and old_address != address:
                return {}, "同一挂牌链接的地址冲突"
            if old_address:
                continue
        cards[key] = card
    if not keys:
        return {}, "未识别到本站挂牌链接"
    return cards, ""


def _read_cards(pg, previous: set, diagnostics=None) -> dict:
    """等待异步换页，卡片次序、追踪参数和末尾斜杠变化不算新挂牌。"""
    prior = None
    for attempt in range(8):
        if attempt:
            pg.wait_for_timeout(900)
        try:
            raw = pg.evaluate(_cc._CARDS_JS)
        except Exception:
            raw = None
        if not isinstance(raw, list):
            cards, reason = {}, "页面脚本读取失败"
        else:
            cards, reason = _card_snapshot(raw)
        if diagnostics is not None and raw != []:
            diagnostics["empty"] = False
        missing = [key for key, card in cards.items() if not _cc._address(card.get("text") or "")]
        if cards and cards == prior and (not missing or attempt == 7) and (cards.keys() - previous or attempt == 7):
            if diagnostics is not None:
                diagnostics["skipped"] = missing
            return cards
        if diagnostics is not None:
            diagnostics["reason"] = reason or "挂牌内容尚未连续两次稳定"
        prior = cards
    return {}


def _stop(message: str, shot: str = "", *, blocked: bool = False) -> dict:
    return {"status": "fail", "message": f"CommercialSearch {message}", "candidates": [],
            "screenshot": shot, "total_pages": 0, "blocked": blocked}


def search_pages(city: str, state: str, price_min: int, price_max: int,
                 limit: int | None = None, tag: str = "search"):
    """在同一标签页读取新挂牌。未证实后续页可用时，只结束本来源。"""
    pg = None
    denied = None

    def on_response(response):
        # 点击翻页的导航没有 goto 返回值。只认本站主文档，忽略广告、子框架和资源请求。
        nonlocal denied
        if (response.status in (401, 403, 429) and response.request.is_navigation_request()
                and _on_site(response.url) and response.frame == pg.main_frame):
            denied = listing_access.check_response("CommercialSearch", response)

    try:
        pg = browser.new_page_in(_cc._PROFILE)
        url = _cc._list_url(city, state, 1, _BASE, price_max=price_max)
        response = listing_access.open_page(pg, url, client=browser, wait=2000)
        if error := listing_access.check_response("CommercialSearch", response):
            yield error
            return
        pg.on("response", on_response)
        seen, identified, addresses = set(), set(), set()
        mode, number = "", 1
        while True:
            if denied:
                yield denied
                return
            _cc._wait_challenge(pg)
            # 仅连续读到空列表且正文明确无结果，才能把该页记为末页。
            diagnostics = {"empty": True}
            cards = _read_cards(pg, seen, diagnostics)
            body = (pg.evaluate("() => document.body.innerText") or "").lower()
            # 异步列表仍在加载时只重读当前标签，不二次点击“下一页”。
            empty = diagnostics["empty"] and _cc._NO_RESULTS.search(body.strip())
            if not denied and not cards and not _cc._blocked(body) and not empty:
                cards = _read_cards(pg, seen, diagnostics)
                body = (pg.evaluate("() => document.body.innerText") or "").lower()
            shot = card_capture.shot(browser.shot, pg, f"{tag}_commercialsearch", pending_fonts=True)
            if denied:
                yield denied
                return
            if not _on_site(pg.url) or re.fullmatch(
                r"/(?:commercial-real-estate|office)/us/[a-z]{2}/?", urlsplit(pg.url).path, re.I
            ):
                yield _stop("搜索未停留在指定城市，忽略该页", shot)
                return
            if _cc._blocked(body):
                yield {**_stop("页面被拦截", shot, blocked=True), **listing_access.verification_fields(body)}
                return
            if cards and _cc._NO_RESULTS.search(body.strip()):
                yield _stop(f"第 {number} 页同时出现挂牌和无结果提示，未确认完整", shot)
                return
            if not cards:
                result = _cc._empty_search_page("CommercialSearch", number, body if diagnostics["empty"] else "", shot)
                if not result["not_found"] and diagnostics.get("reason"):
                    result["message"] = f"CommercialSearch 第 {number} 页{diagnostics['reason']}，未确认完整"
                yield {**result, "retryable": False}
                return
            meta = pg.evaluate(_cc._PAGES_JS) or {}
            current = int(meta.get("current") or 0)
            total = int(meta.get("totalListings") or 0)
            linked = int(meta.get("maxPage") or 0)
            estimate = max(linked, (total + 29) // 30)
            marker = None if not current or mode == "more" else current == number
            if marker is False:
                yield _stop(f"请求第 {number} 页实际显示第 {current} 页，停止翻页", shot)
                return
            readable = {key for key, card in cards.items() if _cc._address(card.get("text") or "")}
            fresh = (cards.keys() - seen) | (readable - identified)
            if not fresh and not (marker and linked > number):
                yield _stop(f"第 {number} 页没有新挂牌，停止重复读取", shot)
                return
            seen.update(cards)
            identified.update(readable)
            candidates = []
            outside = 0
            for key, card in cards.items():
                if key not in fresh:
                    continue
                parsed = _cc._parse_card(card.get("text", ""))
                address = parsed["address"]
                if not address:
                    card_capture.missing(key, card)
                    continue
                if not matches_location(address, city, state):
                    outside += 1
                    continue
                norm = store.listing_key(address)
                if norm in addresses:
                    continue
                addresses.add(norm)
                candidates.append({**parsed, "listing_url": card["url"], "source": "commercialsearch",
                                   "agent": "", "phone": "", "email": "", "spaces": []})
                if limit and len(candidates) >= limit:
                    break
            skipped = diagnostics.get("skipped", [])
            msg = (f"CommercialSearch 第 {number} 页读取 {len(cards)} 条，"
                   f"新增 {len(candidates)} 个本市候选，排除 {outside} 个异地挂牌")
            if skipped:
                msg += f"，跳过 {len(skipped)} 条缺少可核实地址的挂牌，继续后续页"
            yield {"status": "pass" if candidates else "warn", "message": msg,
                   "candidates": candidates, "screenshot": shot, "total_pages": estimate,
                   "page_ids": [("unresolved:" + key) if key in skipped else key for key in cards],
                   "page_ok": marker, "filtered": not candidates,
                   "rescue_address_only": bool(skipped and not candidates and (number == 1 or marker or mode == "more")),
                   "skipped_count": len(skipped), "skipped_listing_ids": skipped}
            mode = pg.evaluate(_NEXT_JS, number + 1)
            if mode == "end":
                return
            if not mode:
                # 无控件时，只有存在后页证据才试探 URL，仍校验页码及挂牌。
                if linked <= number and (not total or len(seen) >= total or estimate <= number):
                    return
                url = _cc._list_url(city, state, number + 1, _BASE, price_max=price_max)
                response = listing_access.open_page(pg, url, client=browser, wait=2000)
                if error := listing_access.check_response("CommercialSearch", response):
                    yield error
                    return
            else:
                pg.wait_for_timeout(700)
            number += 1
    except Exception as exc:
        yield denied or {**listing_access.navigation_error("CommercialSearch", exc), "retryable": False}
    finally:
        if pg is not None:
            browser.safe_close(pg)


def search_candidates(city: str, state: str, price_min: int, price_max: int,
                      limit: int = 30, tag: str = "search", page: int = 1) -> dict:
    """兼容单页调用，流水线通过 search_pages 在同一标签页翻页。"""
    target = max(1, int(page or 1))
    with closing(search_pages(city, state, price_min, price_max, limit, tag)) as pages:
        for idx, result in enumerate(pages, 1):
            if idx == target or result.get("not_found") or result["status"] == "fail":
                return result
    return {"status": "warn", "message": f"CommercialSearch 没有第 {target} 页",
            "candidates": [], "screenshot": "", "total_pages": 0, "not_found": True}


def _detail_fields(data: dict) -> dict:
    """两站挂牌表格按 Space Type 分隔套间，字段和费用校验共用。"""
    return _cc._detail_fields(data)


def fetch_broker_info(listing_url: str) -> dict:
    if not _detail_url(listing_url):
        return {"gone": True}
    data = _cc.fetch_broker_info(listing_url, parse_detail=_detail_fields)
    if data.get("address") or data.get("gone") or data.get("blocked") or data.get("status") == "fail":
        return data
    return {"unverified_address": True}


def candidates_from_urls(urls: list, *, fetch_detail=None) -> dict:
    return _cc.candidates_from_urls([u.strip() for u in urls if u and _detail_url(u.strip())],
                                    fetch_detail=fetch_detail or fetch_broker_info)
