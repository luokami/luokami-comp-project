"""步骤3：Google Maps 街景 + DeepSeek 视觉模型对比建筑外观（全自动）。"""
import hashlib
import json
import math
import os
import re
import threading
import time
from pathlib import Path

import httpx

from .. import config, deepseek_client, proxy_runtime
from ..browser import goto_retry as _goto_retry, new_page, read_with_recovery, safe_close, shot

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
    return re.sub(r"\b(suite|ste|room|rm|unit|#)\s*\w+", " ", address, flags=re.I).strip(" ,")


def _save_photo(body: bytes, tag: str, idx: int) -> str | None:
    """按魔数落盘：扩展名跟着真实格式走，SVG/HTML/错误页直接丢弃。
    以前一律写 .jpg，于是把站点占位 SVG 存成 jpg，DeepSeek 收到
    data:image/jpeg,<svg> 就返回 400 unsupported image（实测）。
    另外按内容哈希挡掉站点通用占位图，别让它混进 AI 预筛/外观对比。"""
    mime = deepseek_client.image_mime(body)
    ext = {"image/jpeg": "jpg", "image/png": "png",
           "image/webp": "webp", "image/gif": "gif"}.get(mime)
    if not ext:
        return None
    if _is_shared_photo(body, tag):
        return None
    p = Path(config.SHOTS_DIR) / f"{tag}_photo{idx}.{ext}"
    p.write_bytes(body)
    return str(p)


def _is_loopnet(url: str) -> bool:
    return "loopnet.com" in (url or "").lower()


def _listing_origin(url: str) -> str:
    m = re.match(r"^(https?://[^/]+)", url or "", re.I)
    return (m.group(1) + "/") if m else "https://www.loopnet.com/"


def _grab_listing_photos(listing_url: str, tag: str, limit: int = 3) -> list[str]:
    """从房源详情页抓外观照片（下载原图，非截图）。支持 LoopNet / Crexi。

    主路径：用浏览器上下文的 request API 下载原图字节——与页面共享 Cookie、
    自动带 UA，可显式补 Referer，且不受页面 CORS 限制（之前浏览器内 fetch
    和 httpx 直下都会 403/被 CORS 挡）。拿到的是 CDN 原图，比元素截图清晰。
    360 全景/虚拟看房图优先（URL 含 360/tour/panorama 的排前面）。
    兜底：元素截图（截渲染像素，一定能成）。
    """
    if not listing_url:
        return []
    # CBRE 写死不抓（2026-12-01 用户指定）：详情页图片抓取不稳定
    # （mediaassets.cbre.com 跨源限制），CBRE 记录一律用 Google 街景当主图
    if "cbre.com" in (listing_url or "").lower():
        return []
    loopnet = _is_loopnet(listing_url)
    # 图片筛选：LoopNet 只认 CDN 路径 /i1//i2//i3/；其他站（Crexi）按「大图 + 排除图标」筛
    if loopnet:
        pick_js = ("(s.includes('loopnet.com') && (s.includes('/i2/') || s.includes('/i3/')"
                   " || s.includes('/i1/')))")
    else:
        pick_js = (r"(!/logo|icon|sprite|avatar|placeholder|favicon/i.test(s) && s.startsWith('http'))")
    paths: list[str] = []
    page = new_page()
    try:
        _goto_retry(page, listing_url, timeout=45000, wait=5000)
        # 滚动触发懒加载
        page.mouse.wheel(0, 1200)
        page.wait_for_timeout(2500)
        srcs = page.evaluate(
            f"""() => {{
                const urls = [];
                const og = document.querySelector("meta[property='og:image']");
                if (og && og.content) urls.push(og.content);
                for (const img of document.querySelectorAll('img')) {{
                    const s = img.currentSrc || img.src || '';
                    if ({pick_js} && img.naturalWidth > 400) urls.push(s);
                    if (urls.length >= 12) break;
                }}
                return [...new Set(urls)];
            }}"""
        )
        # 360 全景 / 虚拟看房图优先下载
        prio = [s for s in (srcs or [])
                if any(k in s.lower() for k in ("360", "tour", "panorama", "virtual"))]
        normal = [s for s in (srcs or []) if s not in prio]
        for i, src in enumerate(prio + normal):
            if len(paths) >= limit:
                break
            try:
                resp = page.context.request.get(
                    src, headers={"Referer": _listing_origin(listing_url)}, timeout=20000)
                if resp.status != 200:
                    continue
                body = resp.body()
                if len(body) < 8000:  # 太小的是占位图
                    continue
                p = _save_photo(body, tag, len(paths))
                if not p:
                    continue
                paths.append(p)
            except Exception:
                continue
    except Exception:
        pass
    finally:
        safe_close(page)

    # 兜底：元素截图（CDP 页面渲染像素，绕过一切下载校验）
    if not paths:
        page = new_page()
        try:
            _goto_retry(page, listing_url, timeout=45000, wait=5000)
            page.mouse.wheel(0, 1200)
            page.wait_for_timeout(2500)
            imgs = page.locator(
                "img[src*='loopnet.com'][src*='/i2/'], img[src*='loopnet.com'][src*='/i1/']"
                if loopnet else "img[src^='http']"
            )
            n = min(imgs.count(), limit + 6)
            for i in range(n):
                try:
                    img = imgs.nth(i)
                    box = img.bounding_box()
                    if not box or box["width"] < 300:
                        continue
                    if not img.is_visible():
                        img.scroll_into_view_if_needed()
                        page.wait_for_timeout(800)
                    p = Path(config.SHOTS_DIR) / f"{tag}_photo_capture{i}.png"
                    img.screenshot(path=str(p), timeout=15000)
                    if p.exists() and p.stat().st_size > 8000:
                        if _is_shared_photo(p.read_bytes(), tag):   # 占位图，删掉不留档
                            p.unlink(missing_ok=True)
                            continue
                        paths.append(str(p))
                    if len(paths) >= limit:
                        break
                except Exception:
                    continue
        except Exception:
            pass
        finally:
            safe_close(page)
    return paths


