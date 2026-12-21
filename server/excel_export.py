"""SOP 输出物：核查结果导出 Excel。

格式对齐用户样例（微信文件《（7个预算 2000 一个月）加洲.xlsx》）：
  列：编码 | 序号 | 地址 | 价格 | 面积 | 中介姓名 | 电话 | 网址 |
      [smarty截图1..N][房源照片1..N][查重截图1..N] | 邮箱 | 数据源
  截图列按本批记录中各类图片的最大数量动态展开：记录里有多少张可用截图
  就导多少张，每张独占一列，不再封顶 4 张，也不会互相重叠。
  房源照片包括来源图、入选街景和旧版留存的未复筛街景。
  通过记录的待复核街景仅供复核，单列工作表，不作为通过依据。
"""
import mimetypes
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

# Windows 的 mimetypes 默认不认 .webp，openpyxl 保存时会 KeyError: '.webp'
# （设备三实测导出 500）。注册一次，配合 _embed 里把 webp 转 PNG 双保险。
mimetypes.add_type("image/webp", ".webp")

from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.hyperlink import Hyperlink

from . import config, proxy_runtime, store
from . import browser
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
}


def _source_display(source: str) -> str:
    """数据源列：7 个数据源都要有中文/品牌名（否则导出这列是空的）。"""
    s = (source or "").strip().lower()
    return _SOURCE_NAMES.get(s, s.upper() if s else "")


# 新版用 maps_review 表示待复核，只有 photo_sv_ok 可作为合格街景导出。
# 旧版其他视角只带时间戳，新版还记录经纬度、方向和全景 ID。
_MAP_SHOT = re.compile(r"^r\d+_(?:maps|streetview)(?:_|\.|$)", re.I)
_STREET_VIEW = re.compile(
    r"r\d+_(?:maps(?:_retry)?|streetview)_"
    r"(?:-?[\d.]+_-?[\d.]+_\d+_[\w-]+_)?\d+\.png", re.I)


def is_street_photo(name: str) -> bool:
    return bool(_STREET_VIEW.fullmatch(name) or re.fullmatch(
        r"r\d+_(?:photo_sv[\w.\-]*|maps_review_-?[\d.]+_-?[\d.]+_\d+_[\w-]+_\d+)\.(?:png|jpe?g|webp)", name, re.I))


@dataclass
class _ImageReport:
    pending: list = field(default_factory=list)
    excluded: int = 0
    missing: int = 0
    foreign: int = 0
    errors: int = 0
    duplicates: int = 0
    unreadable: int = 0


def _classify_shots(screenshots: list, street_export=None, *, report=None, record_id=None, archived=()) -> tuple:
    """按记录顺序保留网页中的图片，每个文件只导一次，排除地图错误页。"""
    smarty, photos, oc = [], [], []
    report = report or _ImageReport()
    seen = set()
    for p in screenshots or []:
        if not p:
            continue
        path = Path(p)
        if path in seen:
            report.duplicates += 1
            continue
        seen.add(path)
        low = path.name.lower()
        owner = re.match(r"^r(\d+)_", low)
        if owner and record_id is not None and int(owner[1]) != record_id and path.name not in archived:
            report.foreign += 1
            continue
        chosen = is_street_photo(low) and isinstance(street_export, dict) and path.name in street_export
        if chosen and street_export[path.name] is not True:
            report.excluded += 1
            continue
        if not path.is_file():
            report.missing += 1
            continue
        if chosen:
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
        elif "_photo_sv" in low:
            photos.append(p)
        elif "smarty" in low:
            smarty.append(p)
        elif "opencorp" in low:
            oc.append(p)
        else:
            # photo* 以及任何未归类的可用截图都落到房源照片区，保证全导。
            photos.append(p)
    # 主表中已入选的街景按像素去掉副本，不能再用同机位或画面相似度合并不同朝向。
    # 挂牌原图仍择优保留高清版本，两类图片按原记录中的位置交错展示。
    street = [p for p in photos if is_street_photo(Path(p).name)]
    if street:
        keep = set(dedupe_photos(street, exact_only=True))
        keep.update(dedupe_photos([p for p in photos if p not in street]))
        unique = [p for p in photos if p in keep]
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
        from PIL import Image as PILImage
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


