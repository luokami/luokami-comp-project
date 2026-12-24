"""SOP 输出物：核查结果导出 Excel。

格式对齐用户样例（微信文件《（7个预算 2000 一个月）加洲.xlsx》）：
  列：编码 | 序号 | 地址 | 价格 | 面积 | 中介姓名 | 电话 | 网址 |
      [smarty截图1..N][房源照片1..N][查重截图1..N] | 邮箱 | 数据源
  截图列按本批记录中各类图片的最大数量动态展开：记录里有多少张可用截图
  就导多少张，每张独占一列，不再封顶 4 张，也不会互相重叠。
  主表优先展示挂牌原图及已核实街景，不足三张可用同记录街景补位，明确标注待核实。
  用于补位的街景不计入合格图，余下候选单列工作表。
"""
import mimetypes
import re
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

# Windows 的 mimetypes 默认不认 .webp，openpyxl 保存时会 KeyError: '.webp'
# （设备三实测导出 500）。注册一次，配合 _embed 里把 webp 转 PNG 双保险。
mimetypes.add_type("image/webp", ".webp")

from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.hyperlink import Hyperlink
from PIL import Image as PILImage

from . import config, local_gallery, proxy_runtime, shot_paths, store
from . import browser
from .photo_policy import MIN_APPROVAL_PHOTOS, high_confidence_photo
from .photo_quality import dedupe_photos

COLUMNS = ["编码", "序号", "地址", "价格", "面积/人数", "中介姓名", "电话",
           "网址", "smarty截图", "房源照片", "查重截图", "邮箱", "数据源"]

# 列宽（字符数；Excel 1 字符宽约 7px）
# 每张图片独占一列，列宽按 _IMG_W 留够，图片不会溢出压到下一列。
_IMG_W = 150          # 内嵌图显示宽度（像素）
_IMG_COL_W = 24       # 150px 单图列宽（留余量）
_BASE_WIDTHS = [8, 6, 42, 10, 19, 16, 15, 40]
_TAIL_WIDTHS = [26, 12]   # 邮箱 / 数据源
_ROW_H = 100  # 截图行高（像素换算 pt：px * 0.75）


def _write_area(cell, record: dict) -> None:
    """面积保留可排序数值。只有本套间有面积证据时才标 SF，人数只作展示。"""
    raw = str(record.get("area") or "").strip()
    terms = (record.get("quality") or {}).get("terms") or {}
    sf = terms.get("area_sf")
    if not raw:
        cell.value = "未取得"
    elif re.fullmatch(r"\d+(?:\s*[-–]\s*\d+)?\s*PPL", raw, re.I):
        cell.value = re.sub(r"(?i)\s*PPL$", " 人（网站估算）", raw)
    elif (isinstance(sf, (int, float)) and sf > 0
          and re.fullmatch(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:\s*SF)?", raw, re.I)
          and float(re.sub(r"(?i)[, ]|SF$", "", raw)) == sf):
        cell.value = sf
        fmt = '#,##0' if float(sf).is_integer() else '#,##0.0#####'
        people = str(terms.get("capacity") or "")
        if re.fullmatch(r"\d{1,3}(?:–\d{1,3})?", people):
            cell.number_format = fmt + f'" SF · 约 {people} 人"'
            cell.parent.column_dimensions["E"].width = 32
        else:
            cell.number_format = fmt + '" SF"'
    else:
        # 旧记录缺少套间证据，不能把未核实的数字标成已确认的平方英尺。
        cell.value = raw + "（待核）" if raw.isdigit() else raw


def _price_display(price: str, area: str) -> str:
    """价格列直接写「该套间/该房源一个月多少钱」。
    挂牌价常见 $16.00 SF/YR 这种每英尺单价，甲方看不懂；
    按 面积 × 每英尺单价 ÷ 12 折成月租显示（算不出则保留原文）。"""
    try:
        from .steps.loopnet import monthly_price

        monthly = monthly_price(price, area)
    except Exception:
        monthly = None
    if monthly is None:
        return price or ""
    return f"${monthly:,.0f}/月"


_SOURCE_NAMES = {
    "loopnet": "LoopNet",
    "crexi": "Crexi",
    "cityfeet": "CityFeet",
    "commercialcafe": "CommercialCafe",
    "commercialsearch": "CommercialSearch",
    "officespace": "OfficeSpace",
    "cbre": "CBRE",
    "cimls": "CIMLS",
    "nai": "NAI NorCal",
}


def _source_display(source: str) -> str:
    """数据源列：7 个数据源都要有中文/品牌名（否则导出这列是空的）。"""
    s = (source or "").strip().lower()
    return _SOURCE_NAMES.get(s, s.upper() if s else "")


# maps_review 是未入选视角；只有已确认的目标角度或原有明确选择可自动导出。
# 旧版其他视角只带时间戳，新版还记录经纬度、方向和全景 ID。
_MAP_SHOT = re.compile(r"^r\d+_(?:maps|streetview)(?:_|\.|$)", re.I)
_MIN_PHOTOS = MIN_APPROVAL_PHOTOS
_ORIGINAL = re.compile(r"r\d+_photo(?:_rendered)?\d+\.(?:png|jpe?g|webp|gif)", re.I)
_APPROVED = re.compile(r"r\d+_photo_sv_ok_-?[\d.]+_-?[\d.]+_\d+_[\w-]+_\d+\.(?:png|jpe?g|webp)", re.I)
_STREET_VIEW = re.compile(
    r"r\d+_(?:maps(?:_retry)?|streetview)_"
    r"(?:-?[\d.]+_-?[\d.]+_\d+_[\w-]+_)?\d+\.png", re.I)


