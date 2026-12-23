"""步骤2：Smarty US Street Address API 验证地址有效性（含缓存与每日额度）。

返回结构（pipeline 约定）：
  status: pass | fail | suspect | quota
  message: 中文结果描述（fail 缺房间号时需含 "缺房间号"/"N1" 以触发 Suite 挖掘）
  screenshot: 结果卡截图路径
  standard_address: USPS 标准化地址
"""
import html
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path

import httpx

from .. import browser, config, provider_http, proxy_runtime, store
from ..smarty_retry import current_policy, retry_after


# 保留独立子进程 curl 主通道，避免把原有的 TLS 隔离整体撤销。
# 仅严格确认请求未发送的建连失败，才在下一次已有预算中启用暖连接。
# 后续记录可复用该工人同代次的暖连接；未知传输状态绝不自动重放。
_SMARTY_URL = "https://us-street.api.smartystreets.com/street-address"
_CURL = shutil.which("curl") or shutil.which("curl.exe")

_smarty_lock = threading.Lock()
_smarty_client = None
_smarty_route = None
_quota_gate = threading.Condition()
_reserved = 0


class _QuotaExhausted(Exception):
    pass


def _counted_query(address):
    """主核验和批量标准化共享额度预留，等待和网络传输不占用数据库锁。"""
    global _reserved
    with _quota_gate:
        while True:
            policy = current_policy.get()
            if policy:
                policy.check_stop()
            remaining = config.SMARTY_DAILY_LIMIT - store.quota_today()
            if remaining <= 0:
                raise _QuotaExhausted
            if remaining > _reserved:
                _reserved += 1
                break
            _quota_gate.wait(timeout=0.25)
    try:
        result = _smarty_query(address)
        store.quota_incr()
        return result
    finally:
        with _quota_gate:
            _reserved -= 1
            _quota_gate.notify_all()


def _smarty_client_get() -> httpx.Client:
    """取全局单例 client（调用方必须持有 _smarty_lock）。"""
    global _smarty_client, _smarty_route
    route = (proxy_runtime.generation(), proxy_runtime.url())
    if _smarty_client is not None and _smarty_route != route:
        _smarty_client_reset()
    if _smarty_client is None:
        _smarty_client = httpx.Client(
            timeout=30,
            proxy=route[1] or None, trust_env=False,
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=2),
        )
        _smarty_route = route
    return _smarty_client


def _smarty_client_reset():
    """丢弃当前 client 及其连接池（复用中的连接可能已被代理断开）。"""
    global _smarty_client, _smarty_route
    try:
        if _smarty_client is not None:
            _smarty_client.close()
    except Exception:
        pass
    _smarty_client = None
    _smarty_route = None


class _CurlConnectError(provider_http.TargetConnectError):
    """消息仅含本地固定分类和进程退出码。"""


class _CurlTransferError(httpx.TransportError):
    """传输状态不明时禁止重放计费请求。"""


def _request_error_message(exc):
    # 外部异常可能附带带密钥的 URL。只允许本模块构造的固定错误描述。
    detail = str(exc) if isinstance(exc, (_CurlConnectError, _CurlTransferError)) else type(exc).__name__
    return f"Smarty API 请求异常（{detail}）"


def _candidate(payload):
    # 仅合法空列表代表查无此地址。异常响应不能写成永久无效地址。
    if payload == []:
        return {}
    if not isinstance(payload, list) or not isinstance(payload[0], dict) or not payload[0]:
        raise ValueError("Smarty 响应结构异常")
    return payload[0]


def _curl_response(data, code):
    """剥离 CONNECT、临时响应及最终响应头，仅保留最终 Retry-After。"""
    headers = {}
    while data.startswith(b"HTTP/"):
        parts = re.split(rb"\r?\n\r?\n", data, maxsplit=1)
        if len(parts) != 2:
            raise _CurlTransferError("curl 响应头不完整")
        block, data = parts
        lines = block.splitlines()
        headers = {}
        if lines[0].split()[1:2] == [code.encode()]:
            values = [v.strip() for line in lines[1:] for k, _, v in [line.partition(b":")]
                      if k.lower() == b"retry-after"]
            if len(values) == 1 and values[0].isascii():
                headers["Retry-After"] = values[0].decode("ascii")
    return data, headers


