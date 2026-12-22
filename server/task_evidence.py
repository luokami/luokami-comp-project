"""任务证据按核查记录计数。只认本记录来源网站的房源照片。"""
import json
import re
from pathlib import Path

from . import config, store


def _file(value):
    try:
        path = Path(value).resolve()
        if path.parent == Path(config.SHOTS_DIR).resolve() and path.is_file() and path.stat().st_size:
            return path
    except (OSError, TypeError, ValueError):
        pass
    return None


def record_view(row, *, reason=""):
    """截图、街景替代图、其他记录的照片都不能作为当前房源原图。"""
    rid = int(row["id"])
    photos = []
    missing = captured = False
    archived = (row.get("quality") or {}).get("archived_shots") or []
    for item in row.get("screenshots") or []:
        if not isinstance(item, str):
            continue
        name = Path(item).name
        if not name.startswith(f"r{rid}_") and name not in archived:
            continue
        if re.fullmatch(r"r\d+_photo_capture\d+\.png", name, re.I):
            captured = True
            continue
        if not re.fullmatch(r"r\d+_photo(?:_rendered)?\d+\.(?:png|jpe?g|webp|gif)", name, re.I):
            continue
        photo = _file(item)
        if not photo:
            missing = True
        elif str(photo) not in photos:
            photos.append(str(photo))
    status = row.get("conclusion", "")
    if photos:
        reason = ""
    elif missing:
        reason = "原图文件已缺失"
    elif captured:
        reason = "仅有网页元素截图，未取得房源原图"
    elif not reason:
        if status == "核查中":
            reason = "正在核查，尚未取得原图"
        elif row.get("step2") or status == "通过":
            reason = "未取得可用房源原图"
        else:
            note = row.get("notes") or ""
            reason = "未取得原图" + (" · " + note[:140] if note else "")
    return dict(id=rid, address=row.get("address", ""), source=row.get("source", ""),
                listing_url=row.get("listing_url", ""), photos=photos,
                conclusion=status, reason=reason)


def _index():
    return Path(config.DATA_DIR) / "last_task_evidence.json"


def save(task_id, entries, screenshots):
    # 只存记录标识。刷新时重新核对记录，避免展示已删除或变更归属的旧图。
    path = _index()
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(dict(task_id=task_id, entries=entries, screenshots=screenshots),
                               ensure_ascii=False), encoding="utf8")
    temp.replace(path)


def last_task():
    try:
        data = json.loads(_index().read_text(encoding="utf8"))
        if not data.get("task_id"):
            return {}
        records, screenshots = [], []
        entries = {int(e["id"]): e for e in data["entries"]}
        if entries:
            rows = store.records_by_ids(list(entries))
            for rid, item in entries.items():
                row = rows.get(rid)
                if (row and row["created_at"] == item["created_at"]
                        and row["listing_url"] == item["listing_url"]):
                    records.append(record_view(row))
        for shot in data["screenshots"]:
            path = _file(shot.get("path"))
            if path:
                screenshots.append(dict(path=str(path), step=shot.get("step", "step1")))
        return dict(task_id=data["task_id"], records=records, screenshots=screenshots)
    except (OSError, ValueError, AttributeError, TypeError, KeyError):
        return {}