def is_street_photo(name: str) -> bool:
    return bool(_STREET_VIEW.fullmatch(name) or re.fullmatch(
        r"r\d+_(?:photo_sv[\w.\-]*|maps_review_-?[\d.]+_-?[\d.]+_\d+_[\w-]+_\d+)\.(?:png|jpe?g|webp)", name, re.I))


@dataclass
class _ImageReport:
    pending: list = field(default_factory=list)
    shown_pending: list = field(default_factory=list)
    other: list = field(default_factory=list)
    matched: set = field(default_factory=set)
    excluded: int = 0
    missing: int = 0
    foreign: int = 0
    errors: int = 0
    duplicates: int = 0
    unreadable: int = 0


def _classify_shots(screenshots: list, street_export=None, *, report=None, record_id=None,
                    archived=(), strict=False) -> tuple:
    """按记录顺序保留网页中的图片，每个文件只导一次，排除地图错误页。"""
    smarty, photos, oc = [], [], []
    report = report or _ImageReport()
    seen = set()
    for p in screenshots or []:
        if not p or not isinstance(p, (str, Path)):
            continue
        path = Path(p)
        if path in seen:
            report.duplicates += 1
            continue
        seen.add(path)
        low = path.name.lower()
        owner = re.match(r"^r(\d+)_", low)
        if owner and (strict or record_id is not None) and int(owner[1]) != record_id and path.name not in archived:
            report.foreign += 1
            continue
        chosen = is_street_photo(low) and isinstance(street_export, dict) and path.name in street_export
        if chosen and street_export[path.name] is not True:
            report.excluded += 1
            continue
        if not path.is_file() or (strict and path.is_symlink()):
            report.missing += 1
            continue
        if strict and (chosen or _ORIGINAL.fullmatch(low) or _APPROVED.fullmatch(low)
                       or path.name in report.matched):
            try:
                with PILImage.open(path) as image:
                    image.load()
            except Exception:
                report.unreadable += 1
                continue
            photos.append(str(path))
        elif strict and is_street_photo(low):
            report.pending.append(str(path))
        elif chosen:
            photos.append(p)
        elif "_maps_review_" in low:
            if is_street_photo(low):
                report.pending.append(p)
            else:
                report.errors += 1
        elif _MAP_SHOT.match(low):
            if _STREET_VIEW.fullmatch(low):
                photos.append(p)
            else:
                report.errors += 1
        elif not strict and "_photo_sv" in low:
            photos.append(p)
        elif "smarty" in low:
            smarty.append(p)
        elif "opencorp" in low:
            oc.append(p)
        elif strict:
            report.other.append(p)
        else:
            # photo* 以及任何未归类的可用截图都落到房源照片区，保证全导。
            photos.append(p)
    # 主表中已入选的街景按像素去掉副本，不能再用同机位或画面相似度合并不同朝向。
    # 挂牌原图仍择优保留高清版本，两类图片按原记录中的位置交错展示。
    street = [p for p in photos if is_street_photo(Path(p).name)]
    if street:
        keep = set(street if strict else dedupe_photos(street, exact_only=True))
        keep.update(dedupe_photos([p for p in photos if p not in street]))
        unique = [p for p in photos if p in keep]
        if strict:
            unique = dedupe_photos(unique, exact_only=True)
    else:
        unique = dedupe_photos(photos)
    report.duplicates += len(photos) - len(unique)
    if report.pending:
        # 先放主表照片，同一张图不能同时提示“已入选”和“待复核”。
        distinct = dedupe_photos([*unique, *report.pending], exact_only=True)
        pending = [p for p in distinct if p not in unique]
        report.duplicates += len(report.pending) - len(pending)
        report.pending = pending
    return smarty, unique, oc


def _confirmed_views(record, archived):
    """仅从同址、同挂牌的已核查证据恢复明确匹配的编号，禁止按顺序或最佳视角猜测。"""
    verification = (record.get("quality") or {}).get("verification")
    if (not isinstance(verification, dict) or not record.get("address") or not record.get("listing_url")
            or any(verification.get(k) != record.get(k) for k in ("address", "listing_url"))):
        return []
    street = verification.get("street")
    if not isinstance(street, dict) or street.get("status") != "pass":
        return []
    detail = street.get("detail")
    if not isinstance(detail, dict):
        return []
    matched, files = detail.get("matched_views"), detail.get("view_files")
    if not isinstance(matched, list) or not isinstance(files, dict):
        return []
    paths = [files.get(str(i)) for i in matched if type(i) is int and i > 0]
    # 核查快照可能来自旧电脑；只认当前记录已有路径或经本机截图目录校验的文件。
    existing = {Path(p).name: p for p in record.get("screenshots") or [] if isinstance(p, str)}
    local = shot_paths.local_shots(record.get("id"), paths, config.SHOTS_DIR, archived)
    by_name = {Path(p).name: p for p in local}
    by_name.update(existing)
    trusted = _automatic_street_names(dict(record, screenshots=list(by_name.values())))
    return [by_name[Path(p).name] for p in paths if isinstance(p, str)
            and Path(p).name in by_name and Path(p).name in trusted]


