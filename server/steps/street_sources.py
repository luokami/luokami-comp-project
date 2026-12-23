"""只在 Google 街景不足时读取公共道路照片。坐标用于选图，不证明同楼。"""
import io
import math
import os
import re
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from PIL import Image, ImageDraw, ImageOps

from .. import config
from ..addrutil import same_building
from . import karta_adapter

_lock = threading.Lock()
_calls = deque()
_pause = {}


def token():
    value = os.getenv("MAPILLARY_ACCESS_TOKEN", "").strip()
    if value:
        return value
    try:
        return (Path(config.DATA_DIR) / "mapillary.token").read_text(encoding="utf8").strip()
    except OSError:
        return ""


def locate(client, street):
    r = client.get("https://geocoding.geo.census.gov/geocoder/locations/onelineaddress",
                   params={"address": street, "benchmark": "Public_AR_Current", "format": "json"})
    r.raise_for_status()
    matches = r.json()["result"]["addressMatches"]
    if len(matches) != 1:
        return None
    matched = re.sub(r",\s*(?=\d{5}$)", " ", matches[0]["matchedAddress"])
    if not same_building(street, matched):
        return None
    pt = matches[0]["coordinates"]
    lat, lon = float(pt["y"]), float(pt["x"])
    if abs(lat) < 85 and abs(lon) <= 180:
        return lat, lon


def mapillary(client, lat, lon):
    key = token()
    if not key:
        raise LookupError("Mapillary token")
    dy = 80 / 111320
    dx = dy / math.cos(math.radians(lat))
    r = client.get("https://graph.mapillary.com/images",
                   headers={"Authorization": "OAuth " + key}, follow_redirects=False,
                   params={"bbox": f"{lon-dx},{lat-dy},{lon+dx},{lat+dy}", "limit": 150,
                           "fields": "id,geometry,compass_angle,captured_at,thumb_2048_url,creator,camera_type"})
    r.raise_for_status()
    photos = []
    for row in r.json()["data"]:
        try:
            x, y = row["geometry"]["coordinates"]
            url = row["thumb_2048_url"]
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or not re.fullmatch(r"[a-z0-9.-]+\.fbcdn\.net", parsed.netloc)
                    or not str(row["id"]).isdecimal()):
                continue
            date = datetime.fromtimestamp(row["captured_at"] / 1000, timezone.utc).date()
            photos.append(dict(id=str(row["id"]), lat=float(y), lon=float(x), url=url,
                               heading=row.get("compass_angle"), captured_at=str(date),
                               creator=str((row.get("creator") or {}).get("username") or ""),
                               pano=row.get("camera_type") in ("spherical", "equirectangular")))
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
    return photos


def _angle(item):
    return round(item["heading"] + (item["delta"] if item.get("pano") else 0)) % 360


def _previous_views(paths):
    """同一全景的左右视角可分别核验。只读取文件名中的来源、原图号和朝向。"""
    result = {"Mapillary": set(), "KartaView": set()}
    for path in paths:
        match = re.search(r"_(\d{1,3})_(Mapillary|KartaView)-(\d+)_\d+\.jpg$", str(path))
        if match:
            angle, source, photo_id = match.groups()
            result[source].add((photo_id, int(angle)))
    return result


def ranked(rows, point, *, limit=3, excluded=()):
    from .streetview import _bearing, _metres
    choices = []
    for row in rows:
        at = (row["lat"], row["lon"])
        distance = _metres(at, point)
        angle = row.get("heading")
        if not 3 <= distance <= 80 or not isinstance(angle, (int, float)) or not 0 <= angle <= 360:
            continue
        delta = (_bearing(*at, *point) - angle + 180) % 360 - 180
        if not row.get("pano") and abs(delta) > 48:
            continue
        score = abs(distance - 25) + (0 if row.get("pano") else abs(delta) * .65)
        choices.append(dict(row, distance_m=round(distance), delta=round(delta, 1), score=score))
    choices.sort(key=lambda x: x["captured_at"], reverse=True)
    choices.sort(key=lambda x: x["score"])
    # Census 常定位在道路中心，沿道路拍摄时只看正前方会错过两侧外墙。
    # 同一全景左右分别取景，仍须由核验器逐张确认同楼，不能跨图借用门牌。
    panos = [v for v in choices if v.get("pano") and v["distance_m"] <= 35]
    selected = []
    nearest = min(panos, key=lambda v: v["distance_m"], default=None)
    if nearest:
        for angle in (-90, 90):
            side = dict(nearest, delta=angle)
            if (side.get("id"), _angle(side)) not in excluded:
                selected.append(side)
    for item in choices:
        if len(selected) >= limit:
            break
        if (item is nearest or (item.get("id"), _angle(item)) in excluded
                or (item.get("id") and any(item["id"] == v.get("id") for v in selected))):
            continue
        if all(_metres((item["lat"], item["lon"]), (v["lat"], v["lon"])) >= 9 for v in selected):
            selected.append(item)
    return selected[:limit]


