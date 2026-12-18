"""LoopNet / CityFeet 的导航结果与页面内容分开判断。"""
import re
from urllib.parse import urlsplit

from .. import browser


def failure(message, **fields):
    return {"status": "fail", "candidates": [], "screenshot": "", "total_pages": 0,
            "message": message, **fields}


def navigation_error(site, exc):
    # Playwright 异常常含完整重定向 URL 和代理信息，不能原样写入历史记录。
    reason = re.search(r"net::ERR_[A-Z_]+", str(exc))
    return failure(f"{site} 浏览器或导航失败（{reason[0] if reason else type(exc).__name__}）",
                   retryable=type(exc).__name__ == "TimeoutError" or bool(reason and reason[0] == "net::ERR_TIMED_OUT"))


def check_access(site, status, title, body):
    prefix = f"{site}（HTTP {status}）" if status else site
    text = (title + "\n" + body[:600]).lower()
    if status == 429 or "too many requests" in text:
        return failure(f"{prefix} 请求受限，请稍后再试", blocked=True)
    if status in (401, 403) or any(word in text for word in (
        "access denied", "are you a robot", "unusual traffic", "verify you are human",
        "security verification", "checking your browser", "just a moment",
    )) or re.search(r"\bcaptcha\b", text):
        return failure(f"{prefix} 访问被拒或需要验证，请在浏览器中核对该页", blocked=True)
    if status in (404, 410) or any(word in text for word in (
        "page not found", "we can't find what you're looking for", "might have been moved",
    )):
        return failure(f"{prefix} 页面不存在", status="warn", not_found=True)
    if status and status >= 400:
        return failure(f"{prefix} 页面请求失败")
    return None


def same_detail(current, requested):
    """允许 www 前缀和尾斜杠变化，不接受别的挂牌、搜索页或第三方页面。"""
    if not isinstance(current, str):
        return False
    actual, expected = urlsplit(current), urlsplit(requested)
    return (actual.scheme == "https"
            and actual.netloc.lower().removeprefix("www.") == expected.netloc.lower().removeprefix("www.")
            and actual.path.rstrip("/") == expected.path.rstrip("/"))


def detail_page(page, site, url, script, parse, *, client):
    """单次导航，等本挂牌正文和地址就绪；验证/限流立即停止，不重新打开。"""
    response = client.goto_retry(page, url, timeout=25000, wait=0, retries=0,
                                 return_response=True, wait_until="commit")
    status = response.status if response else None
    error = check_access(site, status, "", "")
    if error:
        return {**error, "http_status": status}, ""

    previous, info, body = None, {}, ""
    for attempt in range(31):
        if attempt:
            page.wait_for_timeout(1000)
        if client.stop_requested():
            return failure(f"{site} 任务已终止", http_status=status), ""
        try:
            title = page.title() or ""
            data = page.evaluate(script) or {}
            if isinstance(data, str):
                data = {"body": data}
            body = data.get("body") or ""
            error = check_access(site, status, title, body)
            if error:
                return {**error, "http_status": status}, ""
            if isinstance(page.url, str) and not same_detail(page.url, url):
                return {"unverified_address": True, "http_status": status}, ""
            if not body.strip() or data.get("loading"):
                previous, info = None, {}
                continue
            # 首屏可能仅有标题，其后才有套间表和主图。相邻两次相同才采用。
            if previous == data:
                info = parse(data)
                if info.get("address") and same_detail(page.url, url):
                    return {**info, "http_status": status}, body
            previous = data
        except Exception as exc:
            # 浏览器在正常文档切换时，旧页面的执行上下文可能短暂失效。
            if "execution context was destroyed" not in str(exc).lower():
                raise
            previous, info = None, {}
    return {**info, **failure(f"{site} 详情正文或地址未就绪，未采用图片", retryable=True,
                              unverified_address=True, http_status=status)}, ""


def _search_path(url):
    parsed = urlsplit(url)
    return parsed.hostname, parsed.path.rstrip("/").lower()


def _ready_cards(raw_cards, url):
    host = urlsplit(url).hostname
    prefix = "/listing/" if host == "www.loopnet.com" else "/cont/listing/"
    ready = []
    for card in raw_cards:
        link = urlsplit(card.get("url") or "")
        if (link.scheme == "https" and link.hostname == host and link.path.lower().startswith(prefix)
                and re.search(r"\b[A-Z]{2}\s+\d{5}\b", card.get("text") or "")):
            ready.append(card)
    return ready


def search_page(page, site, url, cards_js, tag):
    """先等响应头，随后可中断地等完整卡片。空壳及客户端跳转都不是末页。"""
    response = browser.goto_retry(page, url, timeout=25000, wait=0, retries=0,
                                  return_response=True, wait_until="commit")
    status = response.status if response else None
    error = check_access(site, status, "", "")
    cards, previous, body = [], [], ""
    if not error:
        for attempt in range(46):
            if browser.stop_requested():
                return [], failure(f"{site} 任务已终止")
            if attempt:
                page.wait_for_timeout(1000)
            try:
                title = page.title() or ""
                body = page.evaluate("() => document.body?.innerText.slice(0, 1600) || ''")
                error = check_access(site, status, title, body)
                if error:
                    break
                current = _ready_cards(page.evaluate(cards_js) or [], url)
                if current and current == previous:
                    cards = current
                    break
                previous = current
            except Exception as exc:
                # 浏览器端重定向期间，旧文档的执行上下文会暂时失效。
                if "execution context was destroyed" not in str(exc).lower():
                    raise
                previous = []
        if not error and _search_path(page.url) != _search_path(url):
            error = failure(f"{site} 未停留在请求的搜索页，未使用跳转后的数据")
        if not cards and not error:
            if not re.search(r"\bloading\b", body, re.I) and re.search(
                    r"\b(?:no (?:matching )?(?:properties|listings|results) found|"
                    r"0 (?:properties|listings|results) found)\b", body, re.I):
                error = failure(f"{site} 未找到匹配房源", status="warn", empty=True)
            else:
                error = failure(f"{site} 未能读取房源卡片，页面加载超时或结构已更改", retryable=True)
    if browser.stop_requested():
        return [], failure(f"{site} 任务已终止")
    result = {"http_status": status, "screenshot": browser.shot(page, tag, pending_fonts=True) or ""}
    if error:
        # 只展示程序构造的搜索链接，不记录站点跳转后附带的会话参数。
        error["message"] += f"。搜索页 {url}"
        return [], {**error, **result}
    return cards, result
