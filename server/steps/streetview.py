"""步骤3：Google Maps 街景 + DeepSeek 视觉模型对比建筑外观（全自动）。"""
import hashlib
import io
import json
import math
import re
import threading
import time
import uuid
from collections import deque
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, unquote_plus, urlsplit

import httpx
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from .. import config, deepseek_client, loaded_photos, proxy_runtime, request_log
from . import business_check
from ..addrutil import CITY_STATE_ZIP, listing_parts, same_building, unit_key
from ..photo_quality import dedupe_photos
from ..photo_pacing import PhotoPacing, cool_down
from ..shared_pacing import SharedPacing
from ..browser import (close_maps_page, goto_retry as _goto_retry, interruptible_sleep,
                       new_maps_page, new_page, read_with_recovery, safe_close, shot,
                       stop_requested)

# 站点通用占位图（默认城市天际线插图、logo 等）在几十个房源里字节完全相同。
# 按内容哈希登记：同一张图出现在 ≥3 个不同房源 → 判为占位图，后续直接丢弃。
_HASH_DB = Path(config.DATA_DIR) / "photo_hashes.json"
_HASH_LOCK = threading.Lock()
_SHARED_AT = 3      # 跨几个房源重复才算占位图（1~2 次可能是同楼重复挂牌，放行）
_HASH_MAX = 8000    # 注册表上限，超出按最后出现时间淘汰


def _load_hashes() -> dict:
    try:
        db = json.loads(_HASH_DB.read_text(encoding="utf-8"))
        if isinstance(db, dict):
            return db
    except Exception:
        pass
    return {}


def _save_hashes(db: dict) -> None:
    tmp = _HASH_DB.with_suffix(".tmp")
    tmp.write_text(json.dumps(db, ensure_ascii=False), encoding="utf-8")
    tmp.replace(_HASH_DB)


def _seed_hashes(db: dict) -> None:
    """首次运行把已落盘的历史房源图登记一遍——库里已经在流传的占位图
    立刻生效，不必等它再被重复下载 3 次才认出来。"""
    for p in Path(config.SHOTS_DIR).glob("*_photo*"):
        m = re.match(r"^(.*?)_photo\d+\.(?:jpg|jpeg|png|webp|gif)$", p.name, re.I)
        if not m:
            continue
        try:
            h = hashlib.blake2b(p.read_bytes(), digest_size=16).hexdigest()
        except Exception:
            continue
        rec = db.get(h)
        if not isinstance(rec, dict):
            rec = {"n": 0, "tags": [], "t": 0}
            db[h] = rec
        tag = m.group(1)
        if tag not in rec["tags"]:
            rec["tags"] = (rec["tags"] + [tag])[-10:]
            rec["n"] = int(rec.get("n") or 0) + 1
        rec["t"] = int(p.stat().st_mtime)


def _is_shared_photo(body: bytes, tag: str) -> bool:
    """登记这张图并判断它是否为站点占位图（跨房源重复 ≥_SHARED_AT 次）。"""
    h = hashlib.blake2b(body, digest_size=16).hexdigest()
    with _HASH_LOCK:
        db = _load_hashes()
        if not db.get("_seeded"):
            db.pop("_seeded", None)
            _seed_hashes(db)
            db["_seeded"] = 1
        rec = db.get(h)
        if not isinstance(rec, dict):
            rec = {"n": 0, "tags": [], "t": 0}
            db[h] = rec
        if tag not in rec["tags"]:
            rec["tags"] = (rec["tags"] + [tag])[-10:]
            rec["n"] = int(rec.get("n") or 0) + 1
        rec["t"] = int(time.time())
        shared = int(rec.get("n") or 0) >= _SHARED_AT
        if len(db) > _HASH_MAX:      # 淘汰老条目，避免文件无限膨胀
            keys = sorted((k for k in db if k != "_seeded"),
                          key=lambda k: (db[k].get("t") or 0))
            for k in keys[:len(keys) - _HASH_MAX]:
                db.pop(k, None)
        _save_hashes(db)
    return shared


def _strip_unit(address: str) -> str:
    """SOP：街景搜索前去掉房间号 Ste/Suite/Room。"""
    street = re.sub(r"(?:\b(?:suite|ste|room|rm|unit)(?:\b|(?=\d))\.?\s*#?|\s#)\s*[\w-]+", " ",
                    address, flags=re.I).strip(" ,")
    street = re.sub(r"(?:\s*,\s*)+", ", ", street)
    return re.sub(r"(\b\d{5})-\d{4}$", r"\1", street)


def _save_photo(body: bytes, tag: str, idx: int, *, rendered=False) -> str | None:
    """按魔数落盘：扩展名跟着真实格式走，SVG/HTML/错误页直接丢弃。
    以前一律写 .jpg，于是把站点占位 SVG 存成 jpg，DeepSeek 收到
    data:image/jpeg,<svg> 就返回 400 unsupported image（实测）。
    另外按内容哈希挡掉站点通用占位图，别让它混进 AI 预筛/外观对比。"""
    mime = deepseek_client.image_mime(body)
    ext = {"image/jpeg": "jpg", "image/png": "png",
           "image/webp": "webp", "image/gif": "gif"}.get(mime)
    if not ext:
        return None
    from PIL import Image
    try:
        with Image.open(io.BytesIO(body)) as im:
            if max(im.size) < 320 or min(im.size) < 150 or im.width * im.height > 45_000_000:
                return None
            im.load()  # 排除损坏的图片以及仅带图片文件头的错误页。
            if rendered and (("A" in im.getbands() and im.getchannel("A").getextrema()[0] < 255)
                             or not _usable_pixels(im)):
                return None
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None
    if _is_shared_photo(body, tag):
        return None
    # 跨设备仅迁移了数据库时，旧记录仍可能引用不存在的 rN_photo0。
    # 始终使用独立文件名，避免删除递补、编号复用后重新占据该引用。
    kind = "_rendered" if rendered else ""
    p = Path(config.SHOTS_DIR) / f"{tag}_photo{kind}{uuid.uuid4().int}{idx:02d}.{ext}"
    with p.open("xb") as stream:
        stream.write(body)
    return str(p)


def _listing_origin(url: str) -> str:
    m = re.match(r"^(https?://[^/]+)", url or "", re.I)
    return (m.group(1) + "/") if m else "https://www.loopnet.com/"


def _grab_listing_photos(listing_url: str, tag: str, limit: int = 3, *, address: str = "", fetch_detail=None) -> list[str]:
    """补抓与主流程使用同一份挂牌相册，不能扫描整页或偷用推荐房源的图片。"""
    from . import cbre, cityfeet, commercialcafe, commercialsearch, crexi, loopnet, officespace, cimls, nai
    sources = {"loopnet.com": loopnet, "cityfeet.com": cityfeet, "crexi.com": crexi,
               "commercialcafe.com": commercialcafe, "commercialsearch.com": commercialsearch,
               "officespace.com": officespace, "cbre.com": cbre,
               "cimls.com": cimls, "nainorcal.com": nai}
    parsed = urlsplit(listing_url or "")
    feed = sources.get((parsed.hostname or "").removeprefix("www."))
    # 只允许注册来源的同一挂牌，不扫描推荐图或其他网站。
    if not feed or parsed.scheme != "https" or parsed.username is not None or stop_requested():
        return []
    if fetch_detail:
        # 任务和导出回调已由 SourceReads 调度，不能重复持有同一站点许可。
        with loaded_photos.collect(listing_url) as collector:
            info = fetch_detail(listing_url) or {}
            collector.save(info)
    else:
        gate = PhotoPacing(request_log.source_of(listing_url), SharedPacing(), page=True)
        with gate.acquire(stop_requested, interruptible_sleep) as slot:
            if not slot:
                return []
            with loaded_photos.collect(listing_url) as collector:
                info = feed.fetch_broker_info(listing_url) or {}
                collector.save(info)
            if info.get("http_status") in (403, 429):
                cool_down(slot, info.get("retry_after"))
                return []
    if (info.get("status") == "fail" or any(info.get(k) for k in
            ("blocked", "gone", "not_found", "unverified_address", "identity_conflict", "shared_gallery", "is_campus"))
            or not info.get("address") or (address and not same_building(address, info["address"]))
            or (address and unit_key(address) and unit_key(info["address"])
                and unit_key(address) != unit_key(info["address"]))):
        return []
    urls = info.get("photo_urls") or []
    return download_photo_urls(urls, tag, referer=listing_url, limit=limit) if urls else []