def _smarty_query_via_curl(params: dict) -> dict:
    """独立子进程 curl 通道：绕开主进程的 CPU/GIL 竞争。"""
    url = f"{_SMARTY_URL}?{urllib.parse.urlencode(params)}"
    # -q 必须是首个选项：禁读 curlrc，显式覆盖系统代理变量及 NO_PROXY 例外。
    cmd = [_CURL, "-q", "-sS", "--max-time", "30", "--proxy", proxy_runtime.url(), "--noproxy", ""]
    cmd += ["--suppress-connect-headers", "--dump-header", "-",
            "-w", "\n%{http_code}|%{size_request}|%{time_appconnect}", url]
    kw = {}
    if os.name == "nt":
        # CREATE_NO_WINDOW：避免每个请求闪一个控制台窗口
        kw["creationflags"] = 0x08000000
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=45, **kw)
    except subprocess.TimeoutExpired:
        # TimeoutExpired 默认包含完整命令行及密钥，且此时不能确认请求是否已经发送。
        raise httpx.ReadTimeout("Smarty curl 超时") from None
    if proc.returncode in (5, 6, 7):
        raise _CurlConnectError(f"curl {proc.returncode}，连接失败")
    body, sep, metrics = (proc.stdout if isinstance(proc.stdout, bytes) else b"").rpartition(b"\n")
    metrics = metrics.rstrip(b"\r\n")
    code = metrics.partition(b"|")[0].decode("ascii", "replace")
    if proc.returncode:
        # 只在明确无 HTTP 响应、未发送请求、TLS 未完成时允许恢复一次。
        if (proc.returncode == 35 and sep and body in (b"", b"\r")
                and re.fullmatch(rb"000\|0\|0(?:\.0+)?", metrics)):
            raise _CurlConnectError("curl 35，TLS 握手失败，请求未发送")
        raise _CurlTransferError(f"curl {proc.returncode}，传输失败，请求发送状态未确认")
    if not sep or not re.fullmatch(r"[1-5][0-9]{2}", code):
        raise _CurlTransferError("curl 未取得有效 HTTP 响应码")
    body, headers = _curl_response(body, code)
    if code != "200":
        req = httpx.Request("GET", _SMARTY_URL)
        resp = httpx.Response(int(code), request=req, headers=headers)
        raise httpx.HTTPStatusError(f"HTTP {code}", request=req, response=resp)
    return _candidate(json.loads(body.decode("utf-8", "replace")))


def _smarty_query_via_httpx(params: dict) -> dict:
    """主进程 httpx 通道（curl 不可用时的兜底）：串行锁 + 复用长连接。"""
    with _smarty_lock:
        try:
            r = _smarty_client_get().get(_SMARTY_URL, params=params)
        except httpx.TransportError:
            _smarty_client_reset()
            raise
    r.raise_for_status()
    return _candidate(r.json())


def _smarty_warm_query(params):
    policy = current_policy.get()
    if policy:
        policy.check_stop()
    with provider_http.connection(_SMARTY_URL, timeout=httpx.Timeout(30, connect=10)) as client:
        # 暖连接准备期间可能收到取消信号；真正消耗额度前再检查一次。
        if not proxy_runtime.wait_ready(timeout=0):
            raise provider_http.TargetConnectError("Smarty 查询已停止，未发送请求")
        if policy:
            policy.check_stop()
        r = client.get(_SMARTY_URL, params=params)
    if r.status_code != 200:
        # HTTPX 默认异常会显示完整带密钥 URL，统一按 curl 通道脱敏。
        req = httpx.Request("GET", _SMARTY_URL)
        resp = httpx.Response(r.status_code, request=req,
                              headers={"Retry-After": r.headers.get("Retry-After", "")})
        raise httpx.HTTPStatusError(f"HTTP {r.status_code}", request=req, response=resp)
    return _candidate(r.json())


def _smarty_query(address: str) -> dict:
    # 注意（401 根因，勿改回）：
    # 1. auth-token 是 website secret key，只能以 query 参数传递，不支持 HTTP Basic 认证；
    # 2. 请求不能携带 Referer 头，否则 Smarty 判定为浏览器请求并拒绝 secret key
    #    （报错 "Secret key in browser request" → HTTP 401）。
    params = {
        "street": address,
        "candidates": "1",
        "auth-id": config.SMARTY_AUTH_ID,
        "auth-token": config.SMARTY_AUTH_TOKEN,
    }
    # 仅对 429 按 Retry-After 退避。网络恢复只重试未建连请求，避免重复消耗额度。
    warm = not _CURL or provider_http.warm_available(_SMARTY_URL)

    def query(params):
        nonlocal warm
        if warm:
            return _smarty_warm_query(params)
        try:
            return _smarty_query_via_curl(params)
        except _CurlConnectError:
            # 只切换下一次已有预算的尝试，禁止在一次 request() 内叠加计费请求。
            warm = True
            raise
    policy = current_policy.get()
    if policy is not None:
        # 流水线统一控制计费请求的次数，禁止再叠加底层自动重放。
        return policy.execute(lambda: query(params))
    for attempt in range(3):
        try:
            if not proxy_runtime.wait_ready():
                raise provider_http.TargetConnectError("Smarty 网络未就绪，未发送请求")
            return query(params)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError) as e:
            if attempt == 2 or not provider_http.retryable_connect(e):
                raise
            if not proxy_runtime.wait_ready(timeout=0):
                raise
            time.sleep(0.5 * (attempt + 1))
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429 and attempt < 2:
                wait = retry_after(e.response)
                if wait is None or wait > 15:
                    raise
                time.sleep(max(wait, 2.0 * (attempt + 1)))
                continue
            raise


