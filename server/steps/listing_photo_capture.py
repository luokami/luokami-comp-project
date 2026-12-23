"""Capture only already-loaded images whose URLs came from this listing's gallery."""
import re
import time
from urllib.parse import parse_qsl, urlsplit

from .. import browser, request_log
from ..photo_pacing import PhotoPacing, cool_down
from ..shared_pacing import SharedPacing
from . import listing_access


_DETAILS = {
    "cbre": r"/properties/.*/details/[\w-]+/|/properties/details/[\w-]+/",
    "crexi": r"/lease/properties/\d+(?:/|$)",
    "loopnet": r"/Listing/[^/]+/\d+(?:/|$)",
    "cityfeet": r"/cont/listing/[^/]+/(?:cs)?\d+(?:/|$)",
    "commercialcafe": r"/commercial-property/",
    "commercialsearch": r"/commercial-property/",
    "officespace": r"/[a-z]{2}/[^/]+/\d+-",
    "cimls": r"^/lease-listing/\d+/office-[A-Za-z0-9_-]+/?$",
    "nai": r"^/properties/[a-z0-9-]+-lease/$",
}
_SIZES = {"width", "height", "w", "h", "quality", "q", "fit", "format", "auto"}
_IMAGE_STATE = """el => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return {src: el.currentSrc || el.src, complete: el.complete,
        width: el.naturalWidth, height: el.naturalHeight,
        uncovered: [[.5,.5], [.1,.1], [.9,.1], [.1,.9], [.9,.9]].every(([x,y]) =>
            document.elementFromPoint(r.left + r.width*x, r.top + r.height*y) === el),
        visible: r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0'};
}"""


def _asset_key(value):
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
                or re.search(r"\.(?:svg|pdf)$", parsed.path, re.I)):
            return None
        query = tuple((k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k.lower() not in _SIZES)
        return parsed.hostname.lower(), parsed.port, parsed.path, query
    except (ValueError, TypeError, AttributeError):
        return None


def _loaded(state):
    size = state.get("width", 0), state.get("height", 0)
    return state.get("complete") and state.get("visible") and max(size) >= 320 and min(size) >= 150


def capture_listing_photos(listing_url, photo_urls, tag, *, limit=3, address="", paced=False):
    """One normal navigation and at most three element captures; no challenge bypass."""
    from . import streetview

    started = time.monotonic()
    paths, page, status, error = [], None, None, ""
    matched, loaded, uncovered = set(), set(), set()
    attempts = 0
    source = request_log.source_of(listing_url)
    try:
        parsed = urlsplit(listing_url)
        if (source not in _DETAILS or parsed.scheme != "https" or parsed.username is not None
                or not re.search(_DETAILS[source], parsed.path, re.I)
                or not re.fullmatch(r"r\d+", tag or "")):
            return []
        wanted = {_asset_key(url) for url in photo_urls if isinstance(url, str)} - {None}
        if not wanted or browser.stop_requested():
            return []
        gate = PhotoPacing(source, SharedPacing(), page=True)
        if not paced:
            # 兼容运行中旧下载器首次按需导入本模块，仍只尝试一次许可。
            gate.remaining = 0
        with gate.acquire(browser.stop_requested, browser.interruptible_sleep) as slot:
            if not slot:
                error = gate.reason if paced else "capture_deferred"
                return []
            capture_started = time.monotonic() if paced else started
            with browser.read_scope(lambda _: None, timeout=22):
                page = browser.new_page_in("chrome_profile_feeds")
                page.set_default_timeout(1500)
                response = listing_access.open_page(page, listing_url, client=browser, wait=0)
                status = getattr(response, "status", None)
                if paced and status in (403, 429):
                    cool_down(slot, listing_access.response_fields(response).get("retry_after"))
                if listing_access.detail_error(source, response) or not listing_access.same_detail(page.url, listing_url):
                    error = "listing_access_denied"
                    return []
                seen = set()
                for turn in range(12):
                    if browser.stop_requested() or time.monotonic() - capture_started >= 22:
                        break
                    text = page.locator("body").inner_text(timeout=1500)[:900]
                    if listing_access.verification_fields(text) or not listing_access.same_detail(page.url, listing_url):
                        error = "verification_required"
                        paths.clear()
                        return []
                    for image in page.locator("img").all()[:200]:
                        if attempts >= min(3, max(0, limit)) or browser.stop_requested() or time.monotonic() - capture_started >= 22:
                            break
                        try:
                            state = image.evaluate(_IMAGE_STATE, timeout=1000)
                            key = _asset_key(state.get("src"))
                            if key in wanted:
                                matched.add(key)
                                if _loaded(state):
                                    loaded.add(key)
                            if key not in wanted or key in seen or not _loaded(state):
                                continue
                            image.scroll_into_view_if_needed(timeout=1000)
                            state = image.evaluate(_IMAGE_STATE, timeout=1000)
                            if (not listing_access.same_detail(page.url, listing_url)
                                    or _asset_key(state.get("src")) != key or not _loaded(state)
                                    or not state.get("uncovered") or browser.stop_requested()):
                                continue
                            uncovered.add(key)
                            attempts += 1
                            seen.add(key)
                            body = image.screenshot(type="png", timeout=1500, animations="disabled")
                            after = image.evaluate(_IMAGE_STATE, timeout=1000)
                            if not listing_access.same_detail(page.url, listing_url):
                                error = "listing_redirected"
                                paths.clear()
                                return []
                            if after != state or browser.stop_requested():
                                continue  # 轮播切换、浮层遮挡或 DOM 复用
                            path = streetview._save_photo(body, tag, len(paths), rendered=True)
                            if path:
                                paths.append(path)
                        except Exception:
                            continue
                    if attempts >= min(3, max(0, limit)):
                        break
                    if turn < 11:
                        browser.interruptible_sleep(0.4)
                if not paths:
                    error = ("no_matching_listing_images" if not matched else "listing_images_not_loaded" if not loaded
                             else "listing_images_occluded" if not uncovered else "invalid_image_capture")
        return paths
    except Exception as exc:
        error = request_log.classify_error(exception=exc) or "capture_failure"
        return paths
    finally:
        if page is not None:
            browser.safe_close(page)
        request_log.record_event(stage="photo_capture", source=source, url=listing_url,
                                 http_status=status, duration_ms=(time.monotonic() - started) * 1000,
                                 outcome="success" if paths else "failure", error_kind=error,
                                 candidate_count=len(matched), attempt=attempts,
                                 valid_count=len(paths), cancelled=browser.stop_requested())