def _record_images(record, report, *, strict):
    quality = record.get("quality") or {}
    archived = quality.get("archived_shots")
    archived = archived if isinstance(archived, (tuple, list)) else ()
    shots = list(record.get("screenshots") or [])
    if strict:
        matched = _confirmed_views(record, archived)
        report.matched.update(Path(p).name for p in matched)
        shots.extend(p for p in matched if p not in shots)
    views = street_view_choices(dict(record, screenshots=shots))
    saved = quality.get("street_export") or {}
    choices = {name: chosen for name, chosen in views.items()
               if chosen or name in saved or _APPROVED.fullmatch(name) or not strict}
    return _classify_shots(shots, choices, report=report,
                           record_id=record.get("id"), archived=archived, strict=strict)


def qualifying_photos(record: dict) -> list[str]:
    """本记录可读且不同的房源原图和已核实街景，与通过记录主表使用同一口径。"""
    return _record_images(record, _ImageReport(), strict=True)[1]


def _automatic_street_names(record):
    """文件与判定必须一一绑定，旧好图不受另一轮遮挡图的判断影响。"""
    available = {Path(p).name for p in record.get("screenshots") or [] if isinstance(p, str)}
    selected = {name for name in available if _APPROVED.fullmatch(name)}
    quality = record.get("quality") or {}
    verification = quality.get("verification") or {}
    if any(verification.get(k) not in (None, record.get(k)) for k in ("address", "listing_url")):
        return set()
    street = verification.get("street") or {}
    detail = street.get("detail") or {}
    bound = (all(record.get(k) and verification.get(k) == record.get(k)
                 for k in ("address", "listing_url")) and street.get("status") == "pass"
             and detail.get("conclusion") in (None, "pass"))
    expected = re.match(r"^\s*(\d+)\s", record.get("address") or "")
    observed = str(detail.get("visible_number") or "").strip()
    conflict = (street.get("status") == "fail" or detail.get("conclusion") in ("suspect", "reject")
                or detail.get("listing_use") == "non_office"
                or bool(expected and observed.isdecimal() and observed != expected[1]))
    files, choices = detail.get("view_files") or {}, quality.get("street_export") or {}
    picked = detail.get("matched_views", detail.get("valid_views"))
    picked = {i for i in picked if type(i) is int and i > 0} if isinstance(picked, list) else set()
    checks = {}
    for check in detail.get("view_checks") or []:
        if isinstance(check, dict) and type(check.get("view")) is int:
            checks.setdefault(check["view"], []).append(check)
    for name in available:
        linked = [int(i) for i, p in files.items() if str(i).isdigit() and int(i) > 0
                  and isinstance(p, str) and Path(p).name.replace("_maps_review_", "_photo_sv_ok_")
                  == name.replace("_maps_review_", "_photo_sv_ok_")]
        rejected = conflict and bool(linked)
        for index in linked:
            items = checks.get(index, [])
            if items:
                number = str(items[0].get("number") or "").strip()
                if (len(items) != 1 or items[0].get("scene") != "facade"
                        or (expected and number.isdecimal() and number != expected[1])):
                    rejected = True
        if rejected:
            selected.discard(name)
        elif bound and any(i in picked for i in linked) and is_street_photo(name):
            selected.add(name)
    return {name for name in selected if choices.get(name) is not False}


def automatic_street_views(record):
    """只自动选已确认属于目标楼的角度，不能仅凭画面里有一栋楼。"""
    return _automatic_street_names(record) if record.get("conclusion") == "通过" else set()


def street_view_choices(record):
    """网页默认勾选与导出采用同一组已确认角度，保留已有明确选择。"""
    quality = record.get("quality") or {}
    automatic = _automatic_street_names(record)
    saved = quality.get("street_export") or {}
    return {Path(p).name: saved.get(Path(p).name,
                Path(p).name in automatic)
            for p in record.get("screenshots") or []
            if isinstance(p, str) and is_street_photo(Path(p).name)}


def _display_images(record, report):
    """自动展示目标楼有效角度，图片不足不能靠道路、遮挡图补数。"""
    return _record_images(record, report, strict=True)


def display_photos(record: dict) -> list[str]:
    """展示已确认目标角度与原图，不修改核验结论或原有明确选择。"""
    return _display_images(record, _ImageReport())[1]


def _embed(ws, col_idx: int, row_idx: int, img_path: str) -> bool:
    """把图片内嵌到 (row_idx, col_idx) 单元格，等比缩放到 _IMG_W 宽。
    一张图一个独立列，不再做列内像素偏移，天然不会叠在图/列上。"""
    if not img_path or not Path(img_path).is_file():
        ws.cell(row=row_idx, column=col_idx, value="截图文件缺失")
        return False
    try:
        # openpyxl 对 webp 会转 PNG 数据，但 media 文件仍叫 .webp，
        # 保存时查 mimetypes '.webp' 抛 KeyError（Windows 实测导出 500）。
        # 这里先把 webp 转成真正的 PNG 再内嵌，扩展名和数据一致。
        if Path(img_path).suffix.lower() == ".webp":
            from io import BytesIO
            with PILImage.open(img_path) as im:
                buf = BytesIO()
                im.convert("RGB").save(buf, format="PNG")
                buf.seek(0)
            img = XLImage(buf)
            img._webp_buf = buf  # 持有引用，避免 save 前被回收
        else:
            # XLImage 默认只读图片头，截断的 JPEG 仍会被写入工作簿。
            with PILImage.open(img_path) as im:
                im.load()
            img = XLImage(img_path)
        ratio = min(_IMG_W / img.width, 96 / max(img.height, 1))
        img.width = int(img.width * ratio)
        img.height = int(img.height * ratio)
        img.anchor = f"{get_column_letter(col_idx)}{row_idx}"
        ws.add_image(img)
        return True
    except Exception:
        ws.cell(row=row_idx, column=col_idx, value="截图加载失败")
        return False