def _result_card_html(address: str, ok: bool, lines: list) -> str:
    """仅渲染实际查询地址和结果行，来源与状态仍由记录和文件名保存。"""
    rows = ""
    for label, good, detail in lines:
        icon = "⚠️" if good is None else "✅" if good else "❌"
        rows += (f"<tr><td style='padding:10px 18px;font-size:20px'>{icon}</td>"
                 f"<td style='padding:10px 6px;font-weight:600'>{html.escape(label)}</td>"
                 f"<td style='padding:10px;color:#555'>{html.escape(detail)}</td></tr>")
    status = "通过" if ok else "未通过"
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
      <style>
        html, body {{ margin:0; padding:0; background:#fff; }}
        body {{ font-family:'Segoe UI',Arial,sans-serif; font-size:16px; line-height:1.4; }}
        #smarty-result {{ width:680px; color:#333; background:#fff; }}
        .query {{ padding:12px 20px; font-size:15px; overflow-wrap:anywhere; }}
        table {{ border-collapse:collapse; width:100%; table-layout:fixed; }}
        td {{ vertical-align:middle; overflow-wrap:anywhere; }}
      </style></head><body>
      <main id="smarty-result" aria-label="Smarty 地址验证{status}">
        <div class="query">查询地址：<b>{html.escape(address)}</b></div>
        <table><colgroup><col style="width:64px"><col style="width:152px"><col></colgroup>{rows}</table>
      </main></body></html>"""


def _result_card(tag: str, address: str, ok: bool, lines: list) -> str:
    """正文紧凑截图；不包含标题、外框、页脚或整屏空白。"""
    page = browser.new_page()
    try:
        page.set_content(_result_card_html(address, ok, lines), wait_until="load")
        path = Path(config.SHOTS_DIR) / f"{tag}_smarty_{time.time_ns()}.png"
        page.locator("#smarty-result").screenshot(path=str(path), timeout=20000)
        return str(path)
    except Exception as exc:
        print(f"[Smarty截图失败] {tag}: {type(exc).__name__}", flush=True)
        return ""
    finally:
        browser.safe_close(page)


def _quota_message() -> str:
    n = store.quota_today()
    return f"Smarty 免费额度已用完（今日已查 {n}/{config.SMARTY_DAILY_LIMIT} 次），任务停止，请明天再跑或升级套餐"


_SUFFIX_ALIAS = {
    "st": "street", "str": "street", "ave": "avenue", "av": "avenue",
    "rd": "road", "dr": "drive", "blvd": "boulevard", "ln": "lane",
    "ct": "court", "way": "way", "pl": "place", "cir": "circle",
    "hwy": "highway", "pkwy": "parkway", "ter": "terrace", "trl": "trail",
    "n": "north", "s": "south", "e": "east", "w": "west",
}


def _suffix_changed(address: str, components: dict) -> str:
    """SOP 常见问题③：街道后缀发生变化（输入 St，Smarty 返回 Ave 等）。
    返回变化描述（如 "St → Ave"），未变化返回空串。"""
    try:
        street_part = address.split(",")[0].strip()
        words = street_part.split()
        if len(words) < 2:
            return ""
        in_suffix = words[-1].lower().rstrip(".")
        out_suffix = (components.get("street_suffix") or "").lower().rstrip(".")
        if not in_suffix or not out_suffix:
            return ""
        a = _SUFFIX_ALIAS.get(in_suffix, in_suffix)
        b = _SUFFIX_ALIAS.get(out_suffix, out_suffix)
        if a != b:
            return f"{words[-1]} → {components.get('street_suffix')}"
    except Exception:
        pass
    return ""


def _footnote_codes(analysis: dict) -> list:
    """脚注按 2 字符一组切片（"AABBR1" → ["AA","BB","R1"]）。
    脚注码都是 2 字符，不能用子串包含判定（会误伤 "ABBR5" 这类拼接）。"""
    foot = analysis.get("dpv_footnotes") or ""
    parts = foot if isinstance(foot, list) else [foot]
    return [code for part in parts for word in re.findall(r"[A-Z0-9]+", str(part).upper())
            for code in re.findall(r"..", word)]


def _delivery_warnings(analysis: dict) -> list[str]:
    """仅记录已匹配地址的邮政投递风险；独立办公室仍由挂牌和街景核实。"""
    codes = _footnote_codes(analysis)
    warnings = []
    if analysis.get("dpv_cmra") == "Y" or any(k in codes for k in ("RR", "R1")):
        warnings.append("CMRA 商业邮件代收标记")
    if analysis.get("dpv_vacant") == "Y":
        warnings.append("Vacant 空置标记")
    if analysis.get("dpv_no_stat") == "Y":
        warnings.append("NoStat 投递点状态异常")
    if "R7" in codes:
        warnings.append("R7 投递范围异常")
    ews = [c for c in codes if c not in ("R1", "R7") and re.fullmatch(r"R\d", c)]
    if ews:
        warnings.append("邮政预警 " + "/".join(ews))
    return warnings


def _warning_text(warnings):
    return "；投递提示：" + "、".join(warnings) if warnings else ""


def _cache_pass(norm, standard, warnings):
    status = "pass|" + json.dumps(warnings, ensure_ascii=False) if warnings else "pass"
    store.smarty_cache_put(norm, status, standard)


def _standard_fields(candidate):
    """DPV Y 也须返回可用于和挂牌比对的街址、城市和州。"""
    comp = candidate.get("components")
    if not isinstance(comp, dict):
        return "", "", "", ""
    street = candidate.get("delivery_line_1")
    city = comp.get("city_name") or comp.get("default_city_name") or comp.get("city")
    state = comp.get("state_abbreviation") or comp.get("state")
    if not all(isinstance(v, str) and v.strip(" ,") for v in (street, city, state)):
        return "", "", "", ""
    city, state = city.strip(), state.strip()
    zipcode = str(comp.get("zipcode") or "").strip()
    if zipcode and comp.get("plus4_code"):
        zipcode += f"-{comp['plus4_code']}"
    standard = f"{street.strip()}, {city} {state} {zipcode}".rstrip()
    return standard, city, state, zipcode


def _cached_address(address, norm):
    from ..listing_quality import standard_matches

    cached = store.smarty_cache_get(norm)
    if cached and cached.get("status", "").startswith("pass|"):
        try:
            warnings = json.loads(cached["status"].partition("|")[2])
        except ValueError:
            return None
        if not isinstance(warnings, list) or not all(isinstance(w, str) for w in warnings):
            return None
        cached = dict(cached, status="pass", warnings=warnings)
    if cached and cached.get("status") == "pass" and not cached.get("standard"):
        return None
    if cached and cached.get("standard") and not standard_matches(address, cached["standard"]):
        return None
    return cached


def standardize_address(address: str, tag: str = "smarty") -> dict:
    """只拿 USPS 标准地址，不渲染截图、不写记录——批量纠正地址用。

    返回 {status, standard, cached, message}。status 与 verify_address 对齐：
    pass / missing / fail / suspect / quota。缓存命中的标准地址直接复用，不耗额度。
    """
    norm = store.smarty_cache_key(address)
    cached = _cached_address(address, norm)
    if cached and cached.get("standard"):
        warnings = cached.get("warnings", [])
        return {"status": cached["status"], "standard": cached["standard"], "warnings": warnings,
                "cached": True, "message": "Smarty 缓存命中（未耗额度）" + _warning_text(warnings)}

    if not (config.SMARTY_AUTH_ID and config.SMARTY_AUTH_TOKEN):
        return {"status": "suspect", "standard": "", "cached": False,
                "message": "未配置 Smarty 密钥（SMARTY_AUTH_ID / SMARTY_AUTH_TOKEN）"}
    try:
        r = _counted_query(address)
    except _QuotaExhausted:
        return {"status": "quota", "standard": "", "cached": False,
                "message": _quota_message()}
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 402:
            return {"status": "quota", "standard": "", "cached": False,
                    "message": "Smarty 返回 402（账号订阅/额度不可用）"}
        if e.response.status_code == 401:
            return {"status": "suspect", "standard": "", "cached": False,
                    "message": "Smarty 认证失败（401），请检查密钥"}
        return {"status": "suspect", "standard": "", "cached": False,
                "message": f"Smarty API 请求失败（HTTP {e.response.status_code}）"}
    except Exception as e:
        return {"status": "suspect", "standard": "", "cached": False,
                "message": _request_error_message(e)}

    if not r:
        store.smarty_cache_put(norm, "fail")
        return {"status": "fail", "standard": "", "cached": False,
                "message": "Smarty 无返回候选"}

    analysis = r.get("analysis") or {}
    dpv = analysis.get("dpv_match_code") or analysis.get("dpv_match", "")
    fn = analysis.get("dpv_footnotes") or ""
    foot = ",".join(fn) if isinstance(fn, list) else str(fn)
    standard = _standard_fields(r)[0]
    if dpv == "Y" and not standard:
        return {"status": "suspect", "standard": "", "cached": False,
                "message": "Smarty 未返回完整的标准街址、城市和州，地址待重试"}

    missing = dpv == "D" or bool({"C1", "N1"}.intersection(_footnote_codes(analysis)))
    status = "missing" if missing else "pass" if dpv == "Y" else "fail"
    warnings = _delivery_warnings(analysis) if status == "pass" else []
    if status == "pass":
        _cache_pass(norm, standard, warnings)
    elif status == "missing":
        store.smarty_cache_put(norm, status, standard)
    return {"status": status, "standard": standard, "cached": False, "warnings": warnings,
            "message": f"dpv={dpv or 'N'} footnotes={foot or '无'}" + _warning_text(warnings)}


def verify_address(address: str, tag: str = "smarty", *, refresh_negative_cache: bool = False) -> dict:
    norm = store.smarty_cache_key(address)

    # 1) 缓存命中：不消耗额度（凭证卡仍然渲染归档——SOP 要求双绿截图留档）
    cached = _cached_address(address, norm)
    # 显式专项只忽略本次读取的负缓存；有效pass仍复用，异常请求不清除旧证据。
    # fresh查询继续走下方原额度预留及smarty_retry策略，不能直接重放底层请求。
    if refresh_negative_cache and cached and cached.get("status") in ("fail", "missing"):
        cached = None
    if cached:
        status = cached["status"]
        if status == "pass":
            warnings = cached.get("warnings", [])
            shot = _result_card(tag, address, ok=True, lines=[
                ("DPV 送验匹配", True, "dpv_match_code = Y（缓存命中，未耗额度）"),
                ("USPS 标准化地址", True, cached["standard"] or address),
                *(("投递提示", None, w) for w in warnings),
            ])
            return {"status": "pass", "message": "Smarty API 验证有效（双绿，缓存命中）" + _warning_text(warnings),
                    "warnings": warnings,
                    "screenshot": shot, "standard_address": cached["standard"] or ""}
        if status == "missing":
            # 缺房间号（N1）类失败：消息含"缺房间号"以触发上层 Suite 挖掘
            shot = _result_card(tag, address, ok=False, lines=[
                ("主地址匹配", True, "dpv_match_code = D（缓存命中）"),
                ("房间号（二级地址）", False, "缺失房间号（N1，缓存命中）"),
            ])
            return {"status": "fail",
                    "message": "缓存结果：地址有效但缺房间号（N1），missing secondary",
                    "screenshot": shot, "standard_address": ""}
        if status == "fail":
            shot = _result_card(tag, address, ok=False, lines=[
                ("查询结果", False, "此前验证未通过（缓存命中，未耗额度）"),
            ])
            return {"status": "fail", "message": "缓存结果：Smarty 未通过（此地址此前验证未通过）",
                    "screenshot": shot, "standard_address": ""}

    # 2) 密钥未配置：明确提示（不当作淘汰依据太可惜，给 suspect 由上层保守处理）
    if not (config.SMARTY_AUTH_ID and config.SMARTY_AUTH_TOKEN):
        return {"status": "suspect", "screenshot": "", "standard_address": "", "error_kind": "auth",
                "message": "未配置 Smarty 密钥（SMARTY_AUTH_ID / SMARTY_AUTH_TOKEN），无法验证"}

    # 3) 预留额度并调用 API，耗尽后整任务停止。
    try:
        r = _counted_query(address)
    except _QuotaExhausted:
        return {"status": "quota", "message": _quota_message(),
                "screenshot": "", "standard_address": ""}
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 401:
            return {"status": "suspect", "screenshot": "", "standard_address": "",
                    "message": "Smarty 认证失败（401），请检查密钥"}
        if e.response.status_code == 402:
            return {"status": "quota", "message": "Smarty 返回 402（账号订阅/额度不可用）",
                    "screenshot": "", "standard_address": ""}
        return {"status": "suspect", "screenshot": "", "standard_address": "",
                "message": f"Smarty API 请求失败（HTTP {e.response.status_code}）"}
    except Exception as e:
        return {"status": "suspect", "screenshot": "", "standard_address": "",
                "message": _request_error_message(e)}

    if r and (not isinstance(r.get("analysis"), dict) or not isinstance(r.get("components") or {}, dict)
              or not (r["analysis"].get("dpv_match_code") or r["analysis"].get("dpv_match")
                      or r["analysis"].get("dpv_footnotes"))):
        return {"status": "suspect", "screenshot": "", "standard_address": "",
                "message": "Smarty 响应缺少可核实的地址分析，未缓存为无效地址"}
    if not r:
        store.smarty_cache_put(norm, "fail")
        shot = _result_card(tag, address, ok=False,
                            lines=[("查询结果", False, "API 无返回候选，查询未知")])
        return {"status": "fail",
                "message": "查询未知：Smarty 未匹配到该地址（无效地址），按 SOP 直接淘汰",
                "screenshot": shot, "standard_address": ""}

    analysis = r.get("analysis") or {}
    # 实测字段名是 dpv_match_code（旧代码读 dpv_match 恒为空，导致双绿判定失效）
    dpv = analysis.get("dpv_match_code") or analysis.get("dpv_match", "")
    # dpv_footnotes 是字符串（如 "AAN1"，N1=高层缺房间号）；兼容列表返回
    fn = analysis.get("dpv_footnotes") or ""
    footnotes = ",".join(fn) if isinstance(fn, list) else str(fn)
    components = r.get("components") or {}
    standard, city, state, zipcode = _standard_fields(r)
    if dpv == "Y" and not standard:
        return {"status": "suspect", "standard_address": "", "screenshot": "",
                "message": "Smarty 未返回完整的标准街址、城市和州，地址待重试"}

    # SOP 常见问题：地址为数字区间（如 202-208 W 4th St）→ 采用 Smarty 给出的具体门牌号
    range_note = ""
    if re.search(r"\b\d+\s*[-–]\s*\d+\s+\w", address):
        range_note = f"（输入为门牌号区间，已采用 Smarty 门牌号：{components.get('primary_number', '')}）"

    missing = dpv == "D" or bool({"C1", "N1"}.intersection(_footnote_codes(analysis)))
    if dpv == "Y" and not missing:
        warnings = _delivery_warnings(analysis)
        _cache_pass(norm, standard, warnings)
        shot = _result_card(tag, address, ok=True, lines=[
            ("DPV 送验匹配", True, f"dpv_match = Y（footnotes: {footnotes or '无'}）"),
            ("ZIP / 城市-州", True, f"{city}, {state} {zipcode}"),
            ("USPS 标准化地址", True, standard),
            *(("投递提示", None, w) for w in warnings),
        ])
        msg = "Smarty API 验证有效（双绿）"
        if range_note:
            msg += range_note
        return {"status": "pass", "message": msg + _warning_text(warnings), "warnings": warnings,
                "screenshot": shot, "standard_address": standard}

    # Cycle O 后 C1=次要信息必需但未匹配，与 N1（缺失必需次要）同路 → Suite 挖掘
    if missing:
        # 主地址有效但缺二级（房间号）→ 触发 Suite 挖掘重验
        # 缓存状态用 missing 区分于普通 fail（命中时才能继续触发 Suite 挖掘）
        store.smarty_cache_put(norm, "missing")
        shot = _result_card(tag, address, ok=False, lines=[
            ("主地址匹配", True, f"dpv_match = {dpv}"),
            ("房间号（二级地址）", False, f"缺失房间号（footnotes: {footnotes or 'N1'}）"),
        ])
        return {"status": "fail",
                "message": f"地址有效但缺房间号（dpv_match={dpv}, footnotes={footnotes or 'N1'}），missing secondary",
                "screenshot": shot, "standard_address": ""}

    # SOP 常见问题：街道后缀发生变化 → 直接淘汰
    suffix_note = _suffix_changed(address, components)
    store.smarty_cache_put(norm, "fail")
    shot = _result_card(tag, address, ok=False, lines=[
        ("DPV 送验匹配", False, f"dpv_match = {dpv or 'N'}（footnotes: {footnotes or '无'}）"),
        ("ZIP / 城市-州", bool(r.get("delivery_line_1")), f"{city}, {state} {zipcode}"),
    ])
    if suffix_note:
        return {"status": "fail",
                "message": f"街道后缀发生变化（{suffix_note}），非双绿，按 SOP 直接淘汰",
                "screenshot": shot, "standard_address": ""}
    return {"status": "fail", "message": f"Smarty 未通过（dpv_match={dpv or 'N'}, footnotes={footnotes}）",
            "screenshot": shot, "standard_address": ""}


# ---------- 大楼房间号挖掘（真正订阅优先，官网免费通道兜底） ----------
#
# 现状（2026-11 实测，别改回老写法）：
#   * 官方 US Autocomplete API 能给出房号建议 → api_mine_suites；未订阅时返回 402；
#   * 官网旧「single-address」部件早已改版成纯输入框，下拉选项消失，
#     老的"等下拉弹 Ste 选项"方案 100% 超时（这是通过率骤降、每个地址白等 30-40s 的根因）；
#   * smarty.com 演示页自身用一把公开 demo key 调 us-street.api.smarty.com，
#     该接口返回 DPV 匹配码：Y=房号真实存在 / S=街址有效但房号未被 USPS 确认 / D=缺房号。
#
# 新方案：楼层锚点猜 + DPV 判定（Ste 100/200/300… 逐层探，命中 Y 即收工）
#   - **默认用自有 auth-id/auth-token 后台直查**（稳定、无公共 key 限流、可长期跑）
#   - 自有密钥不可用（未配置/401/402 额度用完）时才退回官网 demo key 兜底
#   - demo key 是 smarty.com 演示页的公共凭证，全世界共用额度，连打十几次必 429，
#     所以只有兜底时才用，且限速 1.1s/次
#   - 两条通道都不可用 → 上层按"淘汰"处理，但不写失败档案（下次重跑还能挖）

# 新版接口（旧的 us-autocomplete.api.smartystreets.com/suggest 已退役，别再指回去）
_AUTOCOMPLETE_URL = "https://us-autocomplete.api.smarty.com/v2/lookup"
_DEMO_STREET_API = "https://us-street.api.smarty.com/street-address"
_DEMO_HEADERS = {"Referer": "https://www.smarty.com/", "Origin": "https://www.smarty.com"}
# 楼层锚点：写字楼套间多是 100/200/300（三位数楼层号），末尾几个是甲级/单元式备用模式
_MINE_ANCHORS = (100, 200, 300, 400, 500, 600, 700, 800, 900,
                 101, 102, 103, 110, 1, 2, 10, 20)
_MINE_MAX_CALLS = 16
_DEMO_MIN_GAP = 1.1          # demo key 的最小间隔（共享额度，别打太猛）
_OWN_MIN_GAP = 0.15          # 自有密钥：套餐一般 10 req/s，0.15s 间隔安全
_probe_lock = threading.Lock()
_probe_last = {"own": 0.0, "demo": 0.0}


def _auth_params() -> dict:
    return {"auth-id": config.SMARTY_AUTH_ID, "auth-token": config.SMARTY_AUTH_TOKEN}


def _split_street_rest(address: str) -> tuple:
    """把 "5757 W Century Blvd, Los Angeles, CA 90045" 拆成 (街道, ", Los Angeles, CA 90045")。"""
    parts = address.split(",", 1)
    if len(parts) == 2:
        return parts[0].strip(), "," + parts[1]
    return address.strip(), ""


def api_mine_suites(address: str, max_suites: int = 6):
    """官方 US Autocomplete API 挖房间号（需订阅；返回 None 表示未订阅/不可用，
    调用方应降级官网部件方案；开通订阅后本函数自动生效）。"""
    street, rest = _split_street_rest(address)
    params = {"search": street, "max_results": 20, **_auth_params()}

    def request():
        with httpx.Client(timeout=25, proxy=proxy_runtime.url() or None, trust_env=False) as client:
            return client.get(_AUTOCOMPLETE_URL, params=params)

    try:
        r = proxy_runtime.run_connected(request)
        if r.status_code != 200:
            return None  # 402=未订阅；其他错误也交给兜底
        entries = []
        for s in r.json().get("suggestions", []):
            line = s.get("street_line", "")
            # v2 把房号单独放 secondary 字段；老版是拼在 street_line 里
            sec = (s.get("secondary") or "").strip()
            m = re.search(r"\b(?:Ste|Suite|#)\s*#?\s*([A-Za-z0-9-]+)\b",
                          sec or line, re.I)
            if m:
                city = s.get("city", "")
                state = s.get("state_abbreviation") or s.get("state", "")
                zc = s.get("zipcode", "")
                tail = f", {city}, {state} {zc}".strip(", ")
                entries.append(f"{street} Ste {m.group(1).upper()}"
                               f"{(' ' + tail) if rest == '' else rest}")
        # 去重保序
        seen, out = set(), []
        for e in entries:
            if store.normalize_precise(e) not in seen:
                seen.add(store.normalize_precise(e))
                out.append(e)
        return out[:max_suites]
    except Exception:
        return None


_web_mine_last_error = ""  # 调试用：最近一次官网挖号失败原因


def _own_key_ready() -> bool:
    return bool(getattr(config, "SMARTY_AUTH_ID", "") and getattr(config, "SMARTY_AUTH_TOKEN", ""))


def _probe_params(street: str, demo: bool) -> dict:
    if demo:
        return {"key": config.SMARTY_DEMO_KEY, "match": "enhanced",
                "candidates": 1, "street": street}
    return {"auth-id": config.SMARTY_AUTH_ID, "auth-token": config.SMARTY_AUTH_TOKEN,
            "candidates": 1, "street": street}


def _probe_client(demo: bool, proxy: str) -> httpx.Client:
    # 自有密钥（secret key）不能带 Referer，否则 Smarty 按浏览器请求拒绝 → 401
    headers = dict(_DEMO_HEADERS) if demo else {}
    return httpx.Client(timeout=15, proxy=proxy or None, trust_env=False, headers=headers)


def _probe_dpv(get_client, street: str, demo: bool) -> tuple:
    """探一次 DPV 匹配码，返回 (dpv, err)。

    dpv 非空 = 拿到结论（Y=房号真实存在 / S / D / N）；
    err = rate(429) / auth(401) / quota(402) / net，供上层决定要不要换通道。
    """
    mode = "demo" if demo else "own"
    gap = _DEMO_MIN_GAP if demo else _OWN_MIN_GAP
    for attempt in range(2):
        with _probe_lock:
            wait = gap - (time.time() - _probe_last[mode])
            if wait > 0:
                time.sleep(wait)
            _probe_last[mode] = time.time()
        try:
            r = proxy_runtime.run_connected(
                lambda: get_client().get(_DEMO_STREET_API, params=_probe_params(street, demo)))
        except Exception:
            return "", "net"
        if r.status_code == 200:
            try:
                arr = r.json()
            except Exception:
                return "", "net"
            if not arr:
                return "N", ""
            return str(arr[0].get("analysis", {}).get("dpv_match_code") or ""), ""
        if r.status_code == 429:
            if attempt == 0:
                time.sleep(6 if demo else 3)
                continue
            return "", "rate"
        if r.status_code == 402:
            return "", "quota"
        if r.status_code in (401, 403):
            return "", "auth"
        return "", f"http{r.status_code}"
    return "", "rate"


def channel_down(note: str) -> bool:
    """挖号通道故障（限流/鉴权/额度）≠ 这个地址没有房号：
    上层据此按"淘汰"处理，不写失败档案（下次重跑还能挖）。"""
    return any(k in (note or "") for k in ("通道不可用", "限流"))


def _down_text(err: str, calls: int) -> str:
    if err == "rate":
        return f"挖号通道被限流（429），已试 {calls} 个锚点"
    if err == "quota":
        return f"挖号通道不可用（402/账号额度用完），已试 {calls} 个锚点"
    if err == "auth":
        return f"挖号通道不可用（401/密钥无效），已试 {calls} 个锚点"
    return f"挖号通道不可用（{err}），已试 {calls} 个锚点"


def web_mine_suites(address: str, max_suites: int = 6, timeout: int = 90) -> list:
    """挖房间号：楼层锚点猜 + DPV 判定，**默认自有密钥后台直查**，demo key 仅兜底。

    思路：写字楼套间基本都是三位楼层号（Ste 100/200/300…），拿锚点逐层试，
    返回 DPV=Y 的真房号即收工（管线只要一个可用房号就能继续验证）。
    实测 343 E Main St(Stockton) → Ste 100 为 Y；195 S Beverly Dr → Ste 400 为 Y；
    11751 Mississippi Ave → Ste 100 为 Y。自有密钥下通常 1-2 次即命中。

    timeout 形参保留兼容旧调用（HTTP 路径远快于该上限）。失败/无命中返回 []，
    具体原因写进 _web_mine_last_error，供日志展示（不再静默超时）。
    """
    global _web_mine_last_error
    _web_mine_last_error = ""
    # 跨任务缓存：同一栋楼挖过就不再探测
    cached = store.mined_get(address)
    if cached is not None:
        suites, note = cached
        _web_mine_last_error = note or ""
        if suites:
            _web_mine_last_error = ""
        return suites[:max_suites]

    modes = []
    if _own_key_ready():
        modes.append(False)              # 自有密钥（默认）
    if getattr(config, "SMARTY_DEMO_MINE", True) and getattr(config, "SMARTY_DEMO_KEY", ""):
        modes.append(True)               # 官网 demo key（兜底）
    if not modes:
        _web_mine_last_error = "挖号通道已关闭（未配置 Smarty 密钥且 SMARTY_DEMO_MINE=0）"
        return []

    street, rest = _split_street_rest(address)
    out: list = []
    calls = 0
    err = ""
    try:
        for demo in modes:
            client, route = None, None

            def get_client():
                nonlocal client, route
                current = (proxy_runtime.generation(), proxy_runtime.url())
                if client is None or current != route:
                    if client is not None:
                        client.close()
                    client = _probe_client(demo, current[1])
                    route = current
                return client

            try:
                for n in _MINE_ANCHORS:
                    if calls >= _MINE_MAX_CALLS or len(out) >= max_suites:
                        break
                    candidate = f"{street} Ste {n}{rest}"
                    calls += 1
                    dpv, err = _probe_dpv(get_client, candidate, demo)
                    if dpv == "Y":
                        out.append(candidate)
                    elif dpv:
                        time.sleep(0.12)
                    else:
                        break            # 本通道故障：别继续打了
            finally:
                try:
                    if client is not None:
                        client.close()
                except Exception:
                    pass
            if out or err not in ("auth", "quota"):
                break                    # 有结果，或不是密钥问题 → 不用换通道
            if demo:
                break
            # 自有密钥 401/402 → 换 demo key 重来一遍
            calls = 0
            err = ""
    except Exception as e:
        _web_mine_last_error = f"挖号通道异常（{type(e).__name__}）"
        return out[:max_suites]

    if out:
        _web_mine_last_error = ""
    elif err:
        _web_mine_last_error = _down_text(err, calls)
    else:
        _web_mine_last_error = (f"探测 {calls} 个楼层锚点均非 DPV=Y"
                                "（该楼 USPS 侧没有房号记录，或房号不是三位楼层号）")
    # 落缓存：命中的结果长期复用；"确认没有房号"也缓存（通道故障不缓存，下次还能重试）
    if out:
        store.mined_put(address, out, "")
    elif not channel_down(_web_mine_last_error) and "已关闭" not in _web_mine_last_error:
        store.mined_put(address, [], _web_mine_last_error)
    return out[:max_suites]