def download_photo_urls(urls: list, tag: str, referer: str = "", limit: int = 3, *, allow_rendered=True, existing=()) -> list[str]:
    """优先下载挂牌图片，缺图时仅为下载失败的资产尝试截取网页单图。

    用浏览器上下文的 request API：共享 Cookie/UA、可补 Referer，
    与 _grab_listing_photos 同一套下载方式，只是省掉第二次打开详情页。
    360 全景/虚拟看房图优先（与 _grab_listing_photos 一致）。"""
    started = time.monotonic()
    record = tag if re.fullmatch(r"r\d+", tag) else "-"
    meta = dict(record_id=int(tag[1:]) if record != "-" else None, source=request_log.source_of(referer))
    if not urls:
        request_log.record_event(stage="photo_summary", url=referer, **meta, attempt=0,
                                 error_kind="no_urls", extracted_count=0, request_count=0,
                                 saved_count=0, valid_count=0, cancelled=False)
        return []
    # URL 里的随机资产编号也可能包含 360，不能让它改变主图顺序。
    prio = [u for u in urls if re.search(r"(?:^|[./_?&=-])(?:360|tour|panorama|virtual)(?:$|[./_?&=-])", u, re.I)]
    ordered = prio + [u for u in urls if u not in prio]
    # 仅调用方已经核验并存入当前记录的列表单图，不能接收任意外部路径。
    paths = list(existing) if allow_rendered else []
    remaining = limit * 3
    excluded, failed = set(), []
    errors = set()
    requests = 0
    valid = []
    page = None
    cancelled = False
    gate = PhotoPacing(meta["source"], SharedPacing())
    denied = False
    cache_hits = cache_misses = 0
    try:
        # 先复用同挂牌、同资产的图片。重新跑原有校验和跨房源占位图检查，
        # 仅将校验通过的内容保存为本条独立文件，绝不复用其他记录的截图路径。
        assets = list(dict.fromkeys(ordered))
        reuse = bool(meta["source"] and allow_rendered)
        if reuse:
            for i, src in enumerate(assets[:remaining]):
                if (cancelled := stop_requested()):
                    break
                cached = loaded_photos.get(referer, src)
                rendered = cached is None
                if rendered:
                    cached = loaded_photos.get_rendered(referer, src)
                if cached is None:
                    cache_misses += 1
                    continue
                try:
                    path = (_save_photo(cached, tag, i, rendered=True) if rendered
                            else _save_photo(cached, tag, i))
                except Exception:
                    path = None
                if not path:
                    cache_misses += 1
                else:
                    cache_hits += 1
                    paths.append(path)
                    excluded.add(src)
                    request_log.record_event(stage="photo_cache", url=src, **meta, attempt=0,
                                             image_index=i, cache_hit=True, bytes=len(cached),
                                             origin_original=int(not rendered), origin_rendered=int(rendered))
        if paths:
            valid = dedupe_photos(paths)[:limit]
            if len(valid) >= limit:
                return valid
        # 已命中一张时，不再为同一图片的宽高变体创建网络请求。
        if cache_hits:
            variants = {loaded_photos._variant(url) for url in excluded}
            excluded.update(url for url in assets if loaded_photos._variant(url) in variants)
        for i, src in enumerate(assets):
            if remaining <= 0 or (cancelled := stop_requested()):
                break
            if src in excluded:
                continue
            if page is None:
                page = new_page()
            # 前两张常是建筑外观。只对传输故障或 5xx 原位补试一次，共用原请求上限。
            timeouts = (20000, 10000) if i < 2 else (20000,)
            kind = ""
            for attempt, timeout in enumerate(timeouts, 1):
                if remaining <= 0 or (cancelled := stop_requested()):
                    break
                with gate.acquire(stop_requested, interruptible_sleep) as slot:
                    if gate.reason or (cancelled := stop_requested()):
                        cancelled = cancelled or gate.reason == "cancelled"
                        errors.add(gate.reason or "cancelled")
                        break
                    remaining -= 1
                    requests += 1
                    request_start = time.monotonic()
                    status, body, kind, retryable = None, None, "", False
                    try:
                        resp = page.context.request.get(
                            src, headers={"Referer": referer or _listing_origin(src)}, timeout=timeout)
                        status = resp.status
                        if status == 200:
                            body = resp.body()
                        else:
                            retryable = 500 <= status < 600
                            failure = f"HTTP {status}"
                            kind = request_log.classify_error(status=status) or "unexpected_status"
                            if status in (403, 429):
                                from .listing_access import response_fields
                                denied = True
                                if slot:
                                    cool_down(slot, response_fields(resp).get("retry_after"))
                    except Exception as exc:
                        failure = type(exc).__name__
                        kind = request_log.classify_error(exception=exc)
                        retryable = (isinstance(exc, (PlaywrightTimeout, httpx.TransportError))
                                     or proxy_runtime.network_error(exc))
                        error_response = getattr(exc, "response", None)
                        error_status = getattr(error_response, "status_code", getattr(error_response, "status", None))
                        if type(error_status) is not int:
                            # 只认明确状态描述，URL/资产编号中的 403/429 不是拒绝证据。
                            match = re.search(
                                r"\b(?:HTTP(?:/\d(?:\.\d)?)?(?:\s+(?:error|status)(?:\s+code)?)?"
                                r"|status(?:\s+code)?|CONNECT(?:\s+response)?)\s*[:=]?\s*(403|429)\b"
                                r"|\b(403)\s+Forbidden\b|\b(429)\s+Too Many Requests\b", str(exc), re.I)
                            error_status = int(next(v for v in match.groups() if v)) if match else None
                        if error_status in (403, 429):
                            status = error_status
                            kind = request_log.classify_error(status=status)
                            denied, retryable = True, False
                            if slot:
                                headers = getattr(error_response, "headers", {})
                                cool_down(slot, headers.get("retry-after"))
                        elif re.search(r"\b407\b", str(exc)) or kind == "proxy_auth407":
                            retryable = False
                    duration_ms = (time.monotonic() - request_start) * 1000
                if kind:
                    print(f"[挂牌图片] {record} 序号 {i:02d} 下载失败：{failure}", flush=True)
                elif not body or len(body) < 8000:
                    kind = "too_small"
                    print(f"[挂牌图片] {record} 序号 {i:02d} 内容过小", flush=True)
                else:
                    try:
                        # 使用原序号命名，合并缩略图后不能复用序号覆盖高清版本。
                        p = _save_photo(body, tag, i)
                        if p:
                            paths.append(p)
                            excluded.add(src)
                            if reuse:
                                loaded_photos.put(referer, src, body, resp)
                        else:
                            kind = "invalid_image"
                            excluded.add(src)
                            print(f"[挂牌图片] {record} 序号 {i:02d} 未通过图片校验或占位图检查", flush=True)
                    except Exception as exc:
                        kind = "save_failure"
                        print(f"[挂牌图片] {record} 序号 {i:02d} 保存失败：{type(exc).__name__}", flush=True)
                if kind:
                    errors.add(kind)
                request_log.record_event(stage="photo_request", url=src, **meta, http_status=status,
                                         bytes=len(body) if body is not None else None, image_index=i,
                                         duration_ms=duration_ms, attempt=attempt, error_kind=kind,
                                         retryable=retryable)
                if not retryable:
                    break
            if denied or gate.reason or cancelled:
                break
            if (cache_hits or existing) and not kind and len(paths) >= limit:
                # 有缓存只补齐缺口，重复角度仍需继续取图。
                valid = dedupe_photos(paths)[:limit]
                if len(valid) >= limit:
                    return valid
            if kind and kind != "invalid_image":
                # 已判为占位图的资产不能通过截屏重新混入。
                failed.append(src)
        # 未命中缓存时沿用完整图库优选，高清原图可能排在前三张之后。
        valid = dedupe_photos(paths)[:limit]
        if (allow_rendered and failed and len(valid) < limit and not stop_requested()
                and meta["source"] and not denied and not gate.reason):
            try:
                from .listing_photo_capture import _asset_key, capture_listing_photos
                excluded_keys = {_asset_key(url) for url in excluded} | {None}
                unresolved = [url for url in failed if _asset_key(url) not in excluded_keys]
                if unresolved:
                    paths.extend(capture_listing_photos(referer, unresolved, tag, limit=limit - len(valid), paced=True))
                    valid = dedupe_photos(paths)[:limit]
            except Exception as exc:
                request_log.record_event(stage="photo_capture", url=referer, **meta,
                                         error_kind="capture_failure", outcome="failure",
                                         valid_count=0, exception=exc)
        return valid
    except Exception as exc:
        errors.add(request_log.classify_error(exception=exc))
        from concurrent.futures import CancelledError
        if valid and not isinstance(exc, CancelledError) and not stop_requested():
            # 补图时浏览器上下文可能关闭，已核验的本地图仍应写回当前记录。
            return valid
        raise
    finally:
        if page is not None:
            safe_close(page)
        kind = ("multiple_errors" if len(errors) > 1 else next(iter(errors), ""))
        outcome = "success" if valid and not errors else "partial" if valid else "failure"
        request_log.record_event(stage="photo_summary", url=referer, **meta, attempt=0,
                                 duration_ms=(time.monotonic() - started) * 1000,
                                 extracted_count=len(urls), request_count=requests,
                                 cache_hits=cache_hits, cache_misses=cache_misses,
                                 card_count=sum(p in existing for p in valid),
                                 missing_count=max(0, limit - len(valid)),
                                 saved_count=len(paths), valid_count=len(valid), cancelled=cancelled,
                                 outcome="cancelled" if cancelled else outcome,
                                 error_kind="cancelled" if cancelled else kind)


def _geocode(address: str):
    """普查局免费地理编码，返回 (lat, lon) 或 None。"""
    def request():
        with httpx.Client(timeout=20, proxy=proxy_runtime.url() or None, trust_env=False) as client:
            return client.get(
                "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress",
                params={"address": address, "benchmark": "Public_AR_Current", "format": "json"},
            )

    try:
        r = proxy_runtime.run_connected(request)
        matches = r.json().get("result", {}).get("addressMatches") or []
        if matches:
            c = matches[0]["coordinates"]
            return c["y"], c["x"]
    except Exception:
        pass
    return None