def download_photo_urls(urls: list, tag: str, referer: str = "", limit: int = 3) -> list[str]:
    """下载已知图片 URL（详情页已解析出来），不再导航整页。

    用浏览器上下文的 request API：共享 Cookie/UA、可补 Referer，
    与 _grab_listing_photos 同一套下载方式，只是省掉第二次打开详情页。
    360 全景/虚拟看房图优先（与 _grab_listing_photos 一致）。"""
    if not urls:
        return []
    prio = [u for u in urls if any(k in u.lower() for k in ("360", "tour", "panorama", "virtual"))]
    ordered = prio + [u for u in urls if u not in prio]
    paths: list[str] = []
    page = new_page()
    try:
        for src in ordered:
            if len(paths) >= limit:
                break
            try:
                resp = page.context.request.get(
                    src, headers={"Referer": referer or _listing_origin(src)}, timeout=20000)
                if resp.status != 200:
                    continue
                body = resp.body()
                if len(body) < 8000:      # 太小的是占位图
                    continue
                p = _save_photo(body, tag, len(paths))
                if not p:
                    continue
                paths.append(p)
            except Exception:
                continue
    finally:
        safe_close(page)
    return paths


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


def _usable_street_image(path: str) -> bool:
    """过滤 Google 街景尚未渲染完成时的黑屏、**白屏**和纯色空图。

    旧判定只看均值和亮点比例：WebGL 没画出来时 Chrome 截到纯白
    (mean=255, stddev=0) 也会通过，最后导出白图当房源照片。
    正常街景灰度标准差约 50，白屏/黑屏为 0，这里要求 > 12 且均值不顶格。"""
    try:
        from PIL import Image, ImageStat
        img = Image.open(path).convert("L")
        small = img.resize((64, 64))
        stat = ImageStat.Stat(small)
        mean, stddev = stat.mean[0], stat.stddev[0]
        bright = sum(1 for px in small.getdata() if px > 18) / 4096
        return 12 < mean < 245 and stddev > 12 and bright > 0.08
    except Exception:
        return False


def _crop_clean(path: str) -> str:
    """裁掉街景 UI，并自动把裁切框对准建筑带（不是固定 y 范围）。

    旧框 y:90-760 把下半屏整条马路都裁进去，导出图主体变成天空+马路+电线杆。
    建筑立面在图像里垂直边缘最密集：按行统计 x:450-1400 的横向灰度差，
    取 420px 窗口内边缘能量最大的一段作为建筑带，自动避开上方天空和下方路面。"""
    try:
        import numpy as np
        from PIL import Image

        img = Image.open(path)
        w, h = img.size
        sx, sy = w / 1440.0, h / 900.0
        x0, x1 = int(450 * sx), int(1400 * sx)
        win = int(420 * sy)
        if x1 <= x0 or win >= h - 80:
            return path
        gray = np.asarray(img.convert("L").crop((x0, 0, x1, h)), dtype=np.float32)
        energy = np.abs(np.diff(gray, axis=1)).mean(axis=1)
        sums = np.convolve(energy, np.ones(win), mode="valid")
        ys = np.arange(len(sums))
        lo, hi = int(60 * sy), h - win - int(60 * sy)
        ok = (ys >= lo) & (ys <= hi)
        if not ok.any():
            return path
        y0 = int(ys[ok][np.argmax(sums[ok])])
        img.crop((x0, y0, x1, y0 + win)).save(path)
    except Exception:
        pass
    return path


