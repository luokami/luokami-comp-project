"""单独存放短时有效的挂牌详情，供后续任务按原始资料重新核查。"""
from contextlib import closing
from hashlib import sha256
import json
import re
import sqlite3
from threading import Lock
import time
from urllib.parse import unquote_plus, urlsplit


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
            return db
        except Exception:
            db.close()
            raise

    def get(self, source, url):
        try:
            key = _key(source, url)
            if not key:
                return None
            with closing(self._connect()) as db:
                row = db.execute("SELECT payload,digest,last_seen FROM details WHERE key=?", (key,)).fetchone()
            if row and 0 <= self.clock() - row[2] < self.ttl:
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

    def save(self, source, url, data):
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
            self._count("new" if not previous else "unchanged" if previous[0] == digest else "changed")
        except (sqlite3.Error, ValueError, TypeError, OSError, RecursionError, OverflowError):
            self._count("errors")