def _usable_pixels(image) -> bool:
    from PIL import ImageStat
    small = image.convert("L").resize((64, 64))
    stat = ImageStat.Stat(small)
    mean, stddev = stat.mean[0], stat.stddev[0]
    bright = sum(small.histogram()[19:]) / 4096
    return 12 < mean < 245 and stddev > 12 and bright > 0.08


def _usable_street_image(path: str) -> bool:
    """过滤 Google 街景尚未渲染完成时的黑屏、**白屏**和纯色空图。

    旧判定只看均值和亮点比例：WebGL 没画出来时 Chrome 截到纯白
    (mean=255, stddev=0) 也会通过，最后导出白图当房源照片。
    正常街景灰度标准差约 50，白屏/黑屏为 0，这里要求 > 12 且均值不顶格。"""
    try:
        from PIL import Image
        with Image.open(path) as img:
            return _usable_pixels(img)
    except Exception:
        return False


def _crop_clean(path: str) -> str:
    """保留镜头中心的建筑，减少天空、地面和侧边控件。"""
    try:
        import numpy as np
        from PIL import Image

        img = Image.open(path)
        w, h = img.size
        sx, sy = w / 1440.0, h / 900.0
        x0, x1 = int(230 * sx), int(1210 * sx)
        win = int(520 * sy)
        if x1 <= x0 or win >= h - 80:
            return path
        gray = np.asarray(img.convert("L").crop((x0, 0, x1, h)), dtype=np.float32)
        energy = np.abs(np.diff(gray, axis=1)).mean(axis=1)
        sums = np.convolve(energy, np.ones(win), mode="valid")
        ys = np.arange(len(sums))
        lo, hi = int(105 * sy), h - win - int(130 * sy)
        ok = (ys >= lo) & (ys <= hi)
        if not ok.any():
            return path
        y0 = int(ys[ok][np.argmax(sums[ok])])
        img.crop((x0, y0, x1, y0 + win)).save(path)
    except Exception:
        pass
    return path


_GOOGLE_LOCK = threading.Lock()
_GOOGLE_LAST = 0.0
_GOOGLE_MIN_GAP = 1.5      # 秒；6 工人同时打 Google 容易触发 recaptcha，做全局平滑
_MAPS_CAPTURE_LOCK = threading.Lock()  # 所有街景入口共用；不包含后续 AI 调用。
_MAPS_CAPTURE_SECONDS = 120.0
_MAPS_SLOT_SECONDS = _MAPS_CAPTURE_SECONDS + 5  # 含进程清理
_MAPS_QUEUE_TIMEOUT = 5 * _MAPS_SLOT_SECONDS + 5
_MAPS_STAGE_SECONDS = _MAPS_QUEUE_TIMEOUT + _MAPS_CAPTURE_SECONDS + 190
_worker_deadline = None  # 只在独立采图进程中设置，所有角度和重试共用。
_RETRY_MIN_SECONDS = 45
_MAPS_QUEUE_CONDITION = threading.Condition()
_MAPS_WAITERS = deque()
_MAPS_ACTIVE = False
_MAPS_COOLDOWNS = {}       # None 为进程内全局退避，受限时不再跨地址继续访问。
_MAPS_COOLDOWN_SECONDS = {"limited_view": 60, "challenge": 120}
_MAPS_MAX_COOLDOWN = 900
_MAPS_FAILURE_STREAK = 0
_CHALLENGE_MARKERS = (
    "i'm not a robot", "i’m not a robot", "unusual traffic",
    "please complete the recaptcha", "please verify you are human",
    "请完成验证码", "我们的系统检测到您的计算机网络中存在异常流量",
)
_LIMITED_MARKER = "limited view of google maps"


def _maps_cooldown(address):
    key = listing_parts(address) or address.casefold()
    with _GOOGLE_LOCK:
        now = time.monotonic()
        for scope in (None, key):
            saved = _MAPS_COOLDOWNS.get(scope)
            if saved and saved[0] > now:
                return dict(saved[1], retry_after_s=math.ceil(saved[0] - now))
    return None


def _maps_failure(access, photos):
    if access["kind"] in ("busy", "stopped"):
        message = ("街景采集排队超时，本轮跳过，待重试" if access["kind"] == "busy"
                   else "街景核查已停止")
        return {"status": "suspect", "blocked": True, "screenshot": "", "extra_shots": [],
                "message": f"Google Maps 访问失败，{message}，未进行识图",
                "maps_access": access, "detail": {}, "photos": photos}
    kind = "验证页" if access["kind"] == "challenge" else "受限视图"
    return {"status": "suspect", "blocked": True, "screenshot": "", "extra_shots": [],
            "message": f"Google Maps 访问失败，{kind}，未取得可用室外街景，未进行识图"
                       f"（本地全局冷却约 {access['retry_after_s']} 秒，不保证届时恢复）",
            "maps_access": access, "detail": {}, "photos": photos}


def _maps_cancelled():
    from .. import browser
    return stop_requested() or browser.current_job_cancelled()


@contextmanager
def _maps_slot(address, progress=None, *, until=None):
    """串行采集；等待中可停止/退避，取得槽位后再次检查，避免放行竞态。"""
    global _MAPS_ACTIVE
    token = object()
    with _MAPS_QUEUE_CONDITION:
        ahead = len(_MAPS_WAITERS) + int(_MAPS_ACTIVE)
        deadline = time.monotonic() + min(_MAPS_QUEUE_TIMEOUT, min(ahead, 5) * _MAPS_SLOT_SECONDS + 5)
        if until is not None:
            deadline = min(deadline, until)
        _MAPS_WAITERS.append(token)
    acquired, pause, announced = False, None, -math.inf
    try:
        while True:
            if _maps_cancelled():
                pause = {"kind": "stopped", "retry_after_s": 0}
                break
            if pause := _maps_cooldown(address):
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                pause = {"kind": "busy", "retry_after_s": 0}
                break
            with _MAPS_QUEUE_CONDITION:
                first = _MAPS_WAITERS[0] is token
                position = list(_MAPS_WAITERS).index(token) + int(_MAPS_ACTIVE)
            if first and _MAPS_CAPTURE_LOCK.acquire(timeout=min(0.2, remaining)):
                acquired = True
                with _MAPS_QUEUE_CONDITION:
                    _MAPS_WAITERS.remove(token)
                    _MAPS_ACTIVE = True
                    _MAPS_QUEUE_CONDITION.notify_all()
                pause = ({"kind": "stopped", "retry_after_s": 0} if _maps_cancelled()
                         else _maps_cooldown(address))
                if not pause and progress:
                    progress(f"开始 Google Maps 采图，单条总时限 {_MAPS_CAPTURE_SECONDS:g} 秒")
                break
            now = time.monotonic()
            if progress and now - announced >= 15:
                progress(f"Google Maps 按序排队，前方约 {position} 条，本次剩余等待上限 {math.ceil(remaining)} 秒")
                announced = now
            with _MAPS_QUEUE_CONDITION:
                _MAPS_QUEUE_CONDITION.wait(min(.2, max(0, remaining)))
        yield pause
    finally:
        with _MAPS_QUEUE_CONDITION:
            if token in _MAPS_WAITERS:
                _MAPS_WAITERS.remove(token)
            if acquired:
                _MAPS_ACTIVE = False
                _MAPS_CAPTURE_LOCK.release()
            _MAPS_QUEUE_CONDITION.notify_all()


def _maps_succeeded():
    global _MAPS_FAILURE_STREAK
    with _GOOGLE_LOCK:
        _MAPS_FAILURE_STREAK = 0


def _maps_page_text(page):
    try:
        text = page.evaluate("() => document.body.innerText || ''")
        return " ".join(text.lower().split()) if isinstance(text, str) else ""
    except Exception:
        return ""


def _access_evidence(page):
    # 在切换到坐标定位前保留原页面。剔除查询字串、标识符、跳转参数及账号信息。
    url, image = "", None
    try:
        parsed = urlsplit(page.url)
        if parsed.scheme == "https" and parsed.hostname in ("www.google.com", "maps.google.com", "google.com"):
            route = re.match(r"^/(?:sorry|maps(?:/search|/place|/@)?)(?=/|$)", parsed.path)
            url = "https://" + parsed.hostname + (route[0] if route else "/")
    except Exception:
        pass
    # 只存白名单命中短语，不存可能含账号/地址的正文上下文。
    text = _maps_page_text(page)
    matches = [marker for marker in (*_CHALLENGE_MARKERS, _LIMITED_MARKER) if marker in text]
    try:
        image = page.screenshot(timeout=2000, full_page=False)
    except Exception:
        pass
    return url, image, matches


def _capture_phase(name):
    """采图子进程注册阶段回调。只用固定阶段名，不记录地址或 URL。"""


def _capture_checkpoint(shots=None):
    """隔离采图进程可覆盖此回调，及时保存已完成角度和访问限制。"""


