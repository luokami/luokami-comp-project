"""单独存放短时有效的挂牌详情，供后续任务按原始资料重新核查。"""
from contextlib import closing
from hashlib import sha256
import json
import re
import sqlite3
from threading import Lock
import time
from urllib.parse import unquote_plus, urlsplit

from .request_log import source_of


# 未知字段整条跳过，避免遗漏约束后复用，或持久化截图、内部任务状态。
_DETAIL_FIELDS = set("""
    address agent phone email area area_raw area_ppl price raw_price price_uncertain
    spaces spaces_incomplete spaces_total photo_urls building building_sf building_area
    contact_form contact_verified_card contact_hidden contact_action contacts broker_names
    profile_url broker_url brokerage broker_license identity_conflict use_type available_date
    terms_warnings term_conflicts inquiry_button undisclosed is_campus campus_addresses
    campus_spaces shared_gallery status http_status unverified_address
""".split())
_CREDENTIAL = re.compile(
    r"header|cookie|proxy|api[_-]?key|token|auth|secret|passw|credential|session|signature|"
    r"(?:^|[^a-z0-9])(?:key|sig|pwd|bearer|jwt|sid)(?=$|[^a-z0-9])|"
    r"://[^/?#\s]*@|(?:^|[^a-z0-9])(?:sk-[\w-]{8,}|eyJ[\w-]+\.[\w-]+\.[\w-]+)", re.I)
_PRIVATE = re.compile(r"screenshot|browser|quality|conclusion|verification|task_id", re.I)
_TRACKING = re.compile(r"utm_(source|medium|campaign|term|content|id)|gclid|fbclid", re.I)
CARD_DETAIL_TTL = 1800  # 仅列表重新出现、内容指纹一致时，允许半小时内复用。
REJECTION_TTL = 7 * 86400


def card_revision(card):
    """只哈希公开卡片事实，保留套间顺序和价格单位，不保留截图或调度字段。"""
    if not card.get("address") or not card.get("listing_url"):
        return None
    try:
        # 来源在独立缓存键中，派发时补写 source 不应改变挂牌版本。
        facts = {k: v for k, v in card.items() if not k.startswith("_") and k not in ("listing_url", "source")}
        snap = card.get("_screen_card")
        if isinstance(snap, dict) and snap.get("url") == card["listing_url"]:
            facts["_visible_text"] = snap.get("text")
        raw = json.dumps(facts, sort_keys=True, allow_nan=False, separators=(",", ":"))
        return sha256(("card-v1:" + raw).encode()).hexdigest()
    except (TypeError, ValueError, RecursionError):
        return None


def _safe_url(value):
    # 只用解码副本排查凭据，不用它当缓存键。检查路径、片段和嵌套 URL 的整个值。
    for _ in range(5):
        parts = urlsplit(value)
        if (parts.scheme not in ("http", "https") or not parts.hostname
                or parts.username is not None or _CREDENTIAL.search(value)):
            return False
        decoded = unquote_plus(value, errors="strict")
        if decoded == value:
            return True
        value = decoded
    return False  # 多层编码仍未解完时放弃缓存。


def _key(source, url):
    if not isinstance(url, str) or not _safe_url(url.strip()):
        return None
    parts = urlsplit(url.strip())
    # 不重排/解码原有参数。重复参数、大小写、套间号和 SPA 路由均可能影响挂牌身份。
    query = "&".join(p for p in parts.query.split("&")
                     if not _TRACKING.fullmatch(unquote_plus(p.partition("=")[0])))
    normalized = parts._replace(netloc=parts.netloc.lower(), query=query).geturl()
    return sha256(f"detail-v1\0{source}\0{normalized}".encode()).hexdigest()


def _public(value):
    if isinstance(value, dict):
        return all(isinstance(k, str) and not (_PRIVATE.search(k) or _CREDENTIAL.search(k))
                   and _public(v) for k, v in value.items())
    if isinstance(value, list):
        return all(_public(v) for v in value)
    if isinstance(value, str):
        if re.match(r"(?i)^(?:[a-z]:[\\/]|\\\\|file:|/)", value):
            return False
        if "://" in value:
            return _safe_url(value)
        return True
    return value is None or type(value) in (bool, int, float)


