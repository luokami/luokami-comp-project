"""按当前记录的挂牌身份，从未过期的本地详情及图片缓存恢复来源图，全程不联网。"""
from pathlib import Path

from . import config, loaded_photos, request_log
from .addrutil import same_building, unit_key
from .feed_sites import source_of_url
from .photo_quality import dedupe_photos
from .source_sync import SourceSync


def urls(row, check_info=None):
    root = Path(config.DATA_DIR)
    db = root / "source_sync.sqlite3"
    listing = row.get("listing_url") or ""
    source = source_of_url(listing)
    quality = row.get("quality") or {}
    address = row.get("address") or ""
    if (not source or source != row.get("source") or not address
            or type(row.get("id")) is not int or row["id"] < 1
            or not isinstance(quality, dict)
            or any(quality.get(k) for k in ("shared_gallery", "building_source", "is_campus", "conflicts"))
            or str(config.DB_PATH) == ":memory:" or Path(config.DB_PATH).parent != root
            or not db.is_file() or not (root / "listing_images.sqlite3").is_file()):
        return []
    info = SourceSync(db).get(source, listing)
    if (not info or info.get("shared_gallery") or info.get("is_campus")
            or not same_building(address, info["address"])
            or (unit_key(address) and unit_key(info["address"]) and unit_key(address) != unit_key(info["address"]))):
        return []
    if check_info is not None and not check_info(info):
        return []
    return list(dict.fromkeys(info.get("photo_urls") or []))[:9]


def cached_photos(row, limit=3, *, check_info=None):
    """只返回本条记录尚未保存的合格图片。原始响应排在可见元素截图前。"""
    from .excel_export import _ORIGINAL, qualifying_photos
    from .steps import streetview

    assets = urls(row, check_info) if limit > 0 else []
    if not assets:
        return []
    existing = qualifying_photos(row)
    originals = [p for p in existing if _ORIGINAL.fullmatch(Path(p).name)]
    additions = []
    listing, rid = row["listing_url"], row["id"]
    for rendered, read in ((False, loaded_photos.get), (True, loaded_photos.get_rendered)):
        for index, asset in enumerate(assets):
            if len(additions) >= limit or streetview.stop_requested():
                return additions
            body = read(listing, asset)
            if not body:
                continue
            try:
                path = streetview._save_photo(body, f"r{rid}", index, rendered=rendered)
                if not path:
                    continue
                if (len(dedupe_photos([*originals, *additions, path])) <= len(originals) + len(additions)
                        or len(dedupe_photos([*existing, *additions, path], exact_only=True))
                        <= len(existing) + len(additions)):
                    # _save_photo 独占创建了本次副本，不能删除记录原来引用的文件。
                    Path(path).unlink(missing_ok=True)
                    continue
            except (OSError, ValueError):
                continue
            additions.append(path)
            request_log.record_event(stage="photo_cache", url=asset, source=row["source"], record_id=rid,
                                     image_index=index, attempt=0, cache_hit=True, bytes=len(body),
                                     origin_original=int(not rendered), origin_rendered=int(rendered))
    return additions