def _mark_restricted(page, address, tag, kind, evidence=None):
    global _MAPS_FAILURE_STREAK
    evidence = evidence or _access_evidence(page)
    url, image = evidence[:2]
    matches = evidence[2] if len(evidence) > 2 else []
    access = dict(kind=kind, url=url, screenshot="", scope="global", cooldown_source="local",
                  matched_text=matches)
    if isinstance(image, bytes) and image.startswith(b"\x89PNG\r\n\x1a\n"):
        try:
            # 诊断图不进入挂牌原图、街景图、AI 或导出列表。
            prefix = re.sub(r"[^a-zA-Z0-9-]", "-", tag)[:64]
            path = Path(config.SHOTS_DIR) / f"{prefix}_access_{kind}_{uuid.uuid4().hex}.png"
            path.write_bytes(image)
            access["screenshot"] = str(path)
        except OSError:
            pass
    with _GOOGLE_LOCK:
        now = time.monotonic()
        for old in [k for k, (until, _) in _MAPS_COOLDOWNS.items() if until <= now]:
            del _MAPS_COOLDOWNS[old]
        _MAPS_FAILURE_STREAK = min(_MAPS_FAILURE_STREAK + 1, 6)
        seconds = min(_MAPS_MAX_COOLDOWN, _MAPS_COOLDOWN_SECONDS[kind] * 2 ** (_MAPS_FAILURE_STREAK - 1))
        access.update(retry_after_s=seconds, consecutive_failures=_MAPS_FAILURE_STREAK)
        _MAPS_COOLDOWNS[None] = (now + seconds, access.copy())
    print(f"[Google Maps] {kind} 本地全局冷却 {seconds}s；"
          f"命中={','.join(matches) or '未保留正文命中'}；页面={url or '未知'}", flush=True)
    _capture_checkpoint()
    return access


def _google_throttle() -> bool:
    """所有工人共用的 Google Maps 请求最小间隔（不持锁 sleep，避免排队堵死）。"""
    global _GOOGLE_LAST
    with _GOOGLE_LOCK:
        now = time.monotonic()
        _GOOGLE_LAST = max(now, _GOOGLE_LAST + _GOOGLE_MIN_GAP)
        wait = _GOOGLE_LAST - now
    interruptible_sleep(wait)
    with _GOOGLE_LOCK:
        challenge = _MAPS_COOLDOWNS.get(None)
        return not stop_requested() and not (challenge and challenge[0] > time.monotonic())


def _google_blocked(page) -> bool:
    """Google 反爬验证页：检测到就立刻放弃本次街景，不再空等/重试。

    实测出口 IP 被限流时 Google 返回近乎纯白的 reCAPTCHA 页
    ('I'm not a robot' / 'unusual traffic')，旧逻辑只判黑屏，会把它
    当有效图或连等 3s+6s 重试，单条步骤3白耗几十秒还导出白图。"""
    text = _maps_page_text(page)
    return any(w in text for w in _CHALLENGE_MARKERS)


class GoogleMapsLimitedError(RuntimeError):
    """Google 的受限视图没有提供可用全景，不能据此断言地址无街景。"""

    def __init__(self, message="Google Maps 显示受限视图", evidence=None):
        super().__init__(message)
        self.evidence = evidence


def _google_limited(page) -> bool:
    return _LIMITED_MARKER in _maps_page_text(page)


def _bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """从街景拍摄点 (lat1,lon1) 指向房源坐标 (lat2,lon2) 的方位角（0=北，顺时针）。"""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def _panorama(url):
    """读取 Maps 实际打开的拍摄点、镜头方向和全景 ID。排除用户上传的室内全景。"""
    view = re.search(r"/@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?),[\d.]+a,[\d.]+y,"
                     r"(?:(-?\d+(?:\.\d+)?)h,)?[\d.]+t", url)
    pano = re.search(r"!1s([\w-]+)!2e0(?:!|[?#]|$)", url)
    if not (view and pano):
        return None
    lat, lon, heading = map(float, view.groups("0"))
    if not (lat or lon) or abs(lat) > 90 or abs(lon) > 180:
        return None
    return lat, lon, heading, pano[1]


def _metres(a, b):
    """仅用于街区内短距离；经度按所在纬度换算。"""
    return 111320 * math.hypot(a[0] - b[0], (a[1] - b[1]) * math.cos(math.radians(a[0])))


def _aim(view, pin):
    # 目标与相机几乎重合时，微小的坐标偏移就能把镜头翻到对街。
    if not view or not 3 <= _metres(view, pin) <= 175:
        return None
    lat, lon, _, pano = view
    return lat, lon, _bearing(lat, lon, *pin), pano, pin


def _view_near(page, point, pano=""):
    """先读取 Maps 实际落点，不能把请求坐标或预览图的 yaw 当相机姿态。"""
    if stop_requested():
        return None
    if _google_throttle() is False or stop_requested():
        return None
    url = (f"https://www.google.com/maps/@?api=1&hl=en&map_action=pano"
           f"&viewpoint={point[0]:.7f}%2C{point[1]:.7f}")
    _capture_phase('panorama_lookup')
    _goto_retry(page, url + (f"&pano={pano}" if pano else ""), timeout=18000, wait=2500, retries=0)
    if stop_requested() or _google_blocked(page):
        return None
    if _google_limited(page):
        raise GoogleMapsLimitedError(evidence=_access_evidence(page))
    if not _panorama(page.url):
        try:
            _capture_phase("panorama_wait")
            page.wait_for_url(re.compile(r",[\d.]+a,[\d.]+y,.*!1s[\w-]+!2e0(?:!|[?#]|$)"), timeout=12000)
        except PlaywrightTimeout:
            if _google_limited(page):
                raise GoogleMapsLimitedError()
            # 没有覆盖时 Maps 停留在二维地图。只处理等待全景超时，网络异常仍交给上层。
            return None
    if stop_requested() or _google_blocked(page):
        return None
    if _google_limited(page):
        raise GoogleMapsLimitedError(evidence=_access_evidence(page))
    view = _panorama(page.url)
    return view if view and (not pano or view[3] == pano) else None


def _open_search_place(page, address, curb):
    """同名结果只选择地址相符且经独立坐标确认的唯一详情卡。"""
    items = page.evaluate("""() => [...document.querySelectorAll('[role="article"] a[href*="/maps/place/"]')]
        .slice(0,30).map(a => ({url:a.href, title:a.getAttribute('aria-label') || a.innerText,
            text:a.closest('[role="article"]').innerText}))""")
    candidates = {}
    unresolved = False
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        try:
            parsed = urlsplit(item.get("url") or "")
            if (parsed.scheme != "https" or parsed.hostname != "www.google.com"
                    or parsed.username is not None or parsed.password is not None
                    or parsed.port not in (None, 443) or not parsed.path.startswith("/maps/place/")):
                continue
            label = unquote_plus(parsed.path.split("/maps/place/", 1)[1].split("/", 1)[0])
            locations = [line.strip() for line in str(item.get("text") or "").splitlines()
                         if CITY_STATE_ZIP.fullmatch(line.strip())]
            if not any(same_building(address, value) for value in
                       [label, *[label + ", " + location for location in locations]]):
                continue
            coordinate = re.search(r"!3d(-?[\d.]+)!4d(-?[\d.]+)", parsed.path)
            if not coordinate:
                unresolved = True
                continue
            pin = tuple(map(float, coordinate.groups()))
            if not all(math.isfinite(v) for v in pin) or abs(pin[0]) > 90 or abs(pin[1]) > 180:
                unresolved = True
                continue
            if _metres(pin, curb) > 175:
                continue
            place = re.search(r"!1s([^!/?]+)", parsed.path)
            key = (place[1] if place else parsed.path, pin)
            place_id = re.search(r"!19s([\w-]+)", parsed.path)
            url = ("https://www.google.com/maps/search/?api=1&hl=en&query=" + quote_plus(address)
                   + "&query_place_id=" + quote_plus(place_id[1])) if place_id else item["url"]
            candidates[key] = (url, pin)
        except (TypeError, ValueError):
            continue
    if unresolved or len(candidates) != 1 or stop_requested() or _google_blocked(page):
        return None
    url, selected = next(iter(candidates.values()))
    if _google_limited(page):
        raise GoogleMapsLimitedError(evidence=_access_evidence(page))
    if _google_throttle() is False or stop_requested():
        return None
    _capture_phase('place_open')
    _goto_retry(page, url, timeout=25000, wait=2500, retries=0)
    if stop_requested() or _google_blocked(page):
        return None
    if _google_limited(page):
        raise GoogleMapsLimitedError(evidence=_access_evidence(page))
    try:
        # SPA 先显示原链接，稍后才把完整地址写入 URL；等待正规详情地址后再做复核。
        page.wait_for_url(lambda value: same_building(address, unquote_plus(
            urlsplit(str(value)).path.split("/maps/place/", 1)[-1].split("/", 1)[0])), timeout=8500)
    except PlaywrightTimeout:
        pass
    if stop_requested() or _google_blocked(page):
        return None
    if _google_limited(page):
        raise GoogleMapsLimitedError(evidence=_access_evidence(page))
    final = urlsplit(page.url)
    point = re.search(r"!3d(-?[\d.]+)!4d(-?[\d.]+)", final.path)
    label = unquote_plus(final.path.split("/maps/place/", 1)[-1].split("/", 1)[0])
    pin = tuple(map(float, point.groups())) if point else None
    if (final.scheme != "https" or final.hostname != "www.google.com" or final.username is not None
            or final.password is not None or final.port not in (None, 443)
            or not final.path.startswith("/maps/place/") or not same_building(address, label)
            or not pin or _metres(pin, selected) > 5 or _metres(pin, curb) > 175):
        raise RuntimeError("Google Maps 地址结果跳转后不一致，停止本轮取景")
    return pin


