"""复用列表留档截图中的可见卡片。只在当前列表读取线程内短暂保留裁图。"""
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from threading import local
import time

from PIL import Image

from . import card_photo, config
from .addrutil import CITY_STATE_ZIP, listing_parts, same_building, unit_key

_tls = local()
PAGE_LIMIT = 12
_LAYOUT = r"""
body => {
    // 截图前后以同一可见容器、精确链接和正文核对。绝不滚动或点击页面。
    const end = performance.now() + 65;
    const listing = a => a.origin === location.origin &&
        /\/(?:commercial-property|details|listing|lease\/properties|lease-listing)\/|^\/properties\/[\w-]+-lease\/$|^\/[a-z]{2}\/[\w-]+\/\d{3,}(?:-|\/|$)/i.test(a.pathname);
    // 只复用已显示的主图像素。不同链接、遮挡、轮播切换和推荐区域均不作为挂牌图。
    const mainPhoto = (el, a, card) => {
        if (!el.querySelector("img") ||
            el.closest('aside,[class*="recommend" i],[class*="similar" i],[class*="related" i]')) return;
        let photo;
        for (const img of el.querySelectorAll("img")) {
            const r = img.getBoundingClientRect();
            if (r.width < 210 || r.height < 120) continue;
            const s = getComputedStyle(img);
            if (s.visibility !== "visible" || s.display === "none" || s.opacity === "0") continue;
            const link = img.closest("a[href]"), src = img.currentSrc || img.src;
            if (photo || (link && link.href !== a.href) || !img.complete ||
                img.naturalWidth < 320 || img.naturalHeight < 150 ||
                !/^https:\/\//i.test(src) || src.length > 2048 || s.opacity !== "1" || s.filter !== "none" ||
                /placeholder|no[-_ ]?(image|photo)|logo|avatar|floor.?plan|broker|agent[-_ ]?photo/i.test(src+" "+img.alt) ||
                r.left < card.left || r.top < card.top || r.right > card.right || r.bottom > card.bottom) return;
            for (const x of [.06,.25,.5,.75,.94]) for (const y of [.06,.25,.5,.75,.94]) {
                if (document.elementFromPoint(r.left + x*r.width, r.top + y*r.height) !== img) return;
            }
            photo = {src, rect:[Math.ceil(r.left),Math.ceil(r.top),Math.floor(r.right),Math.floor(r.bottom)]};
        }
        return photo;
    };
    const result = new Map(), rejected = new Set();
    const w = innerWidth, h = innerHeight;
    for (const a of [...body.querySelectorAll("a[href]")].slice(0, 600)) {
        if (performance.now() > end || result.size >= 20) break;
        if (!listing(a) || a.protocol !== "https:" || a.search || a.hash ||
            a.username || a.password || rejected.has(a.href) ||
            a.closest('nav,footer,header,form,aside,[class*="recommend" i],[class*="similar" i],[class*="related" i]')) continue;
        let best = null;
        // 链接可能是卡片本身、外层包装或卡片中的标题。
        for (let el = a, i = 0; el && i < 8 && el !== body; el = el.parentElement, ++i) {
            if (el.matches("main,nav,footer,form,ul,ol,[role=list]") || performance.now() > end) break;
            const r = el.getBoundingClientRect();
            if (r.width > 1050 || r.height > 850) break;
            if (r.width < 180 || r.height < 70 || r.left < 0 || r.top < 0 ||
                r.right > w || r.bottom > h) continue;
            if ([...el.querySelectorAll("a[href]")].some(b => listing(b) && b.href !== a.href)) break;
            if (el.querySelector("input:not([type=hidden]),textarea,iframe,[contenteditable=true]")) break;
            const t = (el.innerText || "").trim();
            if (!t || t.length > 1500 || !/\d+\S*\s+\w/.test(t)) continue;
            if (best && t === best.text && (best.photo || !el.querySelector("img"))) continue;
            // 滚动区裁切、浮动遮罩或地图覆盖时不使用不完整卡片。
            if ([.08, .5, .92].some(x => [.08, .5, .92].some(y =>
                !el.contains(document.elementFromPoint(r.left + x*r.width, r.top + y*r.height))))) continue;
            best = {url:a.href, text:t, photo:mainPhoto(el, a, r), rect:[Math.ceil(r.left), Math.ceil(r.top),
                Math.floor(r.right), Math.floor(r.bottom)]};
            if (el.matches("article,li,cui-card,[role=listitem],[data-listing-id]")) break;
        }
        if (!best) continue;
        if (result.has(a.href) && JSON.stringify(result.get(a.href)) !== JSON.stringify(best)) {
            result.delete(a.href);
            rejected.add(a.href);
        } else result.set(a.href, best);
    }
    return {w,h,cards:[...result.values()]};
}
"""


def _matches(address, text):
    if not listing_parts(address):
        return False
    lines = [line.strip(" ,|") for line in text.splitlines() if line.strip()]
    found = []
    for i, line in enumerate(lines):
        if i and CITY_STATE_ZIP.fullmatch(line):
            line = lines[i - 1] + ", " + line
        if listing_parts(line):
            found.append(line)
    return (bool(found) and all(same_building(address, a) and unit_key(address) == unit_key(a)
                                for a in found))