def _img_diff(a: str, b: str) -> float:
    """两张截图的平均灰度差（0-255），用于判断朝向不同的两张街景是否拍到同一画面。"""
    try:
        from PIL import Image, ImageChops

        ia = Image.open(a).convert("L")
        ib = Image.open(b).convert("L")
        if ia.size != ib.size:
            ib = ib.resize(ia.size)
        hist = ImageChops.difference(ia, ib).histogram()
        total = sum(i * v for i, v in enumerate(hist))
        return total / (ia.size[0] * ia.size[1])
    except Exception:
        return 255.0


def _activate_panorama(page) -> None:
    """等待街景画布完成绘制并点击激活，禁止在未渲染时截图。"""
    try:
        canvas = page.locator("#widget-scene-canvas").first
        if canvas.count():
            canvas.click(timeout=6000)
        # Google 街景使用 WebGL 画布，等待画布尺寸和像素稳定后再截图。
        page.wait_for_function("""() => {
            const c = document.querySelector('#widget-scene-canvas');
            return c && c.width > 300 && c.height > 200;
        }""", timeout=15000)
        page.wait_for_timeout(2500)
    except Exception:
        page.wait_for_timeout(2500)


_GOOGLE_LOCK = threading.Lock()
_GOOGLE_LAST = 0.0
_GOOGLE_MIN_GAP = 1.5      # 秒；6 工人同时打 Google 容易触发 recaptcha，做全局平滑


def _google_throttle() -> None:
    """所有工人共用的 Google Maps 请求最小间隔（不持锁 sleep，避免排队堵死）。"""
    global _GOOGLE_LAST
    with _GOOGLE_LOCK:
        last = _GOOGLE_LAST
    wait = _GOOGLE_MIN_GAP - (time.time() - last)
    if wait > 0:
        time.sleep(wait)
    with _GOOGLE_LOCK:
        _GOOGLE_LAST = time.time()


def _google_blocked(page) -> bool:
    """Google 反爬验证页：检测到就立刻放弃本次街景，不再空等/重试。

    实测出口 IP 被限流时 Google 返回近乎纯白的 reCAPTCHA 页
    ('I'm not a robot' / 'unusual traffic')，旧逻辑只判黑屏，会把它
    当有效图或连等 3s+6s 重试，单条步骤3白耗几十秒还导出白图。"""
    try:
        text = (page.evaluate("() => document.body.innerText || ''") or "").lower()
    except Exception:
        return False
    return any(w in text for w in (
        "i'm not a robot", "unusual traffic", "recaptcha",
        "our systems have detected unusual traffic",
    ))


def _bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """从街景拍摄点 (lat1,lon1) 指向房源坐标 (lat2,lon2) 的方位角（0=北，顺时针）。"""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def _building_heading(page, coords) -> float | None:
    """问 Google Maps 页面自己的 StreetViewService：最近的拍摄点在哪。

    拿到拍摄点坐标后，用房源坐标算方位角，直接一次导航正对建筑；
    不用四朝向乱碰，也不用额外 AI 挑图（那次 DeepSeek 调用要几十秒）。
    任何异常都返回 None，调用方回退到 0/180 两朝向。"""
    try:
        lat, lon = float(coords[0]), float(coords[1])
        pano = page.evaluate("""([lat, lon]) => new Promise(resolve => {
            try {
                const svc = new google.maps.StreetViewService();
                svc.getPanorama({location: new google.maps.LatLng(lat, lon), radius: 120},
                    data => {
                        const ll = data && data.location && data.location.latLng;
                        resolve(ll ? [ll.lat(), ll.lng()] : null);
                    });
            } catch (e) { resolve(null); }
            setTimeout(() => resolve(null), 8000);
        })""", [lat, lon])
        if pano and len(pano) == 2:
            return _bearing(float(pano[0]), float(pano[1]), lat, lon)
    except Exception:
        pass
    return None


_HEADINGS = (0, 180)      #  fallback directions when Google pano metadata unavailable