def _image_layout(records: list, *, reports=None, require_photos=False, excluded=None) -> tuple:
    """按本批记录的最大图片数动态生成图片列。

    一类图一个独立列组：smarty照片1..N / 房源照片1..N / 查重截图1..N。
    每张图独占一列，列宽统一 _IMG_COL_W，因此永远不会叠在一起。
    """
    groups = []
    kept = []
    n_other = 0
    for r in records:
        report = _ImageReport()
        group = (_display_images(r, report) if r.get("conclusion") == "通过"
                 else _record_images(r, report, strict=False))
        if require_photos and not group[1]:
            if excluded is not None:
                excluded.append(r.get("id"))
            continue
        kept.append(r)
        groups.append(group)
        n_other = max(n_other, len(report.other))
        if reports is not None:
            reports.append(report)
    if require_photos:
        records[:] = kept
    n_sm = max([len(g[0]) for g in groups] + [1])
    n_ph = max([len(g[1]) for g in groups] + [1])
    n_oc = max([len(g[2]) for g in groups] + [1])

    headers = (COLUMNS[:8]
               + [f"smarty截图{k + 1}" for k in range(n_sm)]
               + [f"房源照片{k + 1}" for k in range(n_ph)]
               + [f"查重截图{k + 1}" for k in range(n_oc)]
               + COLUMNS[11:] + ["图片说明"] + [f"其他截图{k + 1}" for k in range(n_other)])
    widths = (_BASE_WIDTHS
              + [_IMG_COL_W] * (n_sm + n_ph + n_oc)
              + _TAIL_WIDTHS + [44] + [_IMG_COL_W] * n_other)

    sm_start = 9
    ph_start = sm_start + n_sm
    oc_start = ph_start + n_ph
    email_col = oc_start + n_oc
    source_col = email_col + 1
    return groups, headers, widths, sm_start, ph_start, oc_start, email_col, source_col


_BACKFILL_LOCK = threading.Lock()
_BACKFILL_STATE = {"running": False, "done": 0, "total": 0, "stop": False,
                   "mode": "", "ok": 0, "results": []}


def backfill_status() -> dict:
    """后台补图进度（/api/export 挂起前前端可轮询 /api/photo-backfill-status）。"""
    return {**_BACKFILL_STATE, "results": list(_BACKFILL_STATE["results"])}


