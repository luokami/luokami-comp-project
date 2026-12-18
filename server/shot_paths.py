"""核查截图的来源识别和旧版改名路径修复。"""
import json
import re
from pathlib import Path


def listing_photos(record_id, paths):
    """只复用本条记录的来源图，避免把 Google 展示图拿去和街景自身比较。"""
    pattern = re.compile(rf"r{record_id}_photo(?:_capture)?\d+\.(?:png|jpe?g|webp|gif)", re.I)
    return [p for p in paths if pattern.fullmatch(Path(p).name) and Path(p).is_file()]


def repair_renamed_views(con, directory):
    """仅修复能核实改名的旧街景。原路径和展示路径都在记录中时只留一份。"""
    directory = Path(directory).resolve()
    count = 0
    rows = con.execute("SELECT id, screenshots FROM records WHERE screenshots LIKE '%photo_sv0.%'").fetchall()
    for rid, raw in rows:
        try:
            paths = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            continue
        display = directory / f"r{rid}_photo_sv0.png"
        if str(display) not in paths or not display.is_file():
            continue
        for p in paths:
            old = Path(p)
            match = re.fullmatch(rf"r{rid}_(?:maps(?:_retry)?|streetview)_(\d{{13}})\.png", old.name)
            if not match or old.parent != directory or old.exists():
                continue
            # 避免同一记录多次补跑后把新图误当作旧图。
            if abs(display.stat().st_mtime - int(match[1]) / 1000) > 40:
                continue
            fixed = [str(display) if s == p else s for s in paths if s != str(display)]
            count += con.execute("UPDATE records SET screenshots=? WHERE id=? AND screenshots=?",
                                 (json.dumps(fixed, ensure_ascii=False), rid, raw)).rowcount
            break
    return count
