"""有序候选页的本地快照。只读写独立缓存，不提交翻页进度或业务结论。"""
from base64 import b64decode, b64encode
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import time

from .source_sync import _public


_PICTURES = ("_screen_card", "_listing_card_photo", "_loopnet_card")
_PAGE_BYTES = 16 * 1024 * 1024
_SECRET = re.compile(r"\b(?:sk-[\w-]{8,}|bearer\s+\S+|(?:token|password|api[_-]?key|cookie)\s*[:=])", re.I)
_DENIED = ("blocked", "requires_verification", "auth_required", "cancelled", "gone", "empty",
           "not_found", "retryable", "skipped_count", "skipped_listing_ids", "identity_conflict",
           "unverified_address", "parse_failed", "bad_city", "spaces_incomplete")


def _convert(key, result, *, encode):
    """只转换三个既有卡片字段中的图片，保留顺序和所有影响核查的原始字段。"""
    partial = (key.startswith("cbre|") and result.get("status") == "warn"
               and type(result.get("missing_cards")) is int and result["missing_cards"] > 0
               and not result.get("last_page"))
    cards = result.get("candidates")
    if (not isinstance(cards, list) or not cards or len(cards) > 500
            or (not partial and (result.get("status") != "pass" or result.get("missing_cards")))
            or result.get("http_status") not in (None, 200) or result.get("page_ok") is False
            or any(result.get(k) for k in _DENIED)):
        raise ValueError("incomplete page")
    page = dict(result, candidates=[])
    image_bytes = 0
    shot = page.pop("screenshot", "")
    if shot and (not isinstance(shot, str) or "://" in shot or "?" in shot or len(shot) > 1024
                 or not shot.lower().endswith((".png", ".jpeg", ".jpg", ".webp"))):
        raise ValueError("invalid screenshot")
    for card in cards:
        if (not isinstance(card, dict) or any(card.get(k) for k in _DENIED)
                or card.get("http_status") not in (None, 200)):
            raise ValueError("invalid card")
        item = dict(card)
        page["candidates"].append(item)
        for field in _PICTURES:
            if field not in item:
                continue
            photo = item[field] = dict(item[field])
            if not photo.get("url") or photo["url"] != item.get("listing_url"):
                raise ValueError("image belongs to another listing")
            if encode:
                body = photo["image"]
                if not isinstance(body, bytes) or not 0 < len(body) <= 512 * 1024:
                    raise ValueError("invalid image")
                image_bytes += len(body)
                if image_bytes > _PAGE_BYTES * 3 // 4:
                    raise ValueError("images exceed page budget")
                photo["image"] = "b64," + b64encode(body).decode("ascii")
    if not _public(page):
        raise ValueError("private data")
    if "screenshot" in result:
        page["screenshot"] = shot
    if not encode:
        for card in page["candidates"]:
            for field in _PICTURES:
                if field in card:
                    encoded = card[field]["image"]
                    if not encoded.startswith("b64,"):
                        raise ValueError("unknown image format")
                    body = b64decode(encoded[4:], validate=True)
                    if not 0 < len(body) <= 512 * 1024:
                        raise ValueError("invalid image")
                    card[field]["image"] = body
    return page


class CandidateCache:
    def __init__(self, root: Path, *, max_bytes=256 * 1024 * 1024, clock=time.time):
        self.path = Path(root) / "candidate_pages.sqlite3"
        self.max_bytes = max_bytes
        self.clock = clock

    @staticmethod
    def _id(key, page):
        if not isinstance(key, str) or not key or type(page) is not int or page < 1:
            raise ValueError("bad page key")
        return sha256(f"page-v1\0{key}\0{page}".encode()).digest()

    def put(self, key, page, result):
        try:
            ident = self._id(key, page)
            data = _convert(key, result, encode=True)
            raw = json.dumps(data, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
            if len(raw) > _PAGE_BYTES or _SECRET.search(raw):
                return False
            blob = raw.encode()
            if len(blob) > min(self.max_bytes, _PAGE_BYTES):
                return False
            self.path.parent.mkdir(parents=True, exist_ok=True)
            now = self.clock()
            expires = now + (6 if key.startswith("officespace|") else 24) * 3600
            with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS pages (id BLOB PRIMARY KEY, saved REAL, "
                           "expires REAL, payload BLOB)")
                # 删除、按最早写入时间腾出空间和写入在同一事务，跨线程不会读到半页。
                db.execute("DELETE FROM pages WHERE id=? OR expires<=?", (ident, now))
                size = db.execute("SELECT coalesce(sum(length(payload)),0) FROM pages").fetchone()[0]
                if size + len(blob) > self.max_bytes:
                    rows = db.execute("SELECT rowid,length(payload) FROM pages ORDER BY saved,rowid").fetchall()
                    for rowid, length in rows:
                        db.execute("DELETE FROM pages WHERE rowid=?", (rowid,))
                        size -= length
                        if size + len(blob) <= self.max_bytes:
                            break
                db.execute("INSERT INTO pages VALUES (?,?,?,?)", (ident, now, expires, blob))
            return True
        except Exception:
            return False  # 缓存不可用时保留本次已读候选，不影响派发。

    def get(self, key, page):
        try:
            if not self.path.is_file():
                return None
            now = self.clock()
            with closing(sqlite3.connect(self.path, timeout=1)) as db:
                row = db.execute("SELECT payload FROM pages WHERE id=? AND saved<=? AND expires>? "
                                 "AND length(payload)<=?", (self._id(key, page), now, now, _PAGE_BYTES)).fetchone()
            if row:
                return _convert(key, json.loads(row[0]), encode=False)
        except Exception:
            pass
        return None

    def discard(self, key, page):
        try:
            if self.path.is_file():
                with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
                    db.execute("DELETE FROM pages WHERE id=?", (self._id(key, page),))
        except Exception:
            pass
