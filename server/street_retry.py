"""只复用本记录最近一次模型连接失败时的 Google 街景，由模型重新逐图核验。"""
from hashlib import sha256
from pathlib import Path
import re

from . import config


def _connection_failure(step):
    return (isinstance(step, str) and step.startswith("suspect：DeepSeek 对比调用失败:")
            and any(token in step for token in ("连接或握手失败", "代理连接未建立", "TargetConnectError",
                                                "ConnectTimeout", "ConnectError", "传输中断或等待超时")))


def _digest(path, tag):
    from .steps.streetview import _usable_street_image
    if not isinstance(path, str) or not re.fullmatch(r"r[1-9]\d*", tag):
        return None
    image = Path(path)
    if not re.fullmatch(rf"{tag}_maps_review_-?\d+(?:\.\d+)?_-?\d+(?:\.\d+)?_"
                        r"-?\d+(?:\.\d+)?_[\w-]+_\d{13}\.png", image.name):
        return None
    try:
        root = Path(config.SHOTS_DIR)
        if (image.parent != root or image.is_symlink() or image.resolve().parent != root.resolve()
                or not image.is_file() or not 0 < image.stat().st_size <= 12_000_000
                or not _usable_street_image(path)):
            return None
        return sha256(image.read_bytes()).hexdigest()
    except (ValueError, RuntimeError, OSError):
        return None


def remember(verification, record_id, result):
    """仅取本次模型实际收到的文件，不能从累计截图列表猜测重试批次。"""
    step = f"{result.get('status')}：{result.get('message')}"
    if (not _connection_failure(step) or verification.get("street")
            or not verification.get("address") or not verification.get("listing_url")):
        return
    detail = result.get("detail") or {}
    files = detail.get("view_files") if isinstance(detail, dict) else None
    if (not isinstance(files, dict) or not 1 <= len(files) <= 3
            or detail.get("street_source") or detail.get("matched_views")):
        return
    paths = [result.get("screenshot"), *(result.get("extra_shots") or [])]
    if files != {str(i): path for i, path in enumerate(paths, 1)}:
        return
    tag = f"r{record_id}"
    entries = {}
    for path in paths:
        digest = _digest(path, tag)
        if not digest or digest in entries.values():
            return
        entries[path] = digest
    verification["retry_views"] = dict(tag=tag, step=step, address=verification["address"],
                                        listing_url=verification["listing_url"], entries=entries)


def for_record(row, verification):
    """来源、步骤、身份、截图清单必须仍然一致。旧记录缺少本次清单时正常采图。"""
    saved = verification.get("retry_views")
    if (not isinstance(saved, dict) or verification.get("street")
            or not _connection_failure(row.get("step3")) or saved.get("step") != row["step3"]
            or saved.get("tag") != f"r{row.get('id')}"
            or any(not row.get(k) or saved.get(k) != row[k] or verification.get(k) != row[k]
                   for k in ("address", "listing_url"))):
        return None
    entries = saved.get("entries")
    shots = row.get("screenshots")
    if (isinstance(entries, dict) and 1 <= len(entries) <= 3 and isinstance(shots, list)
            and all(path in shots for path in entries)):
        return saved
    return None


def validated_views(saved, tag, address):
    """在工人真正开始识图时重新验图。任何一张损坏或替换都重新抓取整批。"""
    if not isinstance(saved, dict) or saved.get("tag") != tag or saved.get("address") != address:
        return []
    entries = saved.get("entries")
    if (not isinstance(entries, dict) or not 1 <= len(entries) <= 3
            or not all(digest and _digest(path, tag) == digest for path, digest in entries.items())):
        return []
    return list(entries)


def drop_renamed(shots, result, saved):
    """复用图入选后 _select_views 会改名，旧路径不再作为另一张截图留档。"""
    if not isinstance(saved, dict):
        return
    current = [result.get("screenshot"), *(result.get("extra_shots") or [])]
    for path in saved.get("entries", {}):
        old = Path(path)
        new = old.with_name(old.name.replace("_maps_review_", "_photo_sv_ok_", 1))
        if path in shots and str(new) in current and not old.exists() and new.is_file():
            shots.remove(path)