def _open_address_view(page, address):
    """从目标地址卡获得建筑坐标，再以独立的全景相机坐标计算朝向。"""
    if stop_requested():
        return None
    if _google_throttle() is False or stop_requested():
        return None
    _capture_phase('address_search')
    _goto_retry(page, "https://www.google.com/maps/search/?api=1&hl=en&query=" + quote_plus(address),
                timeout=30000, wait=3000, retries=0)
    if _google_blocked(page):
        return None
    if _google_limited(page):
        # 明确受限就停止，不再换坐标/新页面继续请求。
        raise GoogleMapsLimitedError(evidence=_access_evidence(page))
    pin = None
    curb = None
    curb_loaded = isinstance(page.url, str) and urlsplit(page.url).path.startswith("/maps/search/")
    if curb_loaded:
        _capture_phase('geocode')
        curb = _geocode(address)
        if stop_requested() or _google_blocked(page):
            return None
        if _google_limited(page):
            raise GoogleMapsLimitedError(evidence=_access_evidence(page))
        if curb:
            _capture_phase('place_match')
            pin = _open_search_place(page, address, curb)
        if stop_requested() or _google_blocked(page):
            return None
        if _google_limited(page):
            raise GoogleMapsLimitedError(evidence=_access_evidence(page))
    try:
        if pin is None:
            _capture_phase('place_wait')
            page.wait_for_url(re.compile(r"/place/.*!3d-?[\d.]+!4d"), timeout=22000)
            point = re.search(r"!3d(-?[\d.]+)!4d(-?[\d.]+)", page.url)
            if point and "/place/" in page.url:
                pin = tuple(map(float, point.groups()))
        if pin is not None:
            if stop_requested() or _google_blocked(page):
                return None
            if _google_limited(page):
                raise GoogleMapsLimitedError(evidence=_access_evidence(page))
            # 低速机器上预览晚于同名工具栏出现。只等本地址带缩略图的按钮。
            button = page.locator(
                'button[aria-label="Street View"]:has(img[src*="streetviewpixels"]),'
                'button[aria-label="街景"]:has(img[src*="streetviewpixels"])').first
            _capture_phase('preview_wait')
            button.wait_for(state="visible", timeout=8500)
            if stop_requested() or _google_blocked(page):
                return None
            if _google_limited(page):
                raise GoogleMapsLimitedError(evidence=_access_evidence(page))
            preview = button.locator('img[src*="streetviewpixels"]').first
            if preview.count():
                params = parse_qs(urlsplit(preview.get_attribute("src")).query)
                pano = params.get("panoid", [""])[0]
            else:
                pano = ""
            if re.fullmatch(r"[\w-]{22}", pano):
                view = _view_near(page, pin, pano)
            else:
                button.click(timeout=7500)
                page.wait_for_url(re.compile(r",[\d.]+a,[\d.]+y,"), timeout=9000)
                page.wait_for_timeout(1800)
                view = _panorama(page.url)
            if stop_requested() or _google_blocked(page):
                return None
            if _google_limited(page):
                raise GoogleMapsLimitedError(evidence=_access_evidence(page))
            aimed = _aim(view, pin)
            if aimed:
                return aimed
    except GoogleMapsLimitedError:
        raise
    except Exception as exc:
        if "ERR_CONNECTION_CLOSED" in str(exc):
            raise
    if stop_requested() or _google_blocked(page):
        return None
    # 提示可能在等待地址详情时才出现，受限后不再做坐标导航。
    if _google_limited(page):
        raise GoogleMapsLimitedError(evidence=_access_evidence(page))

    # 无可用正面预览时优先从门牌所在道路拍摄。最近的全景也可能在后巷或停车场。
    if not curb_loaded:
        _capture_phase('geocode')
        curb = _geocode(address)
    if stop_requested():
        return None
    if curb and (not pin or 5 <= _metres(curb, pin) <= 175):
        aimed = _aim(_view_near(page, curb), pin or curb)
        if aimed or stop_requested() or _google_blocked(page):
            return aimed
    aimed = _aim(_view_near(page, pin), pin) if pin else None
    return aimed


def _side_view(page, front, pin, side):
    """沿楼面左右各试一个路边位置，重新计算实际落点看向同一栋楼的方向。"""
    lat, lon, heading, _ = front
    # 近楼避免横移过远，远楼也不跨越整个街区。
    distance = min(24.0, max(9.0, _metres(front, pin) * 0.65))
    angle = math.radians(heading + side * 90)
    point = (lat + distance * math.cos(angle) / 111320,
             lon + distance * math.sin(angle) / (111320 * math.cos(math.radians(lat))))
    view = _view_near(page, point)
    if not view or view[3] == front[3] or _metres(view, point) > distance * 0.8:
        return None
    aimed = _aim(view, pin)
    if not aimed:
        return None
    delta = (aimed[2] - heading + 180) % 360 - 180
    if not 5 <= -side * delta <= 65:
        return None
    return aimed[:4]


def _neighbor_view(page, front, pin, side):
    """最多沿路侧移30米找新室外全景，拒绝原点、远处吸附和跨街区取景。"""
    if not pin or stop_requested():
        return None
    angle = math.radians(front[2] + side * 90)
    point = (front[0] + 30 * math.cos(angle) / 111320,
             front[1] + 30 * math.sin(angle) / (111320 * math.cos(math.radians(front[0]))))
    view = _view_near(page, point)
    if (not view or view[3] == front[3] or not 5 <= _metres(front, view) <= 60
            or _metres(view, point) > 25 or _metres(view, pin) > 175):
        return None
    aimed = _aim(view, pin)
    return aimed[:4] if aimed else None


def _camera_fov(camera, pin):
    """路宽、建筑后退距离大时收窄视场，避免将大半画面留给路面。"""
    if not pin:
        return 90
    distance = _metres(camera, pin)
    # 近距离保留宽幅以免裁掉楼顶；远处仍为定位偏差和高层建筑留出边缘。
    return round(max(48, min(90, math.degrees(2 * math.atan2(35, distance)))))


def _capture_street_views(page, address, tag, *, max_views=3):
    """正视目标建筑，再从左右侧回望。找不到邻近全景时仅在楼面范围内微调。"""
    deadline = (_worker_deadline or time.monotonic() + _MAPS_CAPTURE_SECONDS) - 5
    view = _open_address_view(page, address)
    if not view:
        return []
    front = view[:4]
    pin = view[4] if len(view) > 4 else None

    def capture(camera):
        lat, lon, target, pano = camera
        heading = round(target) % 360
        if _google_throttle() is False or stop_requested():
            return None
        url = (f"https://www.google.com/maps/@?api=1&hl=en&map_action=pano&viewpoint={lat}%2C{lon}"
               f"&pano={pano}&heading={heading}&pitch={12 if max_views == 8 else 6}"
               f"&fov={90 if max_views == 8 else _camera_fov(camera, pin)}")
        _capture_phase('camera_open')
        _goto_retry(page, url, timeout=18000, wait=2500, retries=0)
        if stop_requested() or _google_blocked(page):
            return None
        if _google_limited(page):
            raise GoogleMapsLimitedError()
        # 不点击画布，点击可能沿街移动到另一个拍摄点。
        _capture_phase('canvas_wait')
        page.wait_for_function("""() => {
            const text = document.body.innerText;
            return /Google Street View|Google 街景/i.test(text)
                && !/No Street View imagery|无街景图像/i.test(text)
                && [...document.querySelectorAll('canvas')].some(c => {
                    const r = c.getBoundingClientRect();
                    return c.width > 300 && c.height > 200 && r.width > innerWidth * .5
                        && r.height > innerHeight * .5 && getComputedStyle(c).visibility !== "hidden";
                });
        }""", timeout=16000)
        for delay in (2600, 3800):
            _capture_phase('render')
            page.wait_for_timeout(delay)
            if stop_requested() or _google_blocked(page):
                return None
            if _google_limited(page):
                raise GoogleMapsLimitedError()
            actual = _panorama(page.url)
            if (not actual or actual[3] != pano or _metres(actual, camera) > 3
                    or abs((actual[2]-heading+180) % 360-180) > 3):
                continue
            _capture_phase('image_check')
            path = shot(page, f"{tag}_maps_review_{actual[0]}_{actual[1]}_{heading}_{pano}")
            if not path:
                continue
            if not _usable_street_image(path) or not _usable_street_image(_crop_clean(path)):
                Path(path).unlink(missing_ok=True)
                continue
            return path
        return ""

    shots = []
    timed_out = False
    neighbors, seen_panos = {}, {front[3]}
    for side in ((-1, -2, -3, 1, 2, 3) if max_views == 6 else
                 (4, 2, 6, 1, 3, 5, 7, 0) if max_views == 8 else
                 ((0,) if max_views == 1 else (0, -1, 1))):
        if stop_requested():
            return []
        if deadline - time.monotonic() < (15 if shots else 0):
            break
        camera = front
        if max_views == 8:
            # 原地旋转，不借用定位点推算方向；实际 pano/坐标/朝向仍由 capture 校验。
            camera = front[0], front[1], (front[2] + side * 45) % 360, front[3]
        elif side:
            try:
                _capture_phase('side_lookup')
                if max_views == 6:
                    direction = -1 if side < 0 else 1
                    if abs(side) == 1:
                        nearby = _neighbor_view(page, front, pin, direction)
                        if nearby and nearby[3] not in seen_panos:
                            neighbors[direction] = nearby
                            seen_panos.add(nearby[3])
                    camera = neighbors.get(direction)
                    if camera:
                        camera = (camera[0], camera[1],
                                  camera[2] + (0, -35, 35)[abs(side) - 1], camera[3])
                else:
                    camera = _side_view(page, front, pin, side) if pin else None
            except GoogleMapsLimitedError as exc:
                if shots:
                    _mark_restricted(page, address, tag, "limited_view", exc.evidence)
                    break
                raise
            except Exception as exc:
                if "ERR_CONNECTION_CLOSED" in str(exc):
                    if shots:
                        _capture_phase("connection_closed_partial")
                        break
                    raise
                if isinstance(exc, PlaywrightTimeout):
                    timed_out = True
                    _capture_phase("side_timeout")
                camera = None
            if stop_requested() or _google_blocked(page) or time.monotonic() >= deadline:
                break
            if not camera:
                if max_views == 6:
                    continue
                camera = front[0], front[1], front[2] + side * 18, front[3]
        try:
            path = capture(camera)
        except GoogleMapsLimitedError as exc:
            if shots:
                _mark_restricted(page, address, tag, "limited_view", exc.evidence)
                break
            raise
        except Exception as exc:
            if stop_requested() or _google_blocked(page):
                break
            if _google_limited(page):
                if shots:
                    _mark_restricted(page, address, tag, "limited_view")
                    break
                raise GoogleMapsLimitedError() from exc
            if "ERR_CONNECTION_CLOSED" in str(exc):
                if shots:
                    _capture_phase("connection_closed_partial")
                    break
                raise
            if isinstance(exc, PlaywrightTimeout):
                timed_out = True
                _capture_phase("angle_timeout")
            if not side and not pin:
                raise
            print(f"[Google Maps] {tag} 朝向 {camera[2]:.0f}° 未完成: {type(exc).__name__}", flush=True)
            continue
        if path is None:
            break
        if path:
            _capture_phase('accepted')
            shots.append(path)
            _capture_checkpoint(shots)
            if len(shots) >= max_views:
                break
    if stop_requested():
        return []
    if not shots and (timed_out or time.monotonic() >= deadline):
        raise PlaywrightTimeout("街景角度采图超时")
    return shots


