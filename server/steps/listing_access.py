"""各房源站的导航结果与页面内容分开判断。"""
import re
import time
from copy import deepcopy
from urllib.parse import urlsplit

from .. import browser, card_capture


def manual_details(urls, fetch, *, client, screenshot=False, detail_loaded=False, accept=None):
    """手动链接逐条走同一详情读取路径。已读到的部分也保留，遇拒绝立即停止。"""
    candidates, shot, errors = [], "", []

    def finish(result):
        if errors:
            # 只保留链接序号和受控诊断，异常原文可能携带代理凭据或带签名的 URL。
            first = errors[0]
            result.update(failed_count=len(errors), errors=errors)
            result["message"] += (f"；{len(errors)} 条详情未完成"
                                  f"（第 {first['index']} 条：{first['reason']}，{first['error_type']}）")
            if not result.get("blocked") and not result.get("cancelled"):
                result["retryable"] = True
                result["message"] += "，可重试未完成链接"
        return result

    def cancelled():
        return finish({"status": "warn", "cancelled": True, "candidates": candidates,
                       "message": "已停止读取手动链接", "screenshot": shot})

    for index, url in enumerate(urls or (), 1):
        url = (url or "").strip()
        if not url:
            continue
        if client.stop_requested():
            return cancelled()
        try:
            info = (fetch(url, screenshot=not shot) if screenshot else fetch(url)) or {}
            if not isinstance(info, dict):
                raise TypeError("invalid detail result")
        except Exception as exc:
            if client.stop_requested():
                return cancelled()
            name = type(exc).__name__
            if isinstance(exc, RuntimeError) and "读取重试预算已用尽" in str(exc):
                reason = "读取重试预算已用尽"
            elif isinstance(exc, TimeoutError) or name in ("TimeoutError", "ReadDeadlineExceeded"):
                reason = "读取超时"
            else:
                reason = "详情读取异常"
            errors.append({"index": index, "error_type": name, "reason": reason})
            continue
        if (info.get("blocked") or info.get("auth_required") or info.get("requires_verification")
                or info.get("http_status") in (401, 403, 429)):
            return finish({**info, "status": "fail", "blocked": True, "candidates": candidates,
                           "message": info.get("message") or "手动链接访问受限，停止本来源后续读取",
                           "screenshot": info.get("screenshot") or shot})
        if info.get("status") == "fail" and (info.get("retryable") or
                info.get("message") == "读取重试预算已用尽，当前页面待重试"):
            errors.append({"index": index, "error_type": "read_failed", "reason": "详情读取未完成"})
            continue
        if (not info.get("address") or info.get("status") == "fail" or info.get("unverified_address")
                or info.get("gone") or info.get("not_found") or (accept and not accept(info))):
            continue
        shot = shot or info.get("screenshot", "")
        card = dict(info, listing_url=url)
        if detail_loaded:
            card["detail_loaded"] = True
        else:
            # 严格核价的站仍需按原规则合并报价、检查套间和地址，但不必再打开网页。
            card["_preloaded_detail"] = deepcopy(info)
        candidates.append(card)
    return finish({"status": "pass" if candidates else "warn", "candidates": candidates, "screenshot": shot,
                   "message": f"手动链接解析出 {len(candidates)} 个候选房源"})


def failure(message, **fields):
    return {"status": "fail", "candidates": [], "screenshot": "", "total_pages": 0,
            "message": message, **fields}


def navigation_error(site, exc):
    # Playwright 异常常含完整重定向 URL 和代理信息，不能原样写入历史记录。
    reason = re.search(r"net::ERR_[A-Z_]+", str(exc))
    return failure(f"{site} 浏览器或导航失败（{reason[0] if reason else type(exc).__name__}）",
                   retryable=type(exc).__name__ == "TimeoutError" or bool(reason and reason[0] == "net::ERR_TIMED_OUT"))


def response_fields(response):
    """只从浏览器的实际响应取得状态和等待提示，不根据异常文本猜测。"""
    status = getattr(response, "status", None)
    if type(status) is not int:
        return {}
    fields = {"http_status": status}
    url = getattr(response, "url", "")
    if status == 401 or (isinstance(url, str) and re.search(
            r"/(?:login|log-in|sign-in|signin)(?:/|$)", urlsplit(url).path, re.I)):
        fields["auth_required"] = True
    if status not in (401, 403, 429):
        return fields
    try:
        headers = response.headers
    except Exception:
        return fields  # 响应头不可用也保留已确认的状态码
    if isinstance(headers, dict):
        headers = {k.lower(): v for k, v in headers.items()}
        retry = headers.get("retry-after")
        if isinstance(retry, str) and retry.strip():
            fields["retry_after"] = retry
        if str(headers.get("cf-mitigated", "")).lower() == "challenge":
            fields["requires_verification"] = True
    return fields