def _capture_street_views(page, coords, tag: str, max_views: int = 2) -> list:
    """最多两次导航：先开 0° 让页面加载 google.maps，用它自己的
    StreetViewService 查最近拍摄点，算出正对房源的方位角，第二次直接转过去；
    查不到时第二次用 180° 兜底。裁切仍按垂直边缘能量对准建筑带。

    2026-12-14 提速：四朝向全采 + DeepSeek 二次挑图让单条步骤3涨到
    117~147 秒（用户截图实证）。现在砍掉额外 AI 调用，最多两次导航，
    展示图优先用正对建筑的视角。"""
    lat, lon = coords
    headings = [0]
    target = None
    candidates = []          # [(heading, path), ...]
    for heading in headings:
        _google_throttle()
        url = (f"https://www.google.com/maps/@?layer=c&cbll={lat},{lon}"
               f"&cbp=12,{heading},0,0,0")
        try:
            _goto_retry(page, url, timeout=45000, wait=8000)
            if _google_blocked(page):
                print("[Google Maps] 出口 IP 触发 reCAPTCHA，跳过本次街景（不空等重试）", flush=True)
                break
            _activate_panorama(page)
            if heading == 0:
                # 页面已经加载了 google.maps：问它最近街景拍摄点在哪，
                # 算出正对房源的方位角，第二次导航直接转过去（不再瞎碰四朝向、
                # 也不再额外调用 DeepSeek 挑图）。失败则退回相反方向兜底。
                target = _building_heading(page, coords)
                headings.append(round(target) % 360 if target is not None else 180)
        except Exception:
            continue
        s = shot(page, f"{tag}_maps") or ""
        if not s:
            continue
        if _google_blocked(page):
            print("[Google Maps] 截图时为 reCAPTCHA 页，跳过本次街景", flush=True)
            break
        if not _usable_street_image(s):
            # Google 全景画布可能尚未完成绘制（慢代理下瓦片加载要更久），
            # 分两轮等待重拍，黑屏/白屏不送给 AI。
            ok, blocked = False, False
            for extra in (3000, 6000):
                page.wait_for_timeout(extra)
                retry = shot(page, f"{tag}_maps_retry") or ""
                if retry and _google_blocked(page):
                    print("[Google Maps] 重试时为 reCAPTCHA 页，停止重试", flush=True)
                    blocked = True
                    break
                if retry and _usable_street_image(retry):
                    s = retry
                    ok = True
                    break
            if blocked:
                break
            if not ok:
                continue
        s = _crop_clean(s)
        if not _usable_street_image(s):
            continue
        # 去重：与已有视角几乎同画面则跳过
        if any(_img_diff(s, t) < 8.0 for _, t in candidates):
            try:
                from pathlib import Path
                Path(s).unlink(missing_ok=True)
            except Exception:
                pass
            continue
        candidates.append((heading, s))

    if not candidates:
        return []
    if target is not None:
        # 正对建筑的视角排第一：check_street_view 用第一张当展示图
        candidates.sort(key=lambda item: 0 if abs(((item[0] - target + 180) % 360) - 180) < 15 else 1)
    return [p for _, p in candidates[:max_views]]


# 对外别名：pipeline 在预筛阶段先抓照片，步骤3 直接复用（免重复开详情页）
grab_listing_photos = _grab_listing_photos


def grab_streetview_as_photo(address: str, tag: str) -> list:
    """为没有房源照片的记录生成展示图：Google 街景正对建筑一张，
    裁掉 UI 后按 `_photo` 命名落盘（展示通道按文件名归类，自动进
    Excel「房源照片」列与记录页缩略图）。

    用户要求（2026-11-30）：CBRE 等源抓不到数据源原图时，展示图用
    Google Maps 街景，不能留空。仅作展示，不参与 AI 外观比对。"""
    from pathlib import Path as _Path
    q = _strip_unit(address)
    coords = _geocode(q)
    if not coords:
        return []
    page = new_page()
    try:
        shots = _capture_street_views(page, coords, tag, max_views=1)
    except Exception:
        shots = []
    finally:
        safe_close(page)
    out = []
    for i, s in enumerate(shots):
        if not s or not os.path.exists(s):
            continue
        suffix = _Path(s).suffix or ".png"
        p = _Path(config.SHOTS_DIR) / f"{tag}_photo_sv{i}{suffix}"
        try:
            _Path(s).rename(p)
            out.append(str(p))
        except Exception:
            out.append(s)
    return out