grab_listing_photos = _grab_listing_photos


def _execute_maps_capture(address, tag, photos, *, max_views=3, progress=None, timeout=None):
    from ..maps_capture_process import capture
    global _MAPS_FAILURE_STREAK
    result, access = capture(address, tag, photos, max_views=max_views,
                             timeout=_MAPS_CAPTURE_SECONDS if timeout is None else timeout,
                             cancelled=_maps_cancelled, progress=progress)
    if access and access.get("kind") in _MAPS_COOLDOWN_SECONDS:
        with _GOOGLE_LOCK:
            _MAPS_FAILURE_STREAK = min(_MAPS_FAILURE_STREAK + 1, 6)
            seconds = min(_MAPS_MAX_COOLDOWN,
                          _MAPS_COOLDOWN_SECONDS[access["kind"]] * 2 ** (_MAPS_FAILURE_STREAK - 1))
            access = dict(access, retry_after_s=seconds, consecutive_failures=_MAPS_FAILURE_STREAK)
            _MAPS_COOLDOWNS[None] = (time.monotonic() + seconds, access.copy())
        if (isinstance(result, dict)
                and (result.get("maps_access") or {}).get("kind") in _MAPS_COOLDOWN_SECONDS):
            result = _maps_failure(access, photos)
    elif (isinstance(result, list) and result) or (isinstance(result, dict) and result.get("status") == "pass"):
        _maps_succeeded()
    return result


def capture_address_main(address: str, tag: str = "address", *, progress=None):
    """地址取证仅拍首个对准目标的室外街景，不做房源比对或付费 AI。"""
    with _maps_slot(_strip_unit(address), progress) as pause:
        if pause:
            return _maps_failure(pause, [])
        return _execute_maps_capture(address, tag, [], max_views=1, progress=progress)


def _capture_address_main_serial(address, tag):
    street = _strip_unit(address)
    if pause := _maps_cooldown(street):
        return _maps_failure(pause, [])
    if stop_requested():
        return {"status": "suspect", "message": "街景核查已停止", "screenshot": ""}
    _capture_phase("browser_open")
    page = new_maps_page()
    try:
        photos = _capture_street_views(page, street, tag, max_views=1)
        restricted = _maps_cooldown(street)
        if not restricted and not stop_requested():
            kind = ("challenge" if _google_blocked(page) else
                    "limited_view" if _google_limited(page) else None)
            if kind:
                restricted = _mark_restricted(page, street, tag, kind)
        if not photos:
            if restricted:
                return _maps_failure(restricted, [])
            return {"status": "suspect", "message": "未取得可用室外街景，可能无覆盖或访问受限",
                    "screenshot": ""}
        if not restricted:
            _maps_succeeded()
        return {"status": "pass", "message": "已取得面向目标地址的室外街景；拍摄时间以图中标注为准",
                "screenshot": photos[0]}
    except GoogleMapsLimitedError as exc:
        return _maps_failure(_mark_restricted(page, street, tag, "limited_view", exc.evidence), [])
    finally:
        _capture_phase("browser_close")
        close_maps_page(page)


def _read_maps(address, tag, photos, *, progress=None):
    with _maps_slot(_strip_unit(address), progress) as pause:
        if pause:
            return _maps_failure(pause, photos)
        return _execute_maps_capture(address, tag, photos, progress=progress)


def _read_maps_serial(address, tag, photos, *, max_views=3):
    from ..maps_capture_process import _failure

    deadline = _worker_deadline or time.monotonic() + _MAPS_CAPTURE_SECONDS
    street = _strip_unit(address)
    failure = None
    for attempt in range(1 if max_views in (6, 8) else 2):
        if failure == "ERR_CONNECTION_CLOSED":
            if deadline - time.monotonic() < _RETRY_MIN_SECONDS + 5:
                _capture_phase("retry_budget_exhausted")
                return _failure("capture_error", photos, failure)
            _capture_phase("connection_backoff")
            interruptible_sleep(5)
        if stop_requested():
            return []
        if pause := _maps_cooldown(street):
            return _maps_failure(pause, photos)
        if attempt and deadline - time.monotonic() < _RETRY_MIN_SECONDS:
            _capture_phase("retry_budget_exhausted")
            if failure == "ERR_CONNECTION_CLOSED":
                return _failure("capture_error", photos, failure)
            return _failure("capture_timeout", photos, "剩余时间不足以重新采图")
        failure = None
        _capture_phase('browser_open')
        page = new_maps_page()
        try:
            try:
                shots = (_capture_street_views(page, street, tag, max_views=max_views) if max_views in (6, 8)
                         else _capture_street_views(page, street, tag))
            except PlaywrightTimeout:
                _capture_phase("page_timeout")
                failure = "地图页面加载超时"
                shots = []
            except Exception as exc:
                if "ERR_CONNECTION_CLOSED" not in str(exc):
                    raise
                _capture_phase("connection_closed")
                failure = "ERR_CONNECTION_CLOSED"
                shots = []
            if stop_requested():
                return []
            if pause := _maps_cooldown(street):
                return shots or _maps_failure(pause, photos)
            if _google_blocked(page):
                access = _mark_restricted(page, street, tag, "challenge")
                return shots or _maps_failure(access, photos)
            if _google_limited(page):
                access = _mark_restricted(page, street, tag, "limited_view")
                return shots or _maps_failure(access, photos)
            if shots:
                _maps_succeeded()
                return shots
            if attempt or max_views in (6, 8):
                if failure:
                    return _failure("capture_error" if failure == "ERR_CONNECTION_CLOSED" else "capture_timeout",
                                    photos, failure)
                return []
            print(f"[Google Maps] {tag} 首次未取得街景，换新页面重试一次", flush=True)
        except GoogleMapsLimitedError as exc:
            return _maps_failure(_mark_restricted(page, street, tag, "limited_view", exc.evidence), photos)
        except Exception as exc:
            return {"status": "suspect", "screenshot": "", "extra_shots": [],
                    "message": f"Google Maps 访问失败: {exc}", "detail": {}, "photos": photos}
        finally:
            _capture_phase('browser_close')
            close_maps_page(page)


def _select_views(shots, indices):
    """返回可导出图和仅供复核的候选。只有本轮明确入选的角度才带 ok 标记。"""
    selected = []
    remaining = list(shots)
    ranked = [shots[i - 1] for i in indices if type(i) is int and 1 <= i <= len(shots)]
    for path in dedupe_photos(ranked, exact_only=True):
        source = Path(path)
        display = source.with_name(source.name.replace("_maps_review_", "_photo_sv_ok_", 1))
        if display == source or display.exists():
            continue
        try:
            source.rename(display)
        except OSError:
            continue
        selected.append(str(display))
        remaining.remove(path)
    return selected, remaining


def grab_streetview_as_photo(address: str, tag: str) -> list:
    """补图成功后，展示图排首位，其他有效方向一并回写供复核和导出。"""
    shots = _read_maps(address, tag, [])
    if not isinstance(shots, list) or not shots:
        return []
    shots = dedupe_photos(shots, exact_only=True)
    picked = deepseek_client.pick_best_streetviews(shots, limit=len(shots), address=address)
    selected, _ = _select_views(shots, picked)
    return selected