def download(client, source, item, root, tag, cancelled, cache):
    from .streetview import _usable_pixels
    data = cache.get(item["id"])
    if data is None:
        data = bytearray()
        with client.stream("GET", item["url"], follow_redirects=False) as r:
            r.raise_for_status()
            for chunk in r.iter_bytes(65536):
                if cancelled() or len(data) + len(chunk) > 10_000_000:
                    return None
                data.extend(chunk)
        if item.get("pano"):
            cache[item["id"]] = data
    with Image.open(io.BytesIO(data)) as original:
        if original.width * original.height > 24000000 or min(original.size) < 300:
            return None
        im = ImageOps.exif_transpose(original).convert("RGB")
    im.thumbnail((1800, 1200))
    if item.get("pano"):
        # 等距柱状全景按朝向环绕截取目标方向的 130 度，避免对街画面占据主体。
        w, h = im.size
        if not 1.9 < w / h < 2.1:
            return None
        centre = round(w * (0.5 + item["delta"] / 360)) % w
        strip = Image.new("RGB", (w * 2, h))
        strip.paste(im)
        strip.paste(im, (w, 0))
        left = (centre - round(w * 65 / 360)) % w
        im = strip.crop((left, h // 5, left + round(w * 130 / 360), h * 4 // 5))
    if not _usable_pixels(im):
        return None
    angle = _angle(item)
    path = root / (f"{tag}_maps_review_{item['lat']:.6f}_{item['lon']:.6f}_{angle}_"
                   f"{source}-{item['id']}_{uuid.uuid4().int}.jpg")
    im.save(path, quality=94)
    return str(path)


def credit(shots, entry):
    """选图和核验结束后添加署名，避免把图片 ID 或日期读成门牌。"""
    for name, item in zip(shots, entry["views"]):
        path = Path(name)
        if not path.exists():
            path = path.with_name(path.name.replace("_maps_review_", "_photo_sv_ok_", 1))
        if not path.is_file():
            continue
        source = entry["source"]
        link = ("mapillary.com/app/?pKey=" if source == "Mapillary" else "kartaview.org photo ") + item["id"]
        author = " ".join(item["creator"].split())[:40]
        caption = f"{source} / {author} / {item['captured_at'][:10]} / CC BY-SA"
        with Image.open(path) as im:
            out = Image.new("RGB", (im.width, im.height + 38))
            out.paste(im)
        ImageDraw.Draw(out).multiline_text((3, out.height - 36), caption + "\n" + link, fill="white")
        out.save(path, quality=94)


def reserve(source):
    with _lock:
        now = time.monotonic()
        if _pause.get(source, 0) > now:
            return False
        if source == "KartaView":
            while _calls and _calls[0] <= now - 3600:
                _calls.popleft()
            if len(_calls) >= 90:
                return False
            _calls.append(now)
        return True


def batches(address, tag, cancelled, report, root=None, *, exclude=()):
    """每个来源只查一次附近元数据。调用方需要更多视角时才下载下一批。"""
    from .streetview import _strip_unit
    root = Path(root or config.SHOTS_DIR)
    if not re.fullmatch(r"[\w.-]+", tag) or cancelled():
        return
    previous = _previous_views(exclude)
    with httpx.Client(trust_env=False, timeout=12, follow_redirects=False) as client:
        try:
            point = locate(client, _strip_unit(address))
        except Exception as exc:
            report.append(dict(source="Census", error=type(exc).__name__))
            return
        if not point:
            report.append(dict(source="Census", error="无唯一同址坐标"))
            return
        for source, lookup in (("Mapillary", mapillary), ("KartaView", karta_adapter.nearby)):
            if cancelled():
                return
            entry = dict(source=source, batch=1, views=[])
            report.append(entry)
            if not reserve(source):
                entry["error"] = "冷却或小时限额"
                continue
            try:
                rows = lookup(client, *point)
                choices = ranked(rows, point, limit=6 if source == "Mapillary" else 3,
                                 excluded=previous[source])
                entry.update(nearby=len(rows), candidates=0)
                for start in range(0, len(choices), 3):
                    if cancelled():
                        return
                    batch = choices[start:start+3]
                    if start:
                        entry = dict(source=source, batch=2, nearby=len(rows), views=[])
                        report.append(entry)
                        if not reserve(source):
                            entry["error"] = "冷却或小时限额"
                            break
                    paths, cache = [], {}
                    entry["candidates"] = len(batch)
                    for item in batch:
                        if cancelled():
                            return
                        try:
                            path = download(client, source, item, root, tag, cancelled, cache)
                        except httpx.HTTPStatusError as exc:
                            code = entry["image_error"] = exc.response.status_code
                            if code in (401, 403, 429):
                                entry["error"] = f"HTTP {code}"
                                with _lock:
                                    _pause[source] = time.monotonic() + 3600
                                break
                            continue
                        except Exception as exc:
                            entry["image_error"] = type(exc).__name__
                            continue
                        if path:
                            paths.append(path)
                            view = {k: item[k] for k in ("id", "creator", "captured_at", "distance_m", "delta")}
                            entry["views"].append(dict(view, angle=_angle(item)))
                    cache.clear()
                    if cancelled():
                        return
                    if paths:
                        yield source, paths
                    if entry.get("error"):
                        break
            except httpx.HTTPStatusError as exc:
                code = exc.response.status_code
                entry["error"] = f"HTTP {code}"
                if code in (401, 403, 429):
                    with _lock:
                        _pause[source] = time.monotonic() + 3600
            except Exception as exc:
                entry["error"] = type(exc).__name__
