"""核查截图的来源识别和旧版改名路径修复。"""
import json
import re
from pathlib import Path, PureWindowsPath


def property_reference(address, directory):
    """按完整街址、城市、州和邮编定位人工提供的物业档案截图。"""
    from .addrutil import listing_parts
    from hashlib import sha256
    key = listing_parts(address or "")
    if not key or not key[3] or not key[0][0].isdigit():
        return None
    token = sha256(json.dumps(key).encode()).hexdigest()[:32]
    return Path(directory) / f"property_{token}.png"


def _clarity(path):
    from PIL import Image
    from .photo_quality import _quality
    try:
        with Image.open(path) as image:
            image.draft("L", (640, 480))
            return _quality(image.convert("L"))
    except (OSError, ValueError, Image.DecompressionBombError):
        return (0, 0)


def other_listing_photos(con, row, directory):
    """仅供人工参考。优先使用精确门牌的物业档案，其次为同址非共享图。"""
    from .addrutil import listing_parts

    def decode(value, default):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                return default
        return value if isinstance(value, type(default)) else default

    def photos(item):
        rid = item["id"]
        for path in local_shots(rid, decode(item["screenshots"], []), directory):
            file = Path(path)
            if re.fullmatch(rf"r{rid}_photo(?:_rendered)?\d+\.(?:png|jpe?g|webp|gif)", file.name, re.I) and file.is_file():
                yield path

    key = listing_parts(row.get("address") or "")
    if not key or not key[3] or not key[0][0].isdigit() or not row.get("source"):
        return []
    results = []
    reference = property_reference(row["address"], directory)
    if reference and not reference.is_symlink() and reference.is_file():
        results.append(dict(path=str(reference), property_record=True))
    quality = row.get("quality") or {}
    if not (quality.get("shared_gallery") or quality.get("building_source") or quality.get("is_campus")) and any(photos(row)):
        return results
    candidates = con.execute(
        """SELECT id, address, source, listing_url, created_at, screenshots, quality, price_history
           FROM records WHERE id<>? AND source<>'' AND listing_url<>'' AND listing_url<>?
           AND conclusion<>'核查中' AND ltrim(address) LIKE ? ORDER BY id DESC""",
        (row["id"], row.get("listing_url") or "", key[0][0] + " %"))
    for candidate in candidates:
        if listing_parts(candidate["address"]) != key:
            continue
        old = decode(candidate["price_history"], [])
        for item in [dict(candidate), *reversed(old)]:
            if not isinstance(item, dict) or any(item.get(k) != candidate[k] for k in
                                                 ("id", "address", "source", "listing_url")):
                continue
            quality = decode(item.get("quality"), {})
            if (any(quality.get(k) for k in ("shared_gallery", "building_source", "is_campus"))
                    or listing_parts(quality.get("evidence_address") or item["address"]) != key):
                continue
            if not item.get("screenshots"):
                continue
            paths = sorted(list(photos(item))[:6], key=_clarity, reverse=True)
            if paths:
                results.extend(dict(path=p, source=item["source"], id=item["id"],
                                    date=str(item.get("created_at") or "")[:10]) for p in paths[:3])
                break
        if len(results) >= 6:
            break
    return results[:6]


def local_shots(record_id, paths, directory, archived=()):
    """迁移项目后只在本机截图目录按原文件名定位，不读取原电脑或网络盘上的图片。"""
    if not isinstance(paths, list):
        return []
    root = Path(directory)
    files = []
    archived = archived if isinstance(archived, (tuple, list)) else ()
    for item in paths:
        if not isinstance(item, str) or not item:
            continue
        path = PureWindowsPath(item)
        if (".." in path.parts or path.drive.startswith("\\\\") or
                not re.fullmatch(r"[\w.-]+\.(?:png|jpe?g|gif|webp)", path.name, re.I)):
            continue
        owner = re.match(r"^r(\d+)_", path.name, re.I)
        if owner and int(owner[1]) != record_id and path.name not in archived:
            continue
        # 只重定位由本程序生成的记录截图。其他诊断截图只能来自当前目录。
        if Path(item).parent != root and (not owner or
                tuple(part.lower() for part in path.parts[-3:-1]) != ("data", "screenshots")):
            continue
        local = root / path.name
        try:
            if local.is_symlink() or local.resolve().parent != root.resolve():
                continue
        except (RuntimeError, OSError, ValueError):
            continue
        if str(local) not in files:
            files.append(str(local))
    return files


def listing_photos(record_id, paths, archived=()):
    """只复用本条记录的来源图，避免把 Google 展示图拿去和街景自身比较。"""
    pattern = re.compile(r"r\d+_photo(?:_capture|_rendered)?\d+\.(?:png|jpe?g|webp|gif)", re.I)
    return [p for p in paths if pattern.fullmatch(Path(p).name)
            and (Path(p).name.startswith(f"r{record_id}_") or Path(p).name in archived)
            and Path(p).is_file()]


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