def check_street_view(address: str, listing_url: str = "", tag: str = "maps",
                      photos: list = None, *, require_original: bool = False,
                      shared_gallery: bool = False, check_business: bool = False,
                      business_search=None, office_verified: bool = False, progress=None,
                      conflict_check=None, photo_complete=None, retry_views=None, prior_street=None,
                      reread_buildings=False) -> dict:
    """网络重读只包裹图片采集，避免重复提交后续 AI 对比。"""
    search_deadline = time.monotonic() + _MAPS_STAGE_SECONDS - 90
    if _maps_cancelled():
        return _maps_failure({"kind": "stopped", "retry_after_s": 0}, photos)
    from .. import street_retry
    street_shots = None
    if not prior_street:
        street_shots = street_retry.validated_views(retry_views, tag, address) if retry_views else None
        if street_shots and progress:
            progress(f"复用上次模型连接失败时保存的 {len(street_shots)} 张街景，重新核验")
        if not street_shots:
            street_shots = read_with_recovery(lambda: _read_maps(address, tag, photos, progress=progress)
                                             if progress else _read_maps(address, tag, photos))
    if _maps_cancelled():
        return _maps_failure({"kind": "stopped", "retry_after_s": 0}, photos)
    # None 表示尚未取图；主流程传来的空列表表示已检查过相册，不再重复访问。
    if photos is None and listing_url and not isinstance(street_shots, dict):
        photos = read_with_recovery(lambda: _grab_listing_photos(listing_url, tag, address=address))
    if listing_url and (urlsplit(listing_url).hostname or "").removeprefix("www.") != "cbre.com":
        require_original = True
    if _maps_cancelled():
        return _maps_failure({"kind": "stopped", "retry_after_s": 0}, photos)
    options = dict(require_original=require_original, shared_gallery=shared_gallery,
                   check_business=check_business, business_search=business_search,
                   office_verified=office_verified, progress=progress)
    if reread_buildings:
        options.update(building_rows=[], require_original=True)
    primary = prior_street or (street_shots if isinstance(street_shots, dict) else
               _assess_views(address, street_shots, photos, **options))
    number = re.match(r"^\s*(\d+)\s", address or "")

    def eligible(item):
        detail = item.get("detail") or {}
        source_numbers = {str(n).strip() for n in detail.get("source_numbers") or [] if str(n).strip()}
        # 每轮重查同样的保护，不用新视角推翻明确冲突或服务故障。
        return (not prior_street and photos and item.get("status") == "suspect"
            and detail.get("conclusion") == "suspect" and detail.get("source_exteriors")
            and not detail.get("multi_building") and not detail.get("matched_views")
            and not item.get("blocked") and not item.get("maps_access")
            and not deepseek_client._number_conflict(address, detail)
            and (not source_numbers or (number and source_numbers == {number[1]}))
            and not _maps_cancelled() and not _maps_cooldown(_strip_unit(address))
            and not (conflict_check and conflict_check(address, item))
            and search_deadline - time.monotonic() >= 30)

    for max_views in (8, 6):
        if not eligible(primary):
            break
        detail = primary.get("detail") or {}
        if progress:
            progress("原有街景未确认同楼，追加一次 45° 间隔的全方向搜索（最多八个方向）"
                     if max_views == 8 else "全方向搜索仍未确认同楼，追加一次左右相邻拍摄点搜索（最多六张）")
        extra = _read_maps_sweep(address, tag, photos, search_deadline, progress, max_views=max_views)
        if _maps_cancelled():
            return _maps_failure({"kind": "stopped", "retry_after_s": 0}, photos)
        if isinstance(extra, list) and extra:
            previous = [primary.get("screenshot"), *(primary.get("extra_shots") or [])]
            history = detail.get("google_direction_search") or {}
            rounds = [*(history.get("rounds") or []), dict(
                mode=max_views, additional_views=len(extra), previous_message=detail.get("reason", ""))]
            primary = _assess_views(address, [p for p in previous if p] + extra, photos, **options)
            primary["detail"] = dict(primary.get("detail") or {}, google_direction_search=dict(
                history, additional_views=sum(r["additional_views"] for r in rounds), rounds=rounds))
        else:
            if isinstance(extra, dict) and extra.get("maps_access"):
                primary = dict(primary, maps_access=extra["maps_access"])
            break  # 受限、故障或空图不能再请求邻点。
    if not conflict_check:
        return primary
    return supplement_street(address, tag, photos, primary, conflict_check,
                             photo_complete=photo_complete, **options)


def _read_maps_sweep(address, tag, photos, deadline, progress=None, *, max_views=8):
    """只追加一轮搜索，排队后重新核算剩余预算，不突破本步骤时间上限。"""
    with _maps_slot(_strip_unit(address), progress, until=deadline) as pause:
        if pause:
            return _maps_failure(pause, photos)
        remaining = min(_MAPS_CAPTURE_SECONDS, deadline - time.monotonic())
        if remaining < 30 or _maps_cancelled():
            return []
        return _execute_maps_capture(address, tag, photos, max_views=max_views,
                                     progress=progress, timeout=remaining)


def _merge_verified_views(first, extra):
    """已分别通过同楼核验的视角重新编号。保留原核验依据和各批次的图源。"""
    old, new = first["detail"], extra["detail"]
    files = dict(old.get("view_files") or {})
    offset = max((int(k) for k in files if str(k).isdigit()), default=0)
    incoming = new.get("view_files") or {}
    mapping = {int(k): offset + int(k) for k in incoming if str(k).isdigit() and int(k) > 0}
    for i, j in mapping.items():
        files[str(j)] = incoming[str(i)]
    merged = dict(old, view_files=files)
    for key in ("matched_views", "valid_views"):
        merged[key] = list(old.get(key) or []) + [mapping[i] for i in new.get(key) or []
                                                   if type(i) is int and i in mapping]
    checks = list(old.get("view_checks") or [])
    for item in new.get("view_checks") or []:
        if isinstance(item, dict) and type(item.get("view")) is int and item["view"] in mapping:
            checks.append(dict(item, view=mapping[item["view"]], street_source=new.get("street_source")))
    merged["view_checks"] = checks
    if new.get("listing_use") == "office":
        merged["listing_use"] = "office"
    shots = [*first.get("extra_shots", []), extra.get("screenshot"), *extra.get("extra_shots", [])]
    return dict(first, detail=merged, extra_shots=list(dict.fromkeys(p for p in shots if p)),
                message=first["message"] + f" · {new.get('street_source')} 补充核实 {len(new.get('matched_views') or [])} 个视角")


def supplement_street(address, tag, photos, primary, conflict_check, *, photo_complete=None, **options):
    """仅补缺图和视角不足。服务故障、明确冲突和停止信号均不重放识图。"""
    from .street_sources import batches, credit
    progress = options.get("progress")

    def eligible(result):
        msg = result.get("message", "")
        detail = result.get("detail") or {}
        return (result.get("status") == "suspect" and not _maps_cancelled()
                and (result.get("maps_access") or {}).get("kind") != "stopped"
                and (result.get("business") or {}).get("status") != "fail"
                and not conflict_check(address, result)
                and not any(t in msg for t in ("调用失败", "无有效返回", "未配置", "已停止", "已终止"))
                and ("Google Maps 访问失败" in msg or "未取得可用室外街景" in msg
                     or detail.get("conclusion") == "suspect"))

    def needs_more(item):
        return (photo_complete is not None and item.get("status") == "pass"
                and not conflict_check(address, item) and not _maps_cancelled()
                and (item.get("business") or {}).get("status", "pass") == "pass"
                and not photo_complete(item))

    if not (eligible(primary) or needs_more(primary)) or not (photos or options.get("office_verified")):
        return primary
    report = []
    result = primary
    if progress:
        progress("合格图片或同楼证据不足，按需查询 Mapillary、KartaView")
    history = primary.get("detail") or {}
    lock = history.get("target_building")
    if history.get("multi_building") and not lock:
        return primary
    exclude = list((history.get("view_files") or {}).values())
    exclude.extend(history.get("examined_views") or [])
    try:
        with closing(batches(address, tag, _maps_cancelled, report, **({"exclude": exclude} if exclude else {}))) as sources:
            for source, shots in sources:
                if _maps_cancelled():
                    break
                if progress:
                    progress(f"{source} 获取 {len(shots)} 个候选视角，核对门牌、同楼和首层用途")
                if lock:
                    options["building_rows"] = [lock]
                checked = _assess_views(address, shots, photos, **options)
                checked["message"] = f"{source} 补证 · " + checked["message"]
                checked["detail"]["street_source"] = source
                detail = checked["detail"]
                report[-1].update(assessment=checked["status"], matched=len(detail.get("matched_views") or []),
                                  reason=str(detail.get("reason") or checked["message"])[:180])
                try:
                    credit(shots, report[-1])
                except Exception as exc:
                    report[-1]["error"] = f"署名失败（{type(exc).__name__}）"
                    if checked["status"] == "fail" or conflict_check(address, checked):
                        result = dict(checked, screenshot="", extra_shots=[])
                    break
                exclude.extend((detail.get("view_files") or {}).values())
                current_lock = detail.get("target_building")
                if detail.get("multi_building") and not lock:
                    # 旧批次没有按楼栋核实，不能将其图片并入新结果。
                    lock = current_lock
                    result = checked
                    if not lock:
                        break
                elif lock and current_lock != lock and checked.get("status") in ("pass", "fail"):
                    result = dict(checked, status="suspect", message="补证楼栋归属不一致，需复核",
                                  detail=dict(detail, multi_building=True, conclusion="suspect",
                                              valid_views=[], matched_views=[], best_view=0),
                                  business={})
                    break
                if checked["status"] == "fail" or conflict_check(address, checked):
                    result = checked
                    break
                if checked["status"] == "pass":
                    result = (_merge_verified_views(result, checked) if result is not checked
                              and result.get("status") == "pass" else checked)
                    if not needs_more(result):
                        break
                    continue
                if not eligible(checked):
                    if result.get("status") != "pass":
                        result = checked
                    break
    except Exception as exc:
        report.append(dict(source="街景补证", error=type(exc).__name__))
    if (_maps_cancelled() and result.get("status") not in ("pass", "fail")
            and not conflict_check(address, result)):
        return _maps_failure({"kind": "stopped", "retry_after_s": 0}, photos)
    if progress:
        for item in report:
            progress(f"{item['source']} 第{item.get('batch', 1)}批补证，附近 {item.get('nearby', 0)} 张，"
                     f"取图 {len(item.get('views', []))} 张，同楼匹配 {item.get('matched', 0)} 张，"
                     f"{item.get('error') or item.get('image_error') or item.get('reason') or '没有可用视角'}")
    result = dict(result)
    if primary.get("maps_access"):
        result["maps_access"] = primary["maps_access"]
    result["detail"] = dict(result.get("detail") or {},
                            street_attempts=[*(history.get("street_attempts") or []), *report][-12:],
                            examined_views=list(dict.fromkeys(exclude))[-60:])
    return result