def check_response(site, response):
    fields = response_fields(response)
    if fields.get("auth_required"):
        code = fields["http_status"]
        return failure(f"{site}（HTTP {code}）需要登录", blocked=True, **fields)
    error = check_access(site, fields.get("http_status"), "", "")
    if error:
        return {**error, **fields}


def detail_error(site, response):
    error = check_response(site, response)
    if error and error.get("not_found"):
        return {"gone": True, "http_status": error["http_status"]}
    return error


def open_page(page, url, *, client, wait):
    """收到拒绝响应头就返回，成功才等待正文和原有渲染时间。"""
    start = time.monotonic()
    response = client.goto_retry(page, url, timeout=60000, wait=0, return_response=True,
                                 wait_until="commit")
    status = getattr(response, "status", None)
    if isinstance(status, int) and status >= 400:
        return response
    if response is not None:
        remaining = max(1, 60000 - int(1000 * (time.monotonic() - start)))
        page.wait_for_load_state("domcontentloaded", timeout=client.navigation_timeout(remaining))
    page.wait_for_timeout(wait)
    return response


def verification_fields(text):
    low = text.lower()
    if re.search(r"\b(?:sign in|log in|login) (?:is required|to (?:continue|access this page))\b", low):
        return {"auth_required": True}
    if any(word in low for word in (
            "are you a robot", "verify you are human", "security verification",
            "checking your browser", "just a moment")) or re.search(r"\bcaptcha\b", low):
        return {"requires_verification": True}
    return {}


def check_access(site, status, title, body):
    prefix = f"{site}（HTTP {status}）" if status else site
    text = (title + "\n" + body[:600]).lower()
    flags = verification_fields(text)
    if status == 429 or "too many requests" in text:
        return failure(f"{prefix} 请求受限，请稍后再试", blocked=True, **flags)
    if status in (401, 403) or flags or "access denied" in text or "unusual traffic" in text:
        return failure(f"{prefix} 访问被拒或需要验证，请在浏览器中核对该页", blocked=True, **flags)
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


def detail_page(page, site, url, script, parse, *, client, stable_key=None):
    """单次导航，等本挂牌正文和地址就绪；验证/限流立即停止，不重新打开。"""
    response = client.goto_retry(page, url, timeout=25000, wait=0, retries=0,
                                 return_response=True, wait_until="commit")
    status = response.status if response else None
    error = check_response(site, response)
    if error:
        return {**error, "http_status": status}, ""

    previous, info, body = None, {}, ""
    reason = "正文未加载"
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
            if stable_key and data.get("identity_conflict"):
                return {"unverified_address": True, "identity_conflict": True, "http_status": status}, ""
            if not body.strip() or data.get("loading"):
                previous, info = None, {}
                reason = "正文未加载"
                continue
            if stable_key:
                # 只比较当前挂牌的结构化字段。广告、推荐和倒计时不参与判稳。
                info = parse({**data, "title": title})
                if not info.get("address") or info.get("unverified_address"):
                    previous = None
                    reason = "地址解析失败"
                    continue
                reason = "关键字段未稳定"
                current = stable_key(info)
                if current is not None and current == previous and same_detail(page.url, url):
                    return {**info, "http_status": status}, body
                previous = current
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
    if stable_key:
        # 超时时不外传最后一帧的未核实报价、联系人或图片。
        conflict = bool(info.get("address_conflict"))
        return failure(f"{site} 详情页正文或地址未就绪（{reason}），未采用图片",
                       retryable=not conflict, unverified_address=True, http_status=status,
                       identity_conflict=conflict, detail_error=reason), ""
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
    error = check_response(site, response)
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
    result = {"http_status": status, "screenshot": card_capture.shot(browser.shot, page, tag, pending_fonts=True) or ""}
    if error:
        # 只展示程序构造的搜索链接，不记录站点跳转后附带的会话参数。
        error["message"] += f"。搜索页 {url}"
        return [], {**error, **result}
    return cards, result