def _image_layout(records: list, *, reports=None) -> tuple:
    """按本批记录的最大图片数动态生成图片列。

    一类图一个独立列组：smarty照片1..N / 房源照片1..N / 查重截图1..N。
    每张图独占一列，列宽统一 _IMG_COL_W，因此永远不会叠在一起。
    """
    groups = []
    for r in records:
        quality = r.get("quality") or {}
        report = _ImageReport()
        groups.append(_classify_shots(r.get("screenshots"), quality.get("street_export"), report=report,
                                      record_id=r.get("id"), archived=quality.get("archived_shots") or ()))
        if reports is not None:
            reports.append(report)
    n_sm = max([len(g[0]) for g in groups] + [1])
    n_ph = max([len(g[1]) for g in groups] + [1])
    n_oc = max([len(g[2]) for g in groups] + [1])

    headers = (COLUMNS[:8]
               + [f"smarty截图{k + 1}" for k in range(n_sm)]
               + [f"房源照片{k + 1}" for k in range(n_ph)]
               + [f"查重截图{k + 1}" for k in range(n_oc)]
               + COLUMNS[11:] + ["图片说明"])
    widths = (_BASE_WIDTHS
              + [_IMG_COL_W] * (n_sm + n_ph + n_oc)
              + _TAIL_WIDTHS + [44])

    sm_start = 9
    ph_start = sm_start + n_sm
    oc_start = ph_start + n_ph
    email_col = oc_start + n_oc
    source_col = email_col + 1
    return groups, headers, widths, sm_start, ph_start, oc_start, email_col, source_col


_BACKFILL_STATE = {"running": False, "done": 0, "total": 0, "stop": False,
                   "mode": "", "ok": 0}


def backfill_status() -> dict:
    """后台补图进度（/api/export 挂起前前端可轮询 /api/photo-backfill-status）。"""
    return dict(_BACKFILL_STATE)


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


def _backfill_one(r: dict, mode: str) -> list:
    """按 mode 抓一条记录的展示图：source=数据源原图，streetview=街景兜底。"""
    from .steps import streetview

    rid = r["id"]
    tag = f"r{rid}"
    if mode == "source":
        url = (r.get("listing_url") or "").strip()
        if not url:
            return []
        # CBRE 写死走 Google 街景（2026-12-01 用户指定）：CBRE 详情页抓图
        # 不稳定（mediaassets.cbre.com 跨源限制），不再浪费时间去试
        src = (r.get("source") or "").strip().lower()
        if src == "cbre" or "cbre.com" in url.lower():
            return []
        try:
            return streetview.grab_listing_photos(url, tag=tag, address=r.get("address") or "") or []
        except Exception:
            return []
    addr = (r.get("address") or "").strip()
    if not addr:
        return []
    # 从新电脑首次导出时也先核对来源。未经证实的街景只写入复核区。
    photos = _backfill_one(r, "source")
    quality = r.get("quality") or {}
    try:
        result = streetview.check_street_view(
            addr, tag=tag, photos=photos,
            require_original=(r.get("source") or "").lower() not in ("", "cbre"),
            shared_gallery=bool(quality.get("shared_gallery") or quality.get("building_source")))
        if result["status"] != "pass":
            _bprint(f"  [街景] #{rid} {result.get('message', '未能确认目标建筑')}")
        return [p for p in [*photos, result.get("screenshot"), *(result.get("extra_shots") or [])] if p]
    except Exception as exc:
        _bprint(f"  [街景] #{rid} 核查异常（{type(exc).__name__}），保留已获取的挂牌原图")
        return photos


def _has_photo(record):
    return any(("_photo" in Path(p).name.lower() or _STREET_VIEW.fullmatch(Path(p).name))
               and Path(p).is_file()
               for p in record.get("screenshots") or [] if p)


def _needs_photo(record):
    # 尚待人工确认的街景不算展示图，也不要每次导出都重新调用付费识图。
    return not _has_photo(record) and not any(
        "_maps_review_" in Path(p).name.lower() and Path(p).is_file()
        for p in record.get("screenshots") or [] if p)