def missing(key, card):
    """暂存解析器明确缺地址的卡片。整页校验结束前不提交。"""
    holder = getattr(_tls, "cards", None)
    if holder is None or not key or not isinstance(card.get("url"), str) or not card["url"]:
        return
    url = card["url"]
    text = str(card.get("text") or "").strip()[:1500]
    if url in holder.unresolved and holder.unresolved[url] != (key, text):
        holder.unresolved[url] = None  # 同一链接有不同原文时不选取其中一份
    elif len(holder.unresolved) < 80:
        holder.unresolved[url] = (key, text)


def missing_fields(skipped, *, address_only=False):
    if not skipped:
        return {}
    keys = list(dict.fromkeys(skipped))
    return {"skipped_listing_ids": keys, "skipped_count": len(keys),
            **({"rescue_address_only": True} if address_only else {})}


class _Cards:
    def __init__(self):
        self.frame = None
        self.unresolved = {}

    def attach(self, result):
        frame, self.frame = self.frame, None
        unresolved, self.unresolved = self.unresolved, {}
        if (not isinstance(result, dict) or result.get("blocked") or result.get("not_found")
                or result.get("http_status") not in (None, 200) or result.get("empty") or result.get("gone")
                or result.get("page_ok") is False or result.get("cancelled")
                or result.get("requires_verification") or result.get("auth_required")
                or (result.get("status") != "pass" and not result.get("rescue_address_only")
                    and not (result.get("status") == "warn" and result.get("missing_cards")))):
            return
        skipped = set(result.get("skipped_listing_ids") or ())
        parsed = {c.get("listing_url") for c in result.get("candidates") or [] if isinstance(c, dict)}
        pending = {url: data[1] for url, data in unresolved.items()
                   if data and data[0] in skipped and url not in parsed}
        try:
            if not frame:
                return
            layout, path = frame
            if result.get("screenshot") != path:
                return
            wanted = {c["url"]: c for c in layout["cards"]}
            unique = card_photo.unique_urls(layout["cards"]) if any(c.get("photo") for c in wanted.values()) else set()
            matches = []
            for candidate in result["candidates"]:
                item = wanted.get(candidate.get("listing_url"))
                if item and _matches(candidate.get("address", ""), item["text"]):
                    matches.append((candidate, item))
                if len(matches) >= PAGE_LIMIT:
                    break
            rescue = [(None, wanted[url]) for url in pending if url in wanted]
            if not matches and not rescue:
                return
            path = Path(path).resolve()
            if path.parent != Path(config.SHOTS_DIR).resolve() or path.stat().st_size > 12_000_000:
                return
            until = time.monotonic() + .4
            photos = {}
            with Image.open(path, formats=["PNG"]) as screen:
                w, h = layout["w"], layout["h"]
                scale = screen.width / w
                if screen.width * screen.height > 12_000_000 or abs(screen.height - h * scale) > 1:
                    return
                for candidate, item in matches + rescue[:PAGE_LIMIT]:
                    if time.monotonic() > until:
                        break
                    x, y, right, bottom = item["rect"]
                    if not (0 <= x < right <= w and 0 <= y < bottom <= h):
                        continue
                    box = tuple(round(v * scale) for v in item["rect"])
                    crop = screen.crop(box).convert("RGB")
                    crop.thumbnail((1050, 850))
                    buffer = BytesIO()
                    crop.save(buffer, format="JPEG", quality=85)
                    if candidate is None:
                        if buffer.tell() <= 200_000:
                            from .card_rescue import offer_image
                            offer_image(item["url"], item["text"], buffer.getvalue())
                            pending.pop(item["url"], None)
                        continue
                    if buffer.tell() <= 200_000:
                        candidate["_screen_card"] = dict(image=buffer.getvalue(), url=item["url"], text=item["text"])
                    if item["url"] in unique and not result.get("shared_gallery") and not result.get("is_campus"):
                        photo = card_photo.crop_photo(candidate, item, screen, scale)
                        if photo:
                            photos.setdefault(photo["image"], []).append((candidate, photo))
            # 除地址和资产链接外，实际像素相同的多条挂牌也不使用。
            for group in photos.values():
                if len(group) == 1:
                    candidate, photo = group[0]
                    candidate["_listing_card_photo"] = photo
        except Exception:
            pass  # 截图仅作辅助，文件已清理、损坏或 DOM 不完整均不改变原列表结果。
        finally:
            for url, text in pending.items():
                if text:
                    try:
                        from .card_rescue import offer_text
                        offer_text(url, text)
                    except Exception:
                        continue


@contextmanager
def enabled():
    previous = getattr(_tls, "cards", None)
    _tls.cards = cards = _Cards()
    try:
        yield cards
    finally:
        _tls.cards = previous


def _layout(page):
    try:
        return page.locator("body").evaluate(_LAYOUT, timeout=350)
    except Exception:
        return None


def shot(capture, page, tag, **options):
    """沿用原截图函数。禁用时不访问 DOM，不改变截图次数或行为。"""
    cards = getattr(_tls, "cards", None)
    if cards is None:
        return capture(page, tag, **options)
    cards.frame = None
    before = _layout(page)
    path = capture(page, tag, **options)
    if path and isinstance(before, dict) and before.get("cards") and before == _layout(page):
        cards.frame = (before, path)
    return path