def _bprint(msg: str) -> None:
    """后台线程安全打印：GBK 等控制台下 ✓/✗ 可能触发 UnicodeEncodeError
    直接打断补图线程（表现为「提示结束了一堆没补」），这里兜底转义。"""
    try:
        print(msg, flush=True)
    except Exception:
        try:
            print(msg.encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:
            pass


def _paced_detail(url, recovery, reasons):
    """同批次共享主流程的站点、厂商间隔；受限来源本轮停止，不等待长冷却。"""
    from .pipeline import FEEDS
    from .source_reads import detail_key

    host = (urlsplit(url).hostname or "").removeprefix("www.")
    source = next((key for key, (_, _, domain) in FEEDS.items() if host == domain), "")
    if not source or source == "cbre":
        return {}
    feed = FEEDS[source][0]
    opts = {"_scheduled": True} if source == "loopnet" else {}
    with closing(recovery.scheduled(source, lambda: feed.fetch_broker_info(url, **opts), _cancelled,
                                    prepare_read=feed.read_delay if source == "loopnet" else None,
                                    cache_key=detail_key(url), optional=True)) as reader:
        deadline = time.monotonic() + 15
        while not _cancelled():
            try:
                pause = next(reader)
            except StopIteration as done:
                info = done.value or {}
                if info.get("blocked"):
                    reasons.append("来源受限，本轮停用")
                elif info.get("gone") or info.get("not_found"):
                    reasons.append("原挂牌已失效")
                elif info.get("shared_gallery") or info.get("is_campus"):
                    reasons.append("共享图集未确认归属")
                return info
            if pause.resume_at > deadline or time.monotonic() >= deadline:
                reasons.append("来源处于冷却或排队中")
                break
            while time.monotonic() < pause.resume_at and not _cancelled():
                time.sleep(max(0, min(.25, pause.resume_at - time.monotonic())))
    return {}


def _backfill_one(r: dict, mode: str, *, recovery=None, reasons=None, allow_streetview=True,
                  network_ready=None) -> list:
    """按 mode 抓一条记录的展示图：source=数据源原图，streetview=街景兜底。"""
    from .steps import streetview

    rid = r["id"]
    reasons = reasons if reasons is not None else []
    tag = f"r{rid}"
    if mode == "source":
        url = (r.get("listing_url") or "").strip()
        if not url:
            reasons.append("缺少挂牌网址")
            return []
        # 已取得的同挂牌原图优先，显式补图也不为 CBRE 重新访问网页或跨源图片。
        src = (r.get("source") or "").strip().lower()
        quality = r.get("quality") or {}
        if any(quality.get(k) for k in ("shared_gallery", "building_source", "is_campus")):
            reasons.append("共享图集未确认归属")
            return []
        if r.get("conclusion") == "通过":
            gap = _MIN_PHOTOS - len(qualifying_photos(r))
            if gap <= 0 or high_confidence_photo(r) or _manual_shortage_photo(r):
                return []
            cached = local_gallery.cached_photos(r, limit=gap)
            if cached:
                reasons.append(f"已复用 {len(cached)} 张本地来源图")
                return cached
        if src == "cbre" or "cbre.com" in url.lower():
            reasons.append("CBRE 暂无新增本地来源图，未重复请求")
            return []
        if network_ready and not network_ready(reasons):
            return []
        try:
            options = {"fetch_detail": lambda u: _paced_detail(u, recovery, reasons)} if recovery else {}
            return streetview.grab_listing_photos(url, tag=tag, address=r.get("address") or "", **options) or []
        except Exception as exc:
            reasons.append(f"原图读取异常（{type(exc).__name__}）")
            return []
    addr = (r.get("address") or "").strip()
    if not addr:
        return []
    # 从新电脑首次导出时也先核对来源。未经证实的街景只写入复核区。
    photos = _backfill_one(r, "source", recovery=recovery, reasons=reasons, network_ready=network_ready)
    quality = r.get("quality") or {}
    if r.get("conclusion") == "通过":
        existing = qualifying_photos(r)
        original = [p for p in existing if _ORIGINAL.fullmatch(Path(p).name)]
        # 不保存原图的重复下载副本（每次下载都会创建新的文件名）。
        additions = []
        for photo in photos:
            if (len(dedupe_photos([*original, *additions, photo])) > len(original) + len(additions)
                    and len(dedupe_photos([*existing, *additions, photo], exact_only=True))
                    > len(existing) + len(additions)):
                additions.append(photo)
        photos = additions
        if not photos and not reasons:
            reasons.append("来源无新增可用原图")
        refs = [*original, *photos]
        if len(refs) >= _MIN_PHOTOS or _cancelled():
            return photos
        # 已有街景候选或人工取舍时，只补原图，避免重复付费或重新选回已排除视角。
        if _has_street_history(r) or any(is_street_photo(Path(p).name) for p in existing):
            reasons.append("已有街景，仅补原图，未重复识图")
            return photos
        if not refs and (r.get("source") or "").lower() != "cbre":
            reasons.append("无原图可用于同楼核对")
            return photos
    else:
        refs = photos
    if not allow_streetview or _has_street_history(r):
        return photos
    if network_ready and not network_ready(reasons):
        return photos
    try:
        result = streetview.check_street_view(
            addr, tag=tag, photos=refs,
            require_original=(r.get("source") or "").lower() not in ("", "cbre"),
            shared_gallery=bool(quality.get("shared_gallery") or quality.get("building_source") or quality.get("is_campus")))
        if result["status"] != "pass":
            reasons.append("街景未能核实")
            _bprint(f"  [街景] #{rid} {result.get('message', '未能确认目标建筑')}")
        return [p for p in [*photos, result.get("screenshot"), *(result.get("extra_shots") or [])] if p]
    except Exception as exc:
        reasons.append(f"街景异常（{type(exc).__name__}）")
        _bprint(f"  [街景] #{rid} 核查异常（{type(exc).__name__}），保留已获取的挂牌原图")
        return photos


def _has_photo(record):
    return any(("_photo" in Path(p).name.lower() or _STREET_VIEW.fullmatch(Path(p).name))
               and Path(p).is_file()
               for p in record.get("screenshots") or [] if p)


def _has_street_history(record):
    quality = record.get("quality") or {}
    verification = quality.get("verification")
    street = verification.get("street") if isinstance(verification, dict) else {}
    detail = street.get("detail") if isinstance(street, dict) else {}
    return bool(quality.get("street_export") or (isinstance(detail, dict) and detail.get("view_files"))) or any(
        is_street_photo(Path(p).name) for p in record.get("screenshots") or [] if p)


def _manual_shortage_photo(record, embedded=None):
    review = (record.get("quality") or {}).get("manual_street") or {}
    if not record.get("reviewed") or review.get("photo_shortage_confirmed") is not True:
        return False
    selected = review.get("selected") or []
    return any(Path(p).name in selected and is_street_photo(Path(p).name)
               and (embedded is None or str(p) in embedded) for p in qualifying_photos(record))


def _needs_photo(record):
    if record.get("conclusion") == "通过":
        if len(display_photos(record)) >= _MIN_PHOTOS or high_confidence_photo(record) or _manual_shortage_photo(record):
            return False
        if _has_street_history(record):
            url = (record.get("listing_url") or "").strip().lower()
            if "cbre.com" in url or (record.get("source") or "").strip().lower() == "cbre":
                return bool(local_gallery.urls(record))
            return bool(url)
        return True
    # 尚待人工确认的街景不算展示图，也不要每次导出都重新调用付费识图。
    return not _has_photo(record) and not any(
        "_maps_review_" in Path(p).name.lower() and Path(p).is_file()
        for p in record.get("screenshots") or [] if p)


def _collection_running():
    from . import address_evidence
    from .pipeline import task_running
    return task_running() or address_evidence.running()


def _cancelled():
    return _BACKFILL_STATE["stop"] or _collection_running()


def _backfill_parallel(records: list, *, allow_streetview=False, network_ready=None) -> None:
    """沿用原入口，单工人逐条补图，不与主任务争用浏览器。"""
    from .source_reads import SourceReads
    from .source_recovery import SourceRecovery

    recovery = SourceRecovery(delays=(), scheduler=SourceReads())
    remaining = {r["id"]: r for r in records if (r.get("address") or "").strip() and _needs_photo(r)}
    total = len(remaining)
    _BACKFILL_STATE.update(total=total, done=0, ok=0, results=[])
    if not total:
        return
    _bprint(f"[导出兜底] {total} 条图片不足，单工人依次补图")
    browser.set_worker_ns("_photo_w1")
    try:
        for rid, original in remaining.items():
            if _cancelled():
                break
            reasons = []
            before = count = 0
            try:
                current = store.get_record(rid)
                if not store.same_photo_record(current, original) or current.get("conclusion") != original.get("conclusion"):
                    reasons.append("记录已变更，跳过")
                else:
                    before = count = len(qualifying_photos(current))
                    if _needs_photo(current) and not _cancelled():
                        paths = _backfill_one(current, "streetview", recovery=recovery, reasons=reasons,
                                              allow_streetview=allow_streetview, network_ready=network_ready)
                        if paths:
                            if store.save_photo_backfill(current, paths):
                                count = len(qualifying_photos(store.get_record(rid)))
                            else:
                                reasons.append("记录或图片已变更，未写回")
            except Exception as exc:
                reasons.append(f"补图异常（{type(exc).__name__}）")
            if count > before:
                _BACKFILL_STATE["ok"] += 1
            _BACKFILL_STATE["done"] += 1
            reason = "已满三张" if count >= _MIN_PHOTOS else "，".join(reasons) or "合格图仍不足三张"
            _BACKFILL_STATE["results"].append(dict(id=rid, before=before, count=count, reason=reason))
            _bprint(f"  [补图] #{rid} {before}→{count} 张，{reason}（已办{_BACKFILL_STATE['done']}/{total}）")
    finally:
        browser.close_current()


def _backfill_worker(records: list, *, allow_streetview=False) -> None:
    """默认仅补原图，只有明确发起街景核实的批次才允许识图。"""
    ready = None

    def network_ready(reasons):
        nonlocal ready
        if _cancelled():
            return False
        if ready is None:
            try:
                ready = bool(proxy_runtime.check_once())
            except Exception:
                ready = False
            if not ready:
                _bprint("[导出兜底] 网络不可用，继续复用本地图片")
        if not ready:
            reasons.append("网络不可用，仅复用本地图片")
        return ready and not _cancelled()

    try:
        if _cancelled():
            return
        # 只有通过记录可从来源缓存补图；其他批次保留原有网络预检。
        if not any(r.get("conclusion") == "通过" for r in records) and not network_ready([]):
            return
        browser.reset_stop()
        _backfill_parallel(records, allow_streetview=allow_streetview, network_ready=network_ready)
    finally:
        _bprint(f"[导出兜底] 后台补图结束（新增合格图的记录 {_BACKFILL_STATE['ok']}"
                f"/{_BACKFILL_STATE['total']}），下次导出直接用现成图。")
        with _BACKFILL_LOCK:
            _BACKFILL_STATE["running"] = False


def start_photo_backfill_async(records: list, *, allow_streetview=False) -> bool:
    """启动后台补图线程。已有线程在跑则返回 False（不重复开）。"""
    with _BACKFILL_LOCK:
        if _BACKFILL_STATE["running"] or _collection_running():
            return False
        _BACKFILL_STATE.update(running=True, done=0, total=0, stop=False,
                               mode="streetview" if allow_streetview else "source", ok=0, results=[])
        try:
            threading.Thread(target=_backfill_worker, args=(records,), kwargs={"allow_streetview": allow_streetview},
                             daemon=True, name="photo-backfill").start()
        except Exception:
            _BACKFILL_STATE["running"] = False
            raise
    return True


def _image_note(record, report, counts, pending, other=0, shown_pending=0, confident=False, manual=False):
    sm, ph, oc = counts
    lines = [f"主表 {sm + ph + oc + other} 张，其中房源照片 {ph} 张"]
    if record.get("conclusion") == "通过" and ph - shown_pending < _MIN_PHOTOS:
        label = "展示不足" if ph < _MIN_PHOTOS else "展示已齐"
        lines.insert(0, "人工勾选街景已确认同楼，无需补足三张" if manual else
                     "高置信同楼街景已核实，符合单张准入条件" if confident
                     else f"{label} {ph}/{_MIN_PHOTOS}，缺{max(0, _MIN_PHOTOS - ph)}张")
        lines.insert(1, f"原图及已核实街景 {ph - shown_pending} 张，待核实街景 {shown_pending} 张")
    if other:
        lines.append(f"其他截图 {other} 张，不计入房源照片")
    if report.pending:
        lines.append(f"未入选街景 {len(report.pending)} 张，未导出")
    if not sm:
        lines.append("无可导出的 Smarty 截图")
    if not oc:
        lines.append(("查重使用同址缓存，" if "同址缓存" in (record.get("step4") or "") else "")
                     + "本条无可导出的查重截图")
    for count, reason in ((report.excluded, "已排除"), (report.foreign, "非本记录，已排除"),
                          (report.missing, "文件缺失"), (report.unreadable, "图片加载失败"),
                          (report.errors, "无效地图截图"), (report.duplicates, "重复图已合并")):
        if count:
            lines.append(f"{reason} {count} 张")
    return "\n".join(lines)


from . import export_history


class NoExportablePhotos(ValueError):
    """选中的记录均没有可实际导出的房源图片。"""


@export_history.serialized
def export_records(records: list, sheet_name: str = "核查通过记录",
                   out_path: str = "", *, allow_backfill: bool = True, export_stats=None,
                   exclude_exported=False, track_export=False) -> str:
    """records：store.list_records() 过滤后的列表（顺序按导出先后）。返回 xlsx 路径。

    缺照片的记录不在本次导出里等（导出立即完成）；后台线程补图写库，
    下次导出就带上。前端在导出后轮询 /api/photo-backfill-status 提示用户。"""
    deferred = allow_backfill and _collection_running()
    missing = [r for r in records if allow_backfill and not deferred
               and (r.get("address") or "").strip() and (r.get("listing_url") or "").strip()
               and ((r.get("source") or "").lower() != "cbre"
                    or (r.get("conclusion") == "通过" and local_gallery.urls(r))) and _needs_photo(r)]
    if missing:
        # 先复用库里现成的：上次后台补图可能刚写完
        fresh = {r["id"]: r for r in store.list_records()}
        still = []
        for r in missing:
            current = fresh.get(r["id"])
            if not store.same_photo_record(current, r):
                continue
            r["screenshots"] = current.get("screenshots") or []
            r["quality"] = current.get("quality") or {}
            if _needs_photo(r):
                still.append(r)
        if still:
            deferred = _collection_running()
            if not deferred:
                started = start_photo_backfill_async(still)
                _bprint(f"[导出兜底] {len(still)} 条图片不足，本次导出先用现有图；"
                        f"后台补图{'已启动' if started else '进行中'}，下次导出查看结果。")

    records = list(records)
    reports, excluded = [], []
    (groups, headers, widths, sm_start, ph_start,
     oc_start, email_col, source_col) = _image_layout(
         records, reports=reports, require_photos=True, excluded=excluded)
    previous = export_history.previous() if exclude_exported else set()
    seen, kept, duplicate_ids, exported_ids = set(), [], [], []
    positions = {id(record): index for index, record in enumerate(records)}
    ordered = sorted(zip(records, groups, reports),
                     key=lambda item: (str(item[0].get("created_at") or ""),
                                       int(item[0].get("id") or 0)), reverse=True)
    for record, group, report in ordered:
        key = export_history.identity(record)
        if key in previous:
            exported_ids.append(record.get("id"))
        elif key in seen:
            duplicate_ids.append(record.get("id"))
        else:
            seen.add(key)
            kept.append((record, group, report))
    kept.sort(key=lambda item: positions[id(item[0])])
    records = [item[0] for item in kept]
    groups = [item[1] for item in kept]
    reports = [item[2] for item in kept]
    if export_stats is not None:
        export_stats.update(exported=len(records), excluded_ids=excluded,
                            duplicate_ids=duplicate_ids, previously_exported_ids=exported_ids)
    if not records:
        raise NoExportablePhotos("没有可导出记录，可能缺少有效图片、重复或已导出，请调整筛选或补图")
    wb = Workbook()
    wb.properties.description = (f"导出 {len(records)} 条。排除 {len(excluded)} 条无有效房源图片的记录。"
                                 + f"去重 {len(duplicate_ids)} 条，跳过已导出 {len(exported_ids)} 条。"
                                 + ("排除记录ID：" + ",".join(map(str, excluded)) if excluded else ""))
    ws = wb.active
    ws.title = (sheet_name or "核查记录")[:31]  # Excel sheet 名上限 31 字符
    header_font = Font(name="Arial", bold=True, color="FFFFFF", size=11)
    header_fill = PatternFill("solid", start_color="0B6B4F")
    body_font = Font(name="Arial", size=11)
    center = Alignment(horizontal="center", vertical="center")
    left = Alignment(horizontal="left", vertical="center", wrap_text=True)
    thin = Border(*[Side(style="thin", color="D1D5DB")] * 4)

    # 表头：图片列按本批记录最大数量动态展开
    for c, (name, width) in enumerate(zip(headers, widths), 1):
        cell = ws.cell(row=1, column=c, value=name)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center
        cell.border = thin
        ws.column_dimensions[get_column_letter(c)].width = width
    ws.row_dimensions[1].height = 22
    shortage = None
    for i, (r, (smarty, photos, oc)) in enumerate(zip(records, groups), 1):
        row = i + 1
        values = [
            "",                      # 编码（内部编码，留空由人工补）
            i,                       # 序号
            r.get("address", ""),
            _price_display(r.get("price", ""), r.get("area", "")),
            r.get("area", ""),
            r.get("agent", ""),
            r.get("phone", ""),
            r.get("listing_url", ""),
        ] + [""] * (email_col - 9) + [
            r.get("email", ""),
            _source_display(r.get("source", "")),
        ]
        for c, v in enumerate(values, 1):
            cell = ws.cell(row=row, column=c, value=v)
            if c == 5:
                _write_area(cell, r)
            cell.font = body_font
            cell.border = thin
            cell.alignment = left if c in (3, 8, email_col) else center

        # 每张图独占一列：有多少张导多少张，锚点天然不重叠。
        report = reports[i - 1]
        n_sm = sum(_embed(ws, sm_start + k, row, p) for k, p in enumerate(smarty))
        n_ph = 0
        embedded = set()
        shown_pending = 0
        for k, p in enumerate(photos):
            if not _embed(ws, ph_start + k, row, p):
                continue
            n_ph += 1
            if p not in report.shown_pending:
                embedded.add(str(p))
            name = Path(p).name.lower()
            choices = (r.get("quality") or {}).get("street_export") or {}
            if re.fullmatch(r"r\d+_photo_rendered\d+\.(?:png|jpe?g|webp)", name):
                label = ws.cell(row, ph_start + k, "网页图片截图")
                label.comment = Comment("官网同一挂牌中已加载的单张房源图片截图，非整页截图。", "核查系统")
                label.alignment = Alignment(horizontal="center", vertical="bottom")
            elif p in report.shown_pending:
                shown_pending += 1
                label = ws.cell(row, ph_start + k, "待核实")
                label.comment = Comment("仅供展示，尚未核实为目标建筑，不计入合格图。", "核查系统")
                label.alignment = Alignment(horizontal="center", vertical="bottom")
                label.fill = PatternFill("solid", fgColor="FEF3C7")
                label.font = Font(name="Arial", bold=True, color="92400E")
            elif Path(p).name in choices and is_street_photo(name):
                ws.cell(row=row, column=ph_start + k).comment = Comment("人工选定的街景。", "核查系统")
            elif Path(p).name in report.matched:
                ws.cell(row=row, column=ph_start + k).comment = Comment("同一挂牌已核实的街景视角。", "核查系统")
            elif _STREET_VIEW.fullmatch(name) or ("_photo_sv" in name and "_photo_sv_ok_" not in name):
                ws.cell(row=row, column=ph_start + k).comment = Comment(
                    "旧版街景，未按新版规则复筛目标建筑，请核对。", "核查系统")
        n_oc = sum(_embed(ws, oc_start + k, row, p) for k, p in enumerate(oc))
        n_other = sum(_embed(ws, source_col + 2 + k, row, p) for k, p in enumerate(report.other))
        report.unreadable += (len(smarty) + len(photos) + len(oc) + len(report.other)
                              - n_sm - n_ph - n_oc - n_other)
        pending = 0
        if n_ph == 0:
            # 预检后文件仍可能被清理或损坏，此时拒绝生成缺图文件。
            raise NoExportablePhotos(f"记录 #{r.get('id')} 的房源图片嵌入失败，请补图后重新导出")
        qualified = n_ph - shown_pending
        confident = 0 < qualified < _MIN_PHOTOS and high_confidence_photo(r) in embedded
        manual = 0 < qualified < _MIN_PHOTOS and _manual_shortage_photo(r, embedded)
        note = _image_note(r, report, (n_sm, n_ph, n_oc), pending, n_other, shown_pending, confident, manual)
        short = r.get("conclusion") == "通过" and qualified < _MIN_PHOTOS and not (confident or manual)
        if short:
            if deferred and n_ph < _MIN_PHOTOS:
                note += "\n采集运行中，补图已暂缓，请结束后重新导出"
            if shortage is None:
                shortage = wb.create_sheet("图片不足")
                shortage.freeze_panes = "A2"
                shortage.append(["主表序号", "记录 ID", "地址", "原图及已核实街景", "合格图缺口", "图片说明",
                                 "展示图数", "展示缺口", "待核实街景", "缺口类型"])
                for col, width in enumerate((12, 12, 46, 21, 14, 52, 12, 12, 14, 22), 1):
                    header = shortage.cell(1, col)
                    header.font = header_font
                    header.fill = PatternFill("solid", fgColor="92400E")
                    header.alignment = center
                    shortage.column_dimensions[get_column_letter(col)].width = width
            shortage.append([i, r.get("id"), r.get("address", ""), qualified, _MIN_PHOTOS - qualified, note,
                             n_ph, max(0, _MIN_PHOTOS - n_ph), shown_pending,
                             "展示不足" if n_ph < _MIN_PHOTOS else "展示已齐，核实不足"])
            line = shortage.max_row
            link = shortage.cell(line, 1)
            title = ws.title.replace("'", "''")
            link.hyperlink = Hyperlink(ref=link.coordinate, location=f"'{title}'!B{row}")
            link.style = "Hyperlink"
            shortage.cell(line, 3).alignment = left
            shortage.cell(line, 6).alignment = left
            shortage.row_dimensions[line].height = max(44, 18 * len(note.splitlines()))
        cell = ws.cell(row, source_col + 1, note)
        if short:
            cell.fill = PatternFill("solid", fgColor="FEF3C7")
        cell.border = thin
        cell.alignment = left
        ws.row_dimensions[row].height = max(96 if shown_pending else _ROW_H * 0.75, 17 * len(note.splitlines()))

    if shortage is not None:
        shortage.auto_filter.ref = shortage.dimensions
        if deferred:
            _bprint("[导出兜底] 采集运行中，未启动后台补图；任务结束后请重新导出。")
    if not out_path:
        out_dir = config.DATA_DIR / "exports"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = str(out_dir / f"核查导出_{time.strftime('%Y%m%d_%H%M%S')}.xlsx")
    wb.save(out_path)
    if track_export:
        export_history.remember(records, out_path)
    return out_path
