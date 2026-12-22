"""单地址取证只读核查记录，另存最近的独立取证截图索引。"""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile

from . import addrutil, config, shot_paths
from .steps import opencorporates


_KINDS = {
    "smarty": r"_smarty_\d+",
    "streetview": r"_(?:maps_review_[\w.-]+|photo_sv[\w.-]*)",
    "opencorporates": r"b?_opencorp_\d+(?:_crop)?",
}


def _same_building(left, right):
    # 与 standard_matches 的楼栋规则一致。允许同街址、州、邮编的 USPS 邮政城市别名。
    a, b = addrutil.listing_parts(left), addrutil.listing_parts(right)
    return bool(a and b and a[0] == b[0] and a[2] == b[2]
                and (a[3] == b[3] if a[3] and b[3] else a[1] == b[1]))


def _same_unit(left, right):
    # unit_key 对多房号、范围和未知房号返回空，不能把它们当成无房号的楼栋。
    unit = addrutil.unit_key(left)
    return unit == addrutil.unit_key(right) and (bool(unit) or all(
        addrutil.without_unit(a) == a.strip(" ,") for a in (left, right)))


def _usable(path, prefix, name):
    if not re.fullmatch(re.escape(prefix) + _KINDS[name] + r"\.(?:png|jpe?g|webp)", path.name, re.I):
        return False
    root = Path(config.SHOTS_DIR)
    try:
        if (path.parent != root or path.is_symlink() or path.resolve().parent != root.resolve()
                or not path.is_file() or not path.stat().st_size):
            return False
        if name == "opencorporates" and opencorporates._junk_shot_hashes():
            digest = opencorporates._file_md5(path)
            return bool(digest and digest not in opencorporates._junk_shot_hashes())
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _valid_result(name, state, message):
    if state not in ("pass", "fail"):
        return False
    # 历史上查重失败也可能留有验证页或错误页截图。
    message = message.removeprefix("原始输入地址，尚未通过验证。")
    return name != "opencorporates" or bool(re.match(r"Found [\d,]+ companies\b", message, re.I))


def _oc_prefix(path):
    match = re.match(r"(r\d+|address_[a-f0-9]{32})b?_opencorp_", path.name)
    return match[1] if match and _usable(path, match[1], "opencorporates") else ""


