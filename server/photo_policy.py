"""进入通过状态与导出共用的合格图片门槛。"""

from pathlib import Path
import re

MIN_APPROVAL_PHOTOS = 3
HIGH_CONFIDENCE = 0.95


def approval_photos(record: dict) -> list[str]:
    """按通过记录的严格标准检查本地图片，不改变记录当前的结论。"""
    from .excel_export import qualifying_photos

    candidate = dict(record, conclusion="通过")
    quality = record.get("quality") or {}
    if quality.get("shared_gallery") or quality.get("is_campus") or quality.get("building_source"):
        candidate["screenshots"] = [p for p in record.get("screenshots") or []
            if not re.fullmatch(r"r\d+_photo(?:_rendered)?\d+\.(?:png|jpe?g|webp|gif)", Path(p).name, re.I)]
    saved = quality.get("street_export")
    if isinstance(saved, dict):
        # 导出勾选只决定展示，不能替代同楼证据或覆盖反证。保留用户排除的图片。
        exclusions = {name: value for name, value in saved.items() if value is not True}
        candidate["quality"] = dict(quality, street_export=exclusions)
    return qualifying_photos(candidate)


def confident_views(detail: dict) -> set[int]:
    """仅认可已匹配且逐角度高置信的外立面。整组和经营置信度均不能替代。"""
    if (not isinstance(detail, dict) or detail.get("conclusion") != "pass"
            or detail.get("listing_use") == "non_office"):
        return set()
    matched, checks = detail.get("matched_views"), detail.get("view_checks")
    if not isinstance(matched, list) or not isinstance(checks, list):
        return set()
    picked = {v for v in matched if type(v) is int and v > 0}
    seen, high = set(), set()
    for check in checks:
        if not isinstance(check, dict):
            continue
        view, score = check.get("view"), check.get("confidence")
        if type(view) is not int or view not in picked:
            continue
        if view in seen:
            high.discard(view)
            continue
        seen.add(view)
        feature = check.get("feature")
        if (check.get("scene") == "facade" and isinstance(feature, str) and feature.strip()
                and type(score) in (float, int) and HIGH_CONFIDENCE <= score <= 1):
            high.add(view)
    return high


def high_confidence_photo(record: dict) -> str:
    """仅放宽图片数量。核对这条挂牌保存的判定、视角编号和实际可用的街景文件。"""
    from .excel_export import is_street_photo

    quality = record.get("quality")
    verification = quality.get("verification") if isinstance(quality, dict) else None
    if (not isinstance(verification, dict) or quality.get("conflicts")
            or any(not record.get(k) or verification.get(k) != record[k] for k in ("address", "listing_url"))):
        return ""
    street = verification.get("street")
    if not isinstance(street, dict) or street.get("status") != "pass":
        return ""
    detail = street.get("detail")
    high = confident_views(detail)
    if not high or not isinstance(detail.get("view_files"), dict):
        return ""
    number = re.match(r"^\s*(\d+)\s+(?![-–])", record["address"])
    expected = number[1] if number else ""
    visible = str(detail.get("visible_number") or "").strip()
    sources = detail.get("source_numbers") or []
    if ((visible and visible != expected) or not isinstance(sources, list)
            or (sources and expected not in {str(n).strip() for n in sources})):
        return ""
    files = detail["view_files"]
    shared = quality.get("shared_gallery") or quality.get("is_campus") or quality.get("building_source")
    candidates = set()
    for check in detail["view_checks"]:
        if not isinstance(check, dict) or type(check.get("view")) is not int or check["view"] not in high:
            continue
        observed = str(check.get("number") or "").strip()
        if observed and observed != expected:
            continue
        # 无挂牌外观原图或多楼共用相册时，必须有该角度自己的门牌及位置。
        refs = check.get("source")
        has_original = isinstance(refs, list) and any(type(i) is int and i > 0 for i in refs)
        if shared or not has_original:
            location = check.get("plate_location")
            if not observed or not isinstance(location, str) or not location.strip():
                continue
        path = files.get(str(check["view"]))
        if not isinstance(path, str) or not is_street_photo(Path(path).name):
            continue
        # 同一张图不能同时绑定多个角度。
        name = Path(path).name.replace("_maps_review_", "_photo_sv_ok_")
        if sum(isinstance(p, str) and Path(p).name.replace("_maps_review_", "_photo_sv_ok_") == name
               for p in files.values()) == 1:
            candidates.add(Path(path))
    if not candidates:
        return ""
    return next((path for path in approval_photos(record) if Path(path) in candidates), "")
