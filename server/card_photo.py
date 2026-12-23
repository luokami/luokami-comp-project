"""列表只裁已加载的单张挂牌图，最终核对挂牌和地址后才写入房源目录。"""
from collections import Counter
from io import BytesIO
import re
from urllib.parse import urlsplit

from .addrutil import same_building, unit_key
from .feed_sites import source_of_url


_LIMIT = 400_000
_MULTIPLE = re.compile(r"^\s*\d+\s*(?:[-–&/,]|and\b)\s*\d+", re.I)


def unique_urls(cards):
    from .steps.listing_photo_capture import _asset_key
    assets = {c["url"]: _asset_key(c["photo"]["src"]) for c in cards if c.get("photo")}
    counts = Counter(assets.values())
    return {url for url, key in assets.items() if key and counts[key] == 1}


def _eligible(candidate, url, address):
    from .steps.listing_photo_capture import _DETAILS
    source = source_of_url(url)
    if (not source or source not in _DETAILS or candidate.get("source") not in (None, "", source)
            or candidate.get("listing_url") != url or not address or _MULTIPLE.match(address)
            or any(candidate.get(k) for k in ("shared_gallery", "is_campus", "blocked", "identity_conflict",
                                              "unverified_address", "requires_verification", "auth_required"))):
        return False
    parsed = urlsplit(url)
    return (parsed.scheme == "https" and not parsed.query and not parsed.fragment
            and re.search(_DETAILS[source], parsed.path, re.I))


def crop_photo(candidate, item, screen, scale):
    """只传递裁图和挂牌身份，图片源链接可能带临时凭证，不跨阶段传递。"""
    url, address = item["url"], candidate.get("address")
    if not _eligible(candidate, url, address):
        return
    photo = item["photo"]
    if source_of_url(url) == "cbre":
        # 与 CBRE 详情图库一样，要求 fileassets 目录精确命中挂牌 ID。
        asset = urlsplit(photo["src"])
        ident = re.search(r"/details/([\w-]+)/", url, re.I)[1]
        if (asset.scheme != "https" or asset.netloc.lower() not in {"www.cbre.com", "cbre.com", "mediaassets.cbre.com"}
                or f"/fileassets/{ident}/".lower() not in asset.path.lower()):
            return
    l, t, r, b = item["rect"]
    x, y, right, bottom = photo["rect"]
    if not (l <= x < right <= r and t <= y < bottom <= b):
        return
    box = tuple(round(v * scale) for v in photo["rect"])
    if box[2] - box[0] < 320 or box[3] - box[1] < 150:
        return
    crop = screen.crop(box).convert("RGB")
    crop.thumbnail((1280, 960))
    buf = BytesIO()
    crop.save(buf, format="JPEG", quality=92)
    if buf.tell() <= _LIMIT:
        return dict(url=url, address=address, image=buf.getvalue())


def save(candidate, address, record_id):
    """使用现有截图质量、跨挂牌占位图和文件名规则，不把列表整卡当房源照片。"""
    from . import browser
    from .steps import streetview
    card = candidate.pop("_listing_card_photo", None)
    if not isinstance(card, dict) or not isinstance(record_id, int) or record_id <= 0:
        return None
    original, image = card.get("address", ""), card.get("image")
    if (not isinstance(image, bytes) or not 0 < len(image) <= _LIMIT
            or not _eligible(candidate, card.get("url"), original)
            or not same_building(original, address)
            or (unit_key(original) and unit_key(original) != unit_key(address))
            or browser.stop_requested()):
        return None
    try:
        return streetview._save_photo(image, f"r{record_id}", 0, rendered=True)
    except (OSError, ValueError):
        return None