def mark_oc_cache(step):
    """底层同址缓存可能来自另一个任务，须核实缓存返回的原文件再展示。"""
    if "（同址缓存）" not in step["message"] or not _valid_result(
            "opencorporates", step["status"], step["message"]):
        return
    path = Path(step["screenshot"])
    if not _oc_prefix(path):
        step["screenshot"] = ""
        return
    step.update(cached=True, source="opencorporates_cache",
                record_time=datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds"))


def _cached(state, message, path, **source):
    return dict(status=state, message="复用历史截图，未重新核验。" + message,
                screenshot=str(path), cached=True, **source)


def _record_steps(address, row, quality, original):
    rid = row["id"]
    archived = quality.get("archived_shots")
    archived = archived if isinstance(archived, list) else []
    try:
        shots = shot_paths.local_shots(rid, json.loads(row["screenshots"]), config.SHOTS_DIR, archived)
    except (TypeError, ValueError):
        return {}
    source = dict(source="record", record_id=rid, record_time=row["created_at"],
                  record_seq=row["seq_pass"] if row["conclusion"] == "通过" else None)
    steps = {}
    for name, column in (("smarty", "step2"), ("streetview", "step3"), ("opencorporates", "step4")):
        state, _, message = (row[column] or "").replace(":", "：", 1).partition("：")
        if name != "streetview" and not _valid_result(name, state, message):
            continue
        paths = []
        for path in map(Path, shots):
            owner = re.match(r"r\d+", path.name) if path.name in archived else None
            if _usable(path, owner[0] if owner else f"r{rid}", name):
                paths.append(path)
        if not paths:
            continue
        if name == "smarty":
            if (not _same_unit(address, original) or len(paths) != 1
                    or "无法验证挂牌套间" in (row["notes"] or "")
                    or quality.get("address_status") in ("挂牌套间未核实", "套间冲突", "标准地址未匹配")
                    or (quality.get("unit") and str(quality["unit"]).casefold() != addrutil.unit_key(address))):
                continue
            message = message.replace("，按 SOP 直接淘汰", "")
        elif name == "streetview":
            choices = quality.get("street_export")
            choices = choices if isinstance(choices, dict) else {}
            paths.sort(key=lambda p: (choices.get(p.name) is not True, choices.get(p.name) is False,
                                      "_photo_sv" not in p.name))
            if state not in ("pass", "fail", "suspect") or re.search(r"异常|访问失败|https?://", message):
                state, message = "suspect", "该街景未经确认"
            if choices.get(paths[0].name) is False or (
                    "_maps_review_" in paths[0].name and choices.get(paths[0].name) is not True):
                if state == "pass":
                    state = "suspect"
                message = "此角度未入选，需复核。原记录：" + message
        steps[name] = _cached(state, message, paths[0], **source)
    return steps


def _history():
    try:
        data = json.loads((config.DATA_DIR / "address_evidence.json").read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def lookup(address):
    """返回可复用的标准地址及步骤。先查正式记录，再补独立取证留下的图片。"""
    steps, standard = {}, ""
    parts = addrutil.listing_parts(address)
    if not parts:
        return standard, steps
    db = Path(config.DB_PATH)
    if db.is_file():
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            con.row_factory = sqlite3.Row
            rows = con.execute("""
                SELECT id, created_at, address, step2, step3, step4, screenshots, quality,
                       notes, conclusion, seq_pass
                FROM records WHERE ltrim(address) LIKE ? AND screenshots != '[]'
                ORDER BY created_at DESC, id DESC
            """, (parts[0][0] + "%",))
            for row in rows:
                if not _same_building(address, row["address"]):
                    continue
                try:
                    quality = json.loads(row["quality"])
                except (TypeError, ValueError):
                    continue
                # 旧版编辑后会清空质量信息并保留其他地址的图片，无法确认归属。
                if not isinstance(quality, dict) or not quality:
                    continue
                original = quality.get("evidence_address", row["address"])
                if not isinstance(original, str) or not _same_building(address, original):
                    continue
                for name, step in _record_steps(address, row, quality, original).items():
                    if name not in steps:
                        steps[name] = step
                        if name == "smarty" and step["status"] == "pass":
                            standard = original
                if len(steps) == len(_KINDS):
                    return standard, steps
    for entry in _history():
        if not isinstance(entry, dict):
            continue
        name, target = entry.get("name"), entry.get("address")
        if not isinstance(name, str) or name not in _KINDS or name in steps or not isinstance(target, str):
            continue
        if not _same_building(address, target) or (name == "smarty" and not _same_unit(address, target)):
            continue
        state, message = entry.get("status"), entry.get("message")
        if not isinstance(message, str) or not _valid_result(name, state, message):
            continue
        prefix = str(entry.get("prefix"))
        path = Path(config.SHOTS_DIR) / str(entry.get("filename"))
        source = "evidence_cache"
        if name == "opencorporates" and entry.get("source") == "opencorporates_cache":
            if "（同址缓存）" not in message or not _oc_prefix(path):
                continue
            source = "opencorporates_cache"
        elif not re.fullmatch(r"address_[a-f0-9]{32}", prefix) or not _usable(path, prefix, name):
            continue
        steps[name] = _cached(state, message, path, source=source, record_time=entry.get("time"))
        if name == "smarty" and state == "pass":
            standard = target
    return standard, steps


def save(job):
    """仅保存本次实际取得的有效图，不复制记录或刷新旧截图的时间。"""
    prefix = "address_" + job["job_id"]
    entries = []
    for name, step in job["steps"].items():
        oc_cache = name == "opencorporates" and step.get("source") == "opencorporates_cache"
        if (step.get("cached") and not oc_cache) or not _valid_result(name, step["status"], step["message"]):
            continue
        path = Path(step["screenshot"])
        owner = _oc_prefix(path) if oc_cache else prefix
        if not owner or not _usable(path, owner, name):
            continue
        entries.append(dict(name=name, address=job["standard_address"] or job["address"],
                            prefix=owner, filename=path.name, status=step["status"],
                            source=step.get("source"), message=step["message"],
                            time=step.get("record_time") or datetime.now().isoformat(timespec="seconds")))
    if not entries:
        return
    try:
        with NamedTemporaryFile("w", encoding="utf-8", dir=config.DATA_DIR, delete=False) as tmp:
            json.dump((entries + _history())[:300], tmp, ensure_ascii=False)
        Path(tmp.name).replace(config.DATA_DIR / "address_evidence.json")
    except OSError:
        pass  # 索引不可写时仍保留本轮图片和结果。
