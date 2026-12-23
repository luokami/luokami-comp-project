"""复用本次详情页已经加载的图片。缓存仅保存图片和精确挂牌、资产键的摘要。"""
from contextlib import closing, contextmanager
from email.utils import parsedate_to_datetime
from hashlib import sha256
from pathlib import Path
import re
import sqlite3
import threading
import time
from urllib.parse import urlsplit

from . import config, request_log
from .source_sync import _safe_url

_MAX_BYTES = 2 * 1024 * 1024
_MAX_CACHE_BYTES = 5 * 1024 ** 3  # 原图和截图共用的图片净字节，不含 SQLite 页和索引。
_TTL = 6 * 3600
_local = threading.local()


def _same_gallery(current, requested):
    """Keep the exact listing scope while allowing CBRE's canonical category URL."""
    try:
        actual, expected = urlsplit(current), urlsplit(requested)
        if (actual.scheme != "https" or expected.scheme != "https"
                or actual.username is not None or expected.username is not None
                or actual.netloc.lower().removeprefix("www.") != expected.netloc.lower().removeprefix("www.")
                or (actual.query, actual.fragment) != (expected.query, expected.fragment)):
            return False
        left, right = actual.path.rstrip("/"), expected.path.rstrip("/")
        if left == right:
            return True
        if expected.hostname not in ("www.cbre.com", "cbre.com"):
            return False
        pattern = r"^(/properties/properties-for-(?:lease|sale))/(?:commercial-space|office)/details/([\w-]+)(/.*)?$"
        a, b = re.fullmatch(pattern, left, re.I), re.fullmatch(pattern, right, re.I)
        return bool(a and b and tuple((s or "").casefold() for s in a.groups())
                    == tuple((s or "").casefold() for s in b.groups()))
    except (TypeError, ValueError):
        return False


def _path():
    root = Path(config.DATA_DIR)
    if str(config.DB_PATH) != ":memory:" and Path(config.DB_PATH).parent == root:
        return root / "listing_images.sqlite3"


def _key(listing, src):
    if (not request_log.source_of(listing) or not listing.startswith("https://")
            or not isinstance(src, str) or not src.startswith("https://")
            or not _safe_url(listing) or not _safe_url(src)):
        return None
    # 不合并同楼不同挂牌、不同图片变体或不同查询参数。
    return sha256(f"v1\0{listing}\0{src}".encode()).digest()


def _ttl(headers):
    headers = {k.lower(): v.lower() for k, v in headers.items()}
    control = headers.get("cache-control", "")
    if (re.search(r"no-store|no-cache|private", control)
            or re.search(r"cookie|authorization|\*", headers.get("vary", ""))
            or "no-cache" in headers.get("pragma", "")):
        return 0
    age = max(0, int(headers.get("age", "0")))
    limit = re.search(r"\bmax-age\s*=\s*(\d+)", control)
    if limit:
        return min(_TTL, int(limit[1]) - age)
    if "expires" in headers:
        try:
            expires = parsedate_to_datetime(headers["expires"]).timestamp()
            return min(_TTL, expires - time.time())
        except (TypeError, ValueError, OverflowError, OSError):
            return 0
    # 无明确新鲜期的图片只短暂保留，足够本轮详情和照片步骤复用。
    return 300 - age


def forget(listing, src):
    try:
        path = _path()
        if path and path.is_file():
            with closing(sqlite3.connect(path, timeout=.05)) as db, db:
                key = _key(listing, src)
                if key:
                    db.execute("DELETE FROM images WHERE key IN (?,?)", (key, _rendered_key(key)))
    except Exception:
        pass


def _rendered_key(key):
    return sha256(b"rendered-v1\0" + key).digest()


def get_rendered(listing, src):
    """单图截图独立标记，取用时仍需要执行渲染图像质量检查。"""
    return get(listing, src, rendered=True)


def get(listing, src, *, rendered=False):
    try:
        path = _path()
        key = _key(listing, src)
        if not key or not path or not path.is_file():
            return None
        if rendered:
            key = _rendered_key(key)
        now = time.time()
        with closing(sqlite3.connect(path, timeout=.05)) as db:
            row = db.execute("SELECT body, digest FROM images WHERE key=? AND stored<=? AND expires>? "
                             "AND length(body) BETWEEN 8000 AND ?", (key, now, now, _MAX_BYTES)).fetchone()
        if row and sha256(row[0]).digest() == row[1]:
            return row[0]
    except Exception:
        pass  # 本地缓存损坏、占用或不可写不改变正常采集。
    return None


def _supported(body):
    return 8000 <= len(body) <= _MAX_BYTES and (
        body.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF8"))
        or (body.startswith(b"RIFF") and body[8:12] == b"WEBP"))