def _rejection_identity(source, card):
    if not isinstance(card, dict) or not source or card.get("source", source) != source:
        return None
    url = card.get("listing_url")
    revision = card.get("_revision")
    if (not isinstance(url, str) or not url.startswith("https://") or source_of(url) != source
            or not revision or revision != card_revision(card)):
        return None
    key = _key(source, url)
    if not key:
        return None
    # 精确 URL 和版本均需相同，规则调整时可切换前缀令既有决定失效。
    shot = card.get("_screen_card")
    if not isinstance(shot, dict) or shot.get("url") != url:
        return None
    image = shot.get("image")
    if not isinstance(image, bytes) or not 0 < len(image) <= 256 * 1024:
        return None
    # 只复用模型已验证过的同一张裁图。图片更新不影响详情版本。
    digest = sha256(f"non-office-v2\0{key}\0{url}\0{revision}\0".encode() + image).hexdigest()
    return key, revision, digest


def _eligible(data):
    return (isinstance(data, dict) and data.keys() <= _DETAIL_FIELDS
            and data.get("status") in (None, "pass") and data.get("http_status") in (None, 200)
            and isinstance(data.get("address"), str) and data["address"].strip()
            and (data.get("price") or data.get("spaces"))
            and isinstance(data.get("spaces", []), list)
            and all(isinstance(unit, dict) and unit for unit in data.get("spaces", []))
            and not (data.get("identity_conflict") or data.get("unverified_address")
                     or data.get("spaces_incomplete"))
            and ("photo_urls" not in data or (isinstance(data["photo_urls"], list)
                 and data["photo_urls"] and all(isinstance(url, str) and url.startswith(("http://", "https://"))
                                                for url in data["photo_urls"])))
            and _public(data))


