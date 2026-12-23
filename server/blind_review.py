"""按需复核历史待人工图片，不修改记录、选图或采集判定。"""
import re
import threading
from pathlib import Path

from fastapi import APIRouter, HTTPException

from . import config, deepseek_client, excel_export, store, task_start_guard
from .photo_quality import dedupe_photos
from .pipeline import _street_conflict
from .steps import business_check

router = APIRouter()
_busy = threading.Lock()


def _compare(row, views, photos):
    address, quality = row["address"], row["quality"]
    rounds = []
    common = set(views)
    for blind, ordered in ((False, views), (True, views[::-1])):
        result = deepseek_client.compare_images(
            ordered, photos, address=address, blind=blind,
            shared_gallery=bool(quality.get("shared_gallery")))
        conflict = _street_conflict(address, {"detail": result})
        business = business_check.assess(
            address, result, search_enabled=False,
            office_verified=business_check.office_listing_verified(quality))
        selected = [ordered[i - 1] for i in result.get("valid_views", [])
                    if type(i) is int and 1 <= i <= len(ordered)]
        if result.get("conclusion") != "pass" or conflict or business["status"] != "pass":
            selected = []
        common.intersection_update(selected)
        rounds.append({"reason": conflict or result.get("reason") or "证据不足",
                       "business": business.get("reason", ""),
                       "views": [views.index(p) + 1 for p in selected]})
    return {"rounds": rounds, "common": [Path(p).name for p in views if p in common],
            "order": [Path(p).name for p in views]}


@router.post("/api/records/{record_id}/blind-review")
def review(record_id: int, body: dict):
    with task_start_guard.start_lock:
        if task_start_guard.legacy_running():
            raise HTTPException(409, "历史专项复核正在运行，请结束后再复核图片")
        if not _busy.acquire(blocking=False):
            raise HTTPException(409, "已有盲测进行中，请稍后再试")
    try:
        row = store.get_record(record_id)
        if not row or row["conclusion"] != "待人工" or any(
                row[k] != body.get(k) for k in ("created_at", "address", "listing_url", "screenshots")):
            raise HTTPException(409, "待人工记录已变化，请刷新")
        if row["quality"].get("evidence_address", row["address"]) != row["address"]:
            raise HTTPException(409, "原截图地址与当前地址不一致")
        root = Path(config.SHOTS_DIR).resolve()
        paths = [Path(p) for p in row["screenshots"] if p and Path(p).resolve().parent == root
                 and Path(p).is_file()]
        views = dedupe_photos([str(p) for p in paths if excel_export.is_street_photo(p.name)],
                              exact_only=True)
        photos = dedupe_photos([str(p) for p in paths if re.fullmatch(
            r"r\d+_photo\d+[\w.-]*\.(?:png|jpe?g|webp)", p.name, re.I)])[:3]
        if not views or not photos:
            raise HTTPException(422, "缺少有效挂牌原图或街景，未调用模型")
        try:
            result = _compare(row, views, photos)
        except Exception as exc:
            raise HTTPException(502, "图像复核未完成，原结论不变") from exc
        if store.get_record(record_id) != row:
            raise HTTPException(409, "复核期间记录已变化，请刷新")
        return result
    finally:
        _busy.release()