def _read_maps(address, tag, photos):
    q = _strip_unit(address)
    page = new_page()
    street_shots = []
    try:
        coords = _geocode(q)
        if coords:
            street_shots = _capture_street_views(page, coords, tag)
        if not street_shots:
            # 坐标直开失败兜底：普通搜索 + 点击街景按钮
            maps_url = f"https://www.google.com/maps/search/?api=1&query={q.replace(' ', '+')}"
            _goto_retry(page, maps_url, timeout=45000, wait=6000)
            try:
                sv = page.locator("button[aria-label*='Street View'], button[aria-label*='街景'],"
                                  " a[aria-label*='Street View']").first
                if sv.count():
                    sv.click(timeout=5000)
                    page.wait_for_timeout(4000)
                    s = shot(page, f"{tag}_streetview") or ""
                    if s and _usable_street_image(s):
                        cleaned = _crop_clean(s)
                        if _usable_street_image(cleaned):
                            street_shots = [cleaned]
            except Exception:
                pass
    except Exception as e:
        try:
            err_shot = shot(page, f"{tag}_maps_error") or ""
        except Exception:
            err_shot = ""
        return {"status": "suspect", "screenshot": err_shot, "extra_shots": [],
                "message": f"Google Maps 访问失败: {e}", "detail": {}, "photos": photos}
    finally:
        safe_close(page)
    return street_shots


def check_street_view(address: str, listing_url: str = "", tag: str = "maps",
                      photos: list = None) -> dict:
    """网络重读只包裹图片采集，避免重复提交后续 AI 对比。"""
    street_shots = read_with_recovery(lambda: _read_maps(address, tag, photos))
    if isinstance(street_shots, dict):
        return street_shots

    # 抓房源照片（全自动对比的输入之一），沿用记录级 tag 保证文件名唯一；
    # pipeline 预筛已抓过则直接复用；预筛没抓到（cityfeet 等源常空）时这里补抓，
    # 并随结果返回给 pipeline 挂进记录（用户要求：展示一律用数据源房源照片）
    if not photos and listing_url:
        photos = read_with_recovery(lambda: _grab_listing_photos(listing_url, tag))
    if not street_shots:
        return {"status": "suspect", "screenshot": "", "extra_shots": [],
                "message": "街景未完成渲染或截图全黑，已跳过本次外观判定", "detail": {},
                "photos": photos}
    if not photos:
        # 全自动模式：无照片可比对时跳过外观环节（街景图已留档），不卡流程。
        # 但展示图不能没有（用户要求：CBRE 等抓不到数据源原图的记录，
        # 用 Google 街景充当展示照片）——已有街景图改名成 _photo 挂展示通道。
        display = []
        for i, s in enumerate(street_shots[:1]):
            if s and os.path.exists(s):
                from pathlib import Path as _Path
                suffix = _Path(s).suffix or ".png"
                p = _Path(config.SHOTS_DIR) / f"{tag}_photo_sv{i}{suffix}"
                try:
                    _Path(s).rename(p)
                    display.append(str(p))
                except Exception:
                    display.append(s)
        return {"status": "pass", "screenshot": street_shots[0],
                "extra_shots": street_shots[1:],
                "message": "未抓到房源照片，跳过外观比对（街景图已留档可追溯）", "detail": {},
                "photos": display}

    try:
        result = deepseek_client.compare_images(street_shots, photos[:3])
    except Exception as e:
        return {"status": "suspect", "screenshot": street_shots[0],
                "extra_shots": street_shots[1:],
                "message": f"DeepSeek 对比调用失败: {e}", "detail": {}}

    conclusion = result.get("conclusion", "suspect")
    status = {"pass": "pass", "reject": "fail"}.get(conclusion, "suspect")
    reason = result.get("reason", "")
    matched = "; ".join(result.get("matched_features", []) or [])
    diffs = "; ".join(result.get("key_differences", []) or [])
    msg = (f"AI 判定={conclusion} (置信度 {result.get('confidence', '?')}, "
           f"街景 {len(street_shots)} 个视角) {reason}")
    if matched:
        msg += f" | 吻合: {matched[:120]}"
    if diffs:
        msg += f" | 差异: {diffs[:120]}"
    # 街景图无条件转正为展示图（2026-12-01 用户要求：一直存档就能直接用，
    # 不必区分有无数据源照片——有原图时街景图作为第二张并排展示）
    display = []
    for i, s in enumerate(street_shots[:1]):
        if s and os.path.exists(s):
            from pathlib import Path as _Path
            suffix = _Path(s).suffix or ".png"
            p = _Path(config.SHOTS_DIR) / f"{tag}_photo_sv{i}{suffix}"
            try:
                _Path(s).rename(p)
                display.append(str(p))
            except Exception:
                display.append(s)
    return {"status": status, "screenshot": street_shots[0],
            "extra_shots": street_shots[1:], "message": msg, "detail": result,
            "photos": list(photos or []) + display}