class SourceSync:
    """读取不续期。过期快照只用于比较新结果，不作为业务输入。"""

    def __init__(self, path, *, clock=time.time, ttl=300, max_entries=2000):
        self.path, self.clock, self.ttl = path, clock, ttl
        self.limit = max(1, min(max_entries, 2000))
        self._lock = Lock()
        self._stats = dict.fromkeys(("hits", "misses", "new", "changed", "unchanged", "errors"), 0)

    def snapshot(self):
        with self._lock:
            return self._stats.copy()

    def _count(self, key):
        with self._lock:
            self._stats[key] += 1

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=.05)
        try:
            db.execute("""CREATE TABLE IF NOT EXISTS details (
                key TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL,
                first_seen REAL NOT NULL, last_seen REAL NOT NULL, last_changed REAL NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS detail_cards (
                key TEXT PRIMARY KEY, revision TEXT NOT NULL, digest TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS listing_index (
                key TEXT PRIMARY KEY, revision TEXT NOT NULL, last_seen REAL NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS rejected_cards (
                key TEXT PRIMARY KEY, digest TEXT NOT NULL, rejected_at REAL NOT NULL)""")
            return db
        except Exception:
            db.close()
            raise

    def track(self, source, cards):
        """一页一次事务，索引只保存哈希。未变不代表已核查，仍需有有效详情才能少发请求。"""
        entries = []
        for card in cards:
            revision = card_revision(card)
            if revision:
                card["_revision"] = revision
                try:
                    key = _key(source, card["listing_url"])
                except (TypeError, ValueError):
                    continue
                if key:
                    entries.append((key, revision))
        if not entries:
            return None
        now = self.clock()
        counts = dict(new=0, changed=0, unchanged=0)
        try:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                for key, revision in entries:
                    old = db.execute("SELECT revision FROM listing_index WHERE key=?", (key,)).fetchone()
                    state = "new" if not old else "unchanged" if old[0] == revision else "changed"
                    counts[state] += 1
                    if state != "unchanged":
                        db.execute("DELETE FROM rejected_cards WHERE key=?", (key,))
                    if state == "changed":
                        db.execute("DELETE FROM details WHERE key=?", (key,))
                        db.execute("DELETE FROM detail_cards WHERE key=?", (key,))
                    db.execute("INSERT OR REPLACE INTO listing_index VALUES (?,?,?)", (key, revision, now))
                db.execute("""DELETE FROM listing_index WHERE rowid IN
                    (SELECT rowid FROM listing_index ORDER BY last_seen DESC,rowid DESC LIMIT -1 OFFSET ?)""",
                           (self.limit * 10,))
            return counts
        except (sqlite3.Error, ValueError, OSError):
            self._count("errors")
            return None

    def remember_rejection(self, source, card):
        """仅供已核对截图及文字的纯非办公判定调用，旧版或未登记的卡片不能写入。"""
        try:
            identity = _rejection_identity(source, card)
            if not identity:
                return False
            key, revision, digest = identity
            now = self.clock()
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM listing_index WHERE key=? AND revision=?",
                                  (key, revision)).fetchone():
                    return False
                db.execute("DELETE FROM rejected_cards WHERE rejected_at<=? OR rejected_at>?",
                           (now - REJECTION_TTL, now))
                db.execute("""INSERT INTO rejected_cards VALUES (?,?,?)
                    ON CONFLICT(key) DO UPDATE SET digest=excluded.digest, rejected_at=excluded.rejected_at
                    WHERE rejected_cards.digest!=excluded.digest""", (key, digest, now))
                db.execute("""DELETE FROM rejected_cards WHERE rowid IN
                    (SELECT rowid FROM rejected_cards ORDER BY rejected_at DESC,rowid DESC LIMIT -1 OFFSET ?)""",
                           (self.limit,))
            return True
        except (sqlite3.Error, ValueError, TypeError, OSError, OverflowError):
            self._count("errors")
            return False

    def was_rejected(self, source, card):
        """读取不续期，缺失、过期、时间倒退或版本有差异时继续正常核查。"""
        try:
            identity = _rejection_identity(source, card)
            if not identity:
                return False
            key, revision, digest = identity
            with closing(self._connect()) as db:
                row = db.execute("""SELECT r.rejected_at FROM rejected_cards r
                    JOIN listing_index i ON i.key=r.key
                    WHERE r.key=? AND i.revision=? AND r.digest=?""", (key, revision, digest)).fetchone()
            return bool(row and 0 <= self.clock() - row[0] < REJECTION_TTL)
        except (sqlite3.Error, ValueError, TypeError, OSError, OverflowError):
            self._count("errors")
            return False

    def has_recent(self, source, card):
        """只用于节省列表初筛调用，核查时仍由 get 实时校验内容和期限。"""
        if not card.get("_revision"):
            return False
        try:
            key = _key(source, card["listing_url"])
            with closing(self._connect()) as db:
                row = db.execute("""SELECT d.last_seen FROM details d JOIN detail_cards c
                    ON c.key=d.key AND c.digest=d.digest WHERE d.key=? AND c.revision=?""",
                                 (key, card["_revision"])).fetchone()
            return bool(row and 0 <= self.clock() - row[0] < CARD_DETAIL_TTL)
        except (sqlite3.Error, ValueError, TypeError, OSError):
            return False

    def get(self, source, url, revision=None):
        try:
            key = _key(source, url)
            if not key:
                return None
            with closing(self._connect()) as db:
                row = db.execute("""SELECT d.payload,d.digest,d.last_seen,c.revision FROM details d
                    LEFT JOIN detail_cards c ON c.key=d.key AND c.digest=d.digest WHERE d.key=?""",
                                 (key,)).fetchone()
            ttl = CARD_DETAIL_TTL if revision else self.ttl
            if (row and (not revision or revision == row[3])
                    and 0 <= self.clock() - row[2] < ttl):
                if not isinstance(row[0], str):
                    raise ValueError("详情快照必须为文本")
                data = json.loads(row[0])
                if sha256(row[0].encode()).hexdigest() != row[1] or not _eligible(data):
                    raise ValueError("损坏或不可复用的详情快照")
                self._count("hits")
                return data
        except (sqlite3.Error, ValueError, TypeError, OSError, RecursionError, OverflowError):
            self._count("errors")
        self._count("misses")
        return None

    def save(self, source, url, data, revision=None):
        try:
            key = _key(source, url)
            if not key or not _eligible(data):
                return
            raw = json.dumps(data, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
            payload = raw.encode()
            if len(payload) > 256 * 1024:
                return
            digest = sha256(payload).hexdigest()
            now = self.clock()
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                previous = db.execute("SELECT digest FROM details WHERE key=?", (key,)).fetchone()
                db.execute("""INSERT INTO details VALUES (?,?,?,?,?,?)
                    ON CONFLICT(key) DO UPDATE SET
                    payload=excluded.payload, digest=excluded.digest, last_seen=excluded.last_seen,
                    last_changed=CASE WHEN details.digest=excluded.digest THEN details.last_changed
                                      ELSE excluded.last_changed END""", (key, raw, digest, now, now, now))
                db.execute("""DELETE FROM details WHERE rowid IN
                    (SELECT rowid FROM details ORDER BY last_seen DESC,rowid DESC LIMIT -1 OFFSET ?)""",
                           (self.limit,))
                db.execute("DELETE FROM detail_cards WHERE key=? OR key NOT IN (SELECT key FROM details)", (key,))
                if isinstance(revision, str) and re.fullmatch("[a-f0-9]{64}", revision):
                    db.execute("INSERT INTO detail_cards VALUES (?,?,?)", (key, revision, digest))
            self._count("new" if not previous else "unchanged" if previous[0] == digest else "changed")
        except (sqlite3.Error, ValueError, TypeError, OSError, RecursionError, OverflowError):
            self._count("errors")