def _backfill_parallel(records: list) -> None:
    """只为没有可用照片或街景的记录补拍，不从目录猜测图片归属。"""
    import queue as _queue
    import threading

    remaining = [r for r in records if _needs_photo(r) and (r.get("address") or "").strip()]
    total = len(remaining)
    _BACKFILL_STATE["total"] = total
    if not total:
        return

    n_workers = 3
    q = _queue.Queue()
    for r in remaining:
        q.put(r)
    lock = threading.Lock()
    _bprint(f"[导出兜底] {len(remaining)} 条记录无可用展示图，后台并行补抓开始"
            f"（{n_workers} 线程核对来源与 Google 街景）...")

    def worker(wid: int) -> None:
        ns = f"_photo_w{wid + 1}"  # 不占用主任务的 _w2 / _w3 / _w4 配置目录。
        browser.set_worker_ns(ns)
        try:
            while not _BACKFILL_STATE["stop"]:
                try:
                    r = q.get_nowait()
                except _queue.Empty:
                    return
                rid = r["id"]
                try:
                    current = store.get_record(rid)
                    sv = (_backfill_one(r, "streetview") if store.same_photo_record(current, r)
                          and _needs_photo(current) else [])
                except Exception:
                    sv = []
                if sv:
                    try:
                        if not store.save_photo_backfill(r, sv):
                            _bprint(f"  [补图] #{rid} 记录已变更，跳过写回")
                            sv = []
                    except Exception as exc:
                        _bprint(f"  [街景] #{rid} 写回失败（{type(exc).__name__}）")
                        sv = []
                selected = any(Path(p).name.startswith(f"r{rid}_photo") for p in sv)
                with lock:
                    _BACKFILL_STATE["done"] += 1
                    if selected:
                        _BACKFILL_STATE["ok"] += 1
                    done, ok = _BACKFILL_STATE["done"], _BACKFILL_STATE["ok"]
                if selected:
                    _bprint(f"  [补图{wid}] #{rid} ✓ 已保存可用展示图（成功{ok}/已办{done}/{total}）")
                elif sv:
                    _bprint(f"  [街景{wid}] #{rid} 已保留候选，请人工选图（已办{done}/{total}）")
                else:
                    _bprint(f"  [街景{wid}] #{rid} ✗ 街景不可得（已办{done}/{total}）")
                q.task_done()
        finally:
            try:
                browser.close_current()   # 只关本线程自己的 Chrome
            except Exception:
                pass

    threads = [threading.Thread(target=worker, args=(i,),
                                daemon=True, name=f"photo-backfill-w{i}")
               for i in range(n_workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def _backfill_worker(records: list) -> None:
    """后台线程入口：并行补图并永久写回记录。导出本身不再等它。"""
    try:
        if not proxy_runtime.check_once():
            _bprint("[导出兜底] 未找到可用网络路径，本次跳过后台补图，已有图片照常导出")
            return
        _backfill_parallel(records)
    finally:
        print(f"[导出兜底] 后台补图结束（本轮成功 {_BACKFILL_STATE['ok']}"
              f"/{_BACKFILL_STATE['total']}），下次导出直接用现成图。")
        _BACKFILL_STATE["running"] = False


def start_photo_backfill_async(records: list) -> bool:
    """启动后台补图线程。已有线程在跑则返回 False（不重复开）。"""
    import threading
    if _BACKFILL_STATE["running"]:
        return False
    _BACKFILL_STATE.update(running=True, done=0, total=0, stop=False,
                           mode="streetview-parallel", ok=0)
    threading.Thread(target=_backfill_worker, args=(records,),
                     daemon=True, name="photo-backfill").start()
    return True


def _image_note(record, report, counts, pending):
    sm, ph, oc = counts
    lines = [f"主表 {sm + ph + oc} 张，其中房源照片 {ph} 张"]
    if pending:
        lines.append(f"另有 {pending} 张街景未入选，见「待复核街景」")
    elif report.pending and record.get("conclusion") != "通过":
        lines.append(f"未入选街景 {len(report.pending)} 张，未导出")
    if not sm:
        lines.append("无可导出的 Smarty 截图")
    if not oc:
        lines.append(("查重使用同址缓存，" if "同址缓存" in (record.get("step4") or "") else "")
                     + "本条无可导出的查重截图")
    for count, reason in ((report.excluded, "人工排除"), (report.foreign, "非本记录，已排除"),
                          (report.missing, "文件缺失"), (report.unreadable, "图片加载失败"),
                          (report.errors, "无效地图截图"), (report.duplicates, "重复图已合并")):
        if count:
            lines.append(f"{reason} {count} 张")
    return "\n".join(lines)


def export_records(records: list, sheet_name: str = "核查通过记录",
                   out_path: str = "") -> str:
    """records：store.list_records() 过滤后的列表（顺序按导出先后）。返回 xlsx 路径。

    缺照片的记录不在本次导出里等（导出立即完成）；后台线程补图写库，
    下次导出就带上。前端在导出后轮询 /api/photo-backfill-status 提示用户。"""
    missing = [r for r in records
               if _needs_photo(r)
               and ((r.get("address") or "").strip()
                    or (r.get("listing_url") or "").strip())]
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
            started = start_photo_backfill_async(still)
            print(f"[导出兜底] {len(still)} 条缺照片，本次导出先用现有图；"
                  f"后台补图{'已启动' if started else '进行中'}，下次导出自动带上。")

    reports = []
    (groups, headers, widths, sm_start, ph_start,
     oc_start, email_col, source_col) = _image_layout(records, reports=reports)
    wb = Workbook()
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
    review = None
    if any(r.get("conclusion") == "通过" and report.pending for r, report in zip(records, reports)):
        review = wb.create_sheet("待复核街景")
        review.freeze_panes = "A2"
        for col, (title, width) in enumerate((("主表序号", 12), ("记录 ID", 12), ("地址", 45),
                                               ("候选序号", 12), ("未入选街景，不能作为通过依据", 36)), 1):
            cell = review.cell(1, col, title)
            cell.font = header_font
            cell.fill = PatternFill("solid", fgColor="92400E")
            cell.alignment = center
            review.column_dimensions[get_column_letter(col)].width = width
        review.row_dimensions[1].height = 24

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
        for k, p in enumerate(photos):
            if not _embed(ws, ph_start + k, row, p):
                continue
            n_ph += 1
            name = Path(p).name.lower()
            choices = (r.get("quality") or {}).get("street_export") or {}
            if Path(p).name in choices and is_street_photo(name):
                ws.cell(row=row, column=ph_start + k).comment = Comment("人工选定的街景。", "核查系统")
            elif _STREET_VIEW.fullmatch(name) or ("_photo_sv" in name and "_photo_sv_ok_" not in name):
                ws.cell(row=row, column=ph_start + k).comment = Comment(
                    "旧版街景，未按新版规则复筛目标建筑，请核对。", "核查系统")
        n_oc = sum(_embed(ws, oc_start + k, row, p) for k, p in enumerate(oc))
        report.unreadable = len(smarty) + len(photos) + len(oc) - n_sm - n_ph - n_oc
        pending = 0
        if review is not None and r.get("conclusion") == "通过" and report.pending:
            start = review.max_row + 1
            for index, path in enumerate(report.pending, 1):
                line = start + index - 1
                for col, value in enumerate((i, r.get("id"), r.get("address", ""), index), 1):
                    cell = review.cell(line, col, value)
                    cell.alignment = left if col == 3 else center
                    cell.border = thin
                review.row_dimensions[line].height = _ROW_H * 0.75
                pending += _embed(review, 5, line, path)
            report.unreadable += len(report.pending) - pending
        if not photos:
            label = f"无入选图，另有 {pending} 张待复核" if pending else "无房源照片"
            ws.cell(row, ph_start, label).alignment = left
        note = _image_note(r, report, (n_sm, n_ph, n_oc), pending)
        cell = ws.cell(row, source_col + 1, note)
        cell.border = thin
        cell.alignment = left
        if pending:
            cell.hyperlink = Hyperlink(ref=cell.coordinate, location=f"'{review.title}'!A{start}")
            cell.font = Font(name="Arial", size=11, color="1D4ED8", underline="single")
        ws.row_dimensions[row].height = max(_ROW_H * 0.75, 17 * len(note.splitlines()))

    if not out_path:
        out_dir = config.DATA_DIR / "exports"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = str(out_dir / f"核查导出_{time.strftime('%Y%m%d_%H%M%S')}.xlsx")
    wb.save(out_path)
    return out_path
