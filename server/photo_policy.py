"""进入通过状态与导出共用的合格图片门槛。"""

MIN_APPROVAL_PHOTOS = 3


def approval_photos(record: dict) -> list[str]:
    """按通过记录的严格标准检查本地图片，不改变记录当前的结论。"""
    from .excel_export import qualifying_photos

    candidate = dict(record, conclusion="通过")
    quality = record.get("quality") or {}
    if quality.get("shared_gallery") or quality.get("is_campus") or quality.get("building_source"):
        from pathlib import Path
        import re
        candidate["screenshots"] = [p for p in record.get("screenshots") or []
            if not re.fullmatch(r"r\d+_photo(?:_rendered)?\d+\.(?:png|jpe?g|webp|gif)", Path(p).name, re.I)]
    saved = quality.get("street_export")
    if isinstance(saved, dict):
        # 导出勾选只决定展示，不能替代同楼证据或覆盖反证。保留用户排除的图片。
        exclusions = {name: value for name, value in saved.items() if value is not True}
        candidate["quality"] = dict(quality, street_export=exclusions)
    return qualifying_photos(candidate)