def _trim(db):
    # 已占用的数据库页是净图片大小的上界。容量仍充足时无需遍历任何图片。
    pages = db.execute("PRAGMA page_count").fetchone()[0] - db.execute("PRAGMA freelist_count").fetchone()[0]
    if pages * db.execute("PRAGMA page_size").fetchone()[0] <= _MAX_CACHE_BYTES:
        return
    # 接近限额时只扫描长度索引，不读图片内容。
    size = db.execute("SELECT coalesce(sum(length(body)),0) FROM images INDEXED BY images_meta").fetchone()[0]
    if size <= _MAX_CACHE_BYTES:
        return
    evict = []
    for rowid, length in db.execute(
            "SELECT rowid, length(body) FROM images INDEXED BY images_meta ORDER BY stored, rowid"):
        evict.append((rowid,))
        size -= length
        if size <= _MAX_CACHE_BYTES:
            break
    db.executemany("DELETE FROM images WHERE rowid=?", evict)


def put(listing, src, body, headers, *, rendered=False):
    try:
        path = _path()
        key = _key(listing, src)
        if not key or not path:
            return
        if not isinstance(headers, dict):
            if headers.url != src:
                return forget(listing, src)
            headers = headers.headers
        ttl = _ttl(headers)
        if ttl <= 0 or not _supported(body):
            return forget(listing, src)
        with closing(sqlite3.connect(path, timeout=.05)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS images (
                key BLOB PRIMARY KEY, stored REAL, expires REAL, digest BLOB, body BLOB)""")
            db.execute("CREATE INDEX IF NOT EXISTS images_meta ON images(stored, length(body))")
            db.execute("CREATE INDEX IF NOT EXISTS images_expiry ON images(expires)")
            db.execute("DELETE FROM images WHERE key=?", (key if rendered else _rendered_key(key),))
            # 拿到写锁后取时间，避免并发写入时把先提交的图片判为来自未来。
            now = time.time()
            db.execute("DELETE FROM images WHERE expires<=?", (now,))
            db.execute("DELETE FROM images WHERE stored>?", (now,))
            db.execute("INSERT OR REPLACE INTO images VALUES (?,?,?,?,?)",
                       (_rendered_key(key) if rendered else key, now, now + ttl, sha256(body).digest(), body))
            _trim(db)
        return True
    except Exception:
        pass


def _eligible(info):
    return (isinstance(info, dict) and info.get("address")
            and info.get("status") in (None, "pass") and info.get("http_status") in (None, 200)
            and isinstance(info.get("photo_urls"), list)
            and not any(info.get(k) for k in ("blocked", "gone", "not_found", "unverified_address",
                                             "identity_conflict", "requires_verification", "auth_required",
                                             "is_campus", "shared_gallery", "retryable")))


def _variant(src):
    # 仅忽略数字宽高。路径、域名、签名外的其他参数、顺序及片段均需完全一致。
    parsed = urlsplit(src)
    query = "&".join(part for part in parsed.query.split("&")
                     if not re.fullmatch(r"(?:w|h|width|height)=[1-9][0-9]{1,4}", part, re.I))
    return parsed._replace(query=query).geturl()


def _matches(listing, requests, expected):
    if expected is None:
        return [(src, src) for src in requests]
    wanted = list(dict.fromkeys(src for src in expected if _key(listing, src)))
    matches = [(src, src) for src in wanted if src in requests]
    if len(matches) < min(8, len(wanted)):
        variants = {}
        for src in requests:
            if _key(listing, src):
                variants.setdefault(_variant(src), src)
        for url in wanted:
            if url not in requests and (src := variants.get(_variant(url))):
                matches.append((url, src))
    # currentSrc / src / data-src 可能都指向同一个实际响应，只读一次。
    seen = set()
    result = []
    for url, src in matches:
        if src not in seen:
            result.append((url, src))
            seen.add(src)
    return result


def _read_body(request, response, headers):
    try:
        length = int(headers.get("content-length", 0))
        if not length:
            length = request.sizes()["responseBodySize"]
        if 8000 <= length <= _MAX_BYTES:
            body = response.body()
            if _supported(body):
                return body
    except Exception:
        pass  # 浏览器有时已释放响应体，但原页仍有可用单图。


def _capture(page, listing, missing, deadline):
    """不导航、不点开图库，只截当前视口可见、公开可缓存的已加载单图。"""
    from .steps.listing_photo_capture import _IMAGE_STATE, _loaded, listing_access, browser

    def allowed():
        if browser.stop_requested() or time.monotonic() >= deadline or not _same_gallery(page.url, listing):
            return False
        text = page.locator("body").inner_text(timeout=300)[:900]
        return not listing_access.check_access("listing", 200, "", text)

    if not allowed():
        return {}
    images = page.locator("img")
    loaded = images.evaluate_all("els => els.slice(0, 200).map(el => el.currentSrc || el.src)")
    result = {}
    attempts = 0
    for i, src in enumerate(loaded):
        if src not in missing or src in result:
            continue
        if attempts >= 3 or not allowed():
            break
        try:
            image = images.nth(i)
            state = image.evaluate(_IMAGE_STATE, timeout=300)
            if not _loaded(state) or not state.get("uncovered") or state.get("src") != src:
                continue
            attempts += 1
            body = image.screenshot(type="png", timeout=650, animations="disabled")
            if (_supported(body) and image.evaluate(_IMAGE_STATE, timeout=300) == state
                    and allowed()):
                result[src] = body
        except Exception:
            continue
    return result if result and allowed() else {}


class _Gallery:
    def __init__(self, url):
        self.url = url
        self.pending = {}
        self.images = {}
        self.expected = {}

    def attach(self, page):
        requests = {}

        def finished(request):
            try:
                if (request.resource_type == "image" and request.frame == page.main_frame
                        and (len(requests) < 300 or request.url in requests) and request.url.startswith("https://")):
                    requests[request.url] = request
            except Exception:
                pass

        page.on("requestfinished", finished)
        self.pending[page] = (finished, requests)

    def take(self, page):
        entry = self.pending.pop(page, None)
        if not entry:
            return
        callback, requests = entry
        page.remove_listener("requestfinished", callback)
        if not _same_gallery(page.url, self.url):
            return
        expected = self.expected.pop(page, None)
        if expected == []:
            return
        # 只读取详情页已完成的相册请求，避免广告和装饰图先占满八张预算。
        deadline = time.monotonic() + .8
        missing = {}
        for url, src in _matches(self.url, requests, expected):
            if len(self.images) >= 8 or time.monotonic() >= deadline:
                break
            try:
                if not _key(self.url, src):
                    continue
                request = requests[src]
                response = request.response()
                if response.status != 200 or response.url != src:
                    if response.status != 304:
                        forget(self.url, url)
                    continue
                headers = response.headers
                if _ttl(headers) <= 0:
                    forget(self.url, url)
                    continue
                body = _read_body(request, response, headers)
                if body:
                    self.images[url] = body, headers, False
                elif (expected and headers.get("content-type", "").split(";")[0].lower()
                      in ("image/png", "image/webp", "image/jpeg", "image/gif", "image/avif")):
                    missing[src] = url, headers
            except Exception:
                continue
        if missing and len({body for body, _, _ in self.images.values()}) < 3:
            for src, body in _capture(page, self.url, missing, time.monotonic() + 2).items():
                url, headers = missing[src]
                self.images[url] = body, headers, True

    def save(self, info):
        if not _eligible(info) or not info["photo_urls"]:
            return
        saved = [0, 0]
        for src, (body, headers, rendered) in self.images.items():
            if src in info["photo_urls"] and put(self.url, src, body, headers, rendered=rendered):
                saved[int(rendered)] += 1
        request_log.record_event(stage="photo_preload", url=self.url, source=request_log.source_of(self.url),
                                 candidate_count=len(info["photo_urls"]), saved_count=sum(saved),
                                 origin_original=saved[0], origin_rendered=saved[1], attempt=0,
                                 outcome="success" if sum(saved) else "miss")


@contextmanager
def collect(listing_url):
    previous = getattr(_local, "gallery", None)
    gallery = _Gallery(listing_url)
    _local.gallery = gallery
    try:
        yield gallery
    finally:
        _local.gallery = previous
        for page, (callback, _) in list(gallery.pending.items()):
            try:
                page.remove_listener("requestfinished", callback)
            except Exception:
                pass
        gallery.pending.clear()
        gallery.expected.clear()
        gallery.images.clear()


def watch(page):
    gallery = getattr(_local, "gallery", None)
    if gallery:
        try:
            gallery.attach(page)
        except Exception:
            pass
    return page


def expect(page, info):
    """在 safe_close 之前声明本页实际提取的挂牌相册；最终保存仍需复核完整详情。"""
    gallery = getattr(_local, "gallery", None)
    if gallery:
        try:
            if page in gallery.pending:
                gallery.expected[page] = list(info["photo_urls"]) if _eligible(info) else []
        except Exception:
            pass


def before_close(page):
    gallery = getattr(_local, "gallery", None)
    if gallery:
        try:
            gallery.take(page)
        except Exception:
            pass