def _assess_views(address, street_shots, photos, *, require_original, shared_gallery,
                  check_business, business_search, office_verified, progress, building_rows=None):
    if not street_shots:
        return {"status": "suspect", "screenshot": "", "extra_shots": [],
                "message": "未取得可用室外街景，可能没有覆盖、仅有室内全景或渲染未完成，已跳过识图", "detail": {},
                "photos": photos}
    street_shots = dedupe_photos(street_shots, exact_only=True)
    photos = dedupe_photos(photos or [])
    if _maps_cancelled():
        return _maps_failure({"kind": "stopped", "retry_after_s": 0}, photos)
    result = {}
    picked = []
    try:
        if progress:
            progress("街景采图完成，开始自动选图与同楼核验")
        if _maps_cancelled():
            return _maps_failure({"kind": "stopped", "retry_after_s": 0}, photos)
        if not photos and building_rows is not None:
            status, msg = "suspect", "多栋楼缺少原图，无法锁定目标门牌"
            result.update(multi_building=True, valid_views=[], best_view=0)
        elif not photos and (require_original or check_business) and not office_verified:
            status, msg = "suspect", "无可核实的挂牌原图，不能确认同楼，街景仅供人工复核"
        elif not photos:
            picked = deepseek_client.pick_best_streetviews(
                street_shots, limit=len(street_shots), address=address, details=result)
            status = "suspect"
            msg = ("无房源原图，已保存目标街景供人工复核，尚未确认同楼" if picked else
                   result.get("review_note") or "识图已完成，未选出可信的目标建筑外观，需人工复核")
            if check_business:
                number = re.match(r"^\s*(\d+)\s", address)
                visible = str(result.get("visible_number") or "").strip()
                if not number or visible != number[1]:
                    picked = []
                    status, msg = "suspect", "缺少挂牌外观图，街景未核实目标门牌，需补证"
            result.update(conclusion="suspect", valid_views=[], best_view=0)
        else:
            result = deepseek_client.compare_images(
                street_shots, photos[:3], address=address, shared_gallery=shared_gallery,
                **({"building_rows": building_rows} if building_rows is not None else {}))
            conclusion = result.get("conclusion", "suspect")
            status = {"pass": "pass", "reject": "fail"}.get(conclusion, "suspect")
            if status == "pass":
                picked = result.get("valid_views", [result.get("best_view")])
            confidence = f" (置信度 {result.get('confidence', '?')})" if status != "suspect" else ""
            msg = f"AI 判定={conclusion}{confidence} {result.get('reason', '')}"
            target = result.get("target_building")
            if isinstance(target, dict) and result.get("multi_building"):
                msg = (f"原图门牌 {target.get('number')} · {target.get('position')} · "
                       f"{target.get('plate_location')} | {msg}")
            for key, label in (("matched_features", "吻合"), ("key_differences", "差异")):
                if result.get(key):
                    msg += f" | {label}: {'; '.join(result[key])[:120]}"
            # 室内挂牌图不能比对外墙。已有独立办公用途证据时，可用街景清晰门牌补证。
            if (status == "suspect" and office_verified and result.get("listing_use") != "non_office"
                    and not result.get("source_exteriors") and not result.get("multi_building")
                    and not str(result.get("reason") or "").startswith("外观有差异，但街景未读到目标门牌")
                    and not deepseek_client._number_conflict(address, result)
                    and not result.get("source_numbers") and not _maps_cancelled()):
                alternate = {}
                # 门牌补证不能推翻前次对同一画面严重遮挡、道路或局部墙面的判断。
                checks = result.get("view_checks")
                eligible = list(enumerate(street_shots, 1))
                if isinstance(checks, list):
                    scenes, wrong_number = {}, set()
                    for item in checks:
                        if isinstance(item, dict) and type(item.get("view")) is int:
                            scenes.setdefault(item["view"], set()).add(str(item.get("scene")))
                            if deepseek_client._number_conflict(address, {
                                    "visible_number": item.get("number")}):
                                wrong_number.add(item["view"])
                    eligible = [(i, path) for i, path in eligible
                                if scenes.get(i) == {"facade"} and i not in wrong_number]
                # 先排除不可用画面再发模型，避免把遮挡图上的门牌借给另一张。
                views = deepseek_client.pick_best_streetviews(
                    [path for _, path in eligible], limit=len(eligible), address=address,
                    details=alternate) if eligible else []
                mapping = {i: old for i, (old, _) in enumerate(eligible, 1)}
                views = [mapping[i] for i in views if type(i) is int and i in mapping]
                alternate["best"] = views
                if isinstance(alternate.get("view_checks"), list):
                    alternate["view_checks"] = [dict(item, view=mapping[item["view"]])
                        for item in alternate["view_checks"] if isinstance(item, dict)
                        and type(item.get("view")) is int and item["view"] in mapping]
                if isinstance(alternate.get("business"), dict):
                    business_view = alternate["business"].get("view")
                    alternate["business"]["view"] = (mapping.get(business_view, 0)
                        if type(business_view) is int else 0)
                number = re.match(r"^\s*(\d+)\s", address)
                conflict = deepseek_client._number_conflict(address, alternate)
                result["address_verification"] = alternate
                if conflict:
                    result["visible_number"] = alternate.get("visible_number")
                    result["reason"] = conflict
                    msg = conflict
                elif views and number and str(alternate.get("visible_number") or "").strip() == number[1]:
                    comparison = result
                    result = dict(alternate, conclusion="pass", valid_views=views,
                                  best_view=views[0], verification_method="visible_address",
                                  listing_comparison=comparison)
                    picked, status = views, "pass"
                    msg = "挂牌用途为独立办公室，街景清晰门牌与已验证地址对应"
    except Exception as exc:
        status, msg = "suspect", f"DeepSeek 对比调用失败: {exc}"
    result.setdefault("conclusion", {"pass": "pass", "fail": "reject"}.get(status, "suspect"))
    if _maps_cancelled():
        return _maps_failure({"kind": "stopped", "retry_after_s": 0}, photos)
    # 展示去重不能删除已核实同楼的其他角度中的经营冲突。
    matched_views = list(picked) if status == "pass" else []
    result["matched_views"] = matched_views
    selected, review = _select_views(street_shots, picked if status == "pass" else [])
    # 固定模型编号与文件的对应关系，后续复核不靠截图顺序或文件时间猜测。
    selected_by_name = {Path(p).name: p for p in selected}
    result["view_files"] = {str(i): selected_by_name.get(
        Path(path).name.replace("_maps_review_", "_photo_sv_ok_", 1), path)
        for i, path in enumerate(street_shots, 1)}
    if photos and status == "pass":
        indices = {Path(p).name.replace("_maps_review_", "_photo_sv_ok_", 1): i
                   for i, p in enumerate(street_shots, 1)}
        if all(Path(p).name in indices for p in selected):
            kept = [indices[Path(p).name] for p in selected]
            result.update(valid_views=kept, best_view=kept[0] if kept else 0)
    if status == "pass" and not selected:
        status, msg = "suspect", "没有可保存的有效建筑视角，需人工复核"
        if photos:
            result.update(conclusion="suspect", reason=msg)
    if _maps_cancelled():
        return _maps_failure({"kind": "stopped", "retry_after_s": 0}, photos)
    business = None
    if check_business and not photos and status != "pass":
        business = {"status": "suspect", "reason": "缺少挂牌原图，不能确认同楼经营状态"}
    elif check_business and status == "pass":
        business = business_check.assess(address, result, search_enabled=business_search,
                                        office_verified=office_verified, matched_views=matched_views)
    if business:
        status = business["status"]
        msg = f"经营核查 {business['reason']} | {msg}"
    ordered = selected + review
    coverage = f"入选 {len(selected)}/{len(street_shots)} 个角度"
    return {"status": status, "screenshot": ordered[0],
            "extra_shots": ordered[1:], "message": f"{msg}（街景{coverage}）",
            "detail": result, "photos": photos or [], **({"business": business} if business else {})}
