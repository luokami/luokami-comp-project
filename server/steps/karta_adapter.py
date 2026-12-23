"""KartaView 公共照片元数据，接口见 https://kartaview.org/doc/photos 。"""
import math
import re
from urllib.parse import urlsplit


def allowed_image_url(url):
    if not isinstance(url, str) or not url.isascii() or any(c.isspace() for c in url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme == "https" and bool(re.fullmatch(
        r"cdn\.kartaview\.org|storage[0-9]+\.openstreetcam\.org", parsed.netloc.lower()))


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and not isinstance(value, bool) else None


def nearby(client, lat, lon):
    """一次匿名查附近 80 米。只用处理过的图片，不下载或重试。"""
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("invalid KartaView coordinates")
    response = client.get("https://api.kartaview.org/2.0/photo/", params={
        "lat": lat, "lng": lon, "radius": 80, "zoomLevel": 18, "join": "sequence",
        "itemsPerPage": 50,
    }, follow_redirects=False)
    response.raise_for_status()
    payload = response.json()
    if str(payload.get("status", {}).get("httpCode", 200)) != "200":
        raise ValueError("KartaView API failure")
    rows = payload["result"]["data"]
    if not isinstance(rows, list):
        raise ValueError("invalid KartaView photo list")
    photos, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        photo_id = str(row.get("id") or "")
        y, x = _number(row.get("lat")), _number(row.get("lng"))
        if (not photo_id.isdecimal() or photo_id in seen or y is None or x is None
                or abs(y) > 90 or abs(x) > 180):
            continue
        url = next((row[k] for k in ("imageProcUrl", "fileurlProc", "imageLthUrl", "fileurlLTh")
                    if allowed_image_url(row.get(k))), None)
        if not url:
            continue
        bearing = _number(row.get("heading"))
        sequence = row.get("sequence") if isinstance(row.get("sequence"), dict) else {}
        creator = (row.get("username") or sequence.get("username") or sequence.get("userName")
                   or row.get("userId") or sequence.get("userId") or "")
        photos.append(dict(id=photo_id, lat=y, lon=x, url=url,
                           heading=bearing if bearing is not None and 0 <= bearing < 360 else None,
                           captured_at=str(row.get("shotDate") or ""), creator=str(creator)))
        seen.add(photo_id)
    return photos
