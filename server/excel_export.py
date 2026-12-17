"""SOP 输出物：核查结果导出 Excel。

格式对齐用户样例（微信文件《（7个预算 2000 一个月）加洲.xlsx》）：
  列：编码 | 序号 | 地址 | 价格 | 面积 | 中介姓名 | 电话 | 网址 |
      [smarty截图1..N][房源照片1..N][查重截图1..N] | 邮箱 | 数据源
  截图列按本批记录中各类图片的最大数量动态展开：记录里有多少张可用截图
  就导多少张，每张独占一列，不再封顶 4 张，也不会互相重叠。
  仍按既有规则排除未裁剪的原始截图（_maps_时间戳 / _streetview_时间戳）；
  _photo_sv* 是已裁好的街景兜底展示图，照常计入房源照片。
"""
import mimetypes
import os
import re
import time
from pathlib import Path

# Windows 的 mimetypes 默认不认 .webp，openpyxl 保存时会 KeyError: '.webp'
# （设备三实测导出 500）。注册一次，配合 _embed 里把 webp 转 PNG 双保险。
mimetypes.add_type("image/webp", ".webp")

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from . import config, store
from . import browser

COLUMNS = ["编码", "序号", "地址", "价格", "面积/人数", "中介姓名", "电话",
           "网址", "smarty截图", "房源照片", "查重截图", "邮箱", "数据源"]

# 列宽（字符数；Excel 1 字符宽约 7px）
# 每张图片独占一列，列宽按 _IMG_W 留够，图片不会溢出压到下一列。
_IMG_W = 150          # 内嵌图显示宽度（像素）
_IMG_COL_W = 24       # 150px 单图列宽（留余量）
_BASE_WIDTHS = [8, 6, 42, 10, 9, 16, 15, 40]
_TAIL_WIDTHS = [26, 12]   # 邮箱 / 数据源
_ROW_H = 100  # 截图行高（像素换算 pt：px * 0.75）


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


def _classify_shots(screenshots: list) -> tuple:
    """把记录的截图归到 smarty / 房源照片 / 查重 三组，全部保留。

    房源照片包括数据源原图和已裁好的街景兜底图（_photo_sv*）；
    只排除未裁剪的原始核查截图（_maps_时间戳 / _streetview_时间戳，
    带网页元素不能进展示）。不再只取第一张/前两张。"""
    smarty, photos, oc = [], [], []
    raw_sv = re.compile(r"_(?:maps|streetview)(?:_\d+)?\.(?:png|jpe?g|webp)$", re.I)
    for p in screenshots or []:
        if not p:
            continue
        name = Path(p).name
        low = name.lower()
        if raw_sv.search(name):
            continue
        if "smarty" in low:
            smarty.append(p)
        elif "opencorp" in low:
            oc.append(p)
        else:
            # photo* 以及任何未归类的可用截图都落到房源照片区，保证全导。
            photos.append(p)
    return smarty, photos, oc


def _embed(ws, col_idx: int, row_idx: int, img_path: str):
    """把图片内嵌到 (row_idx, col_idx) 单元格，等比缩放到 _IMG_W 宽。
    一张图一个独立列，不再做列内像素偏移，天然不会叠在图/列上。"""
    if not img_path or not Path(img_path).is_file():
        return
    try:
        # openpyxl 对 webp 会转 PNG 数据，但 media 文件仍叫 .webp，
        # 保存时查 mimetypes '.webp' 抛 KeyError（Windows 实测导出 500）。
        # 这里先把 webp 转成真正的 PNG 再内嵌，扩展名和数据一致。
        src = img_path
        if Path(img_path).suffix.lower() == ".webp":
            from io import BytesIO
            from PIL import Image as PILImage
            with PILImage.open(img_path) as im:
                buf = BytesIO()
                im.convert("RGB").save(buf, format="PNG")
                buf.seek(0)
            img = XLImage(buf)
            img._webp_buf = buf  # 持有引用，避免 save 前被回收
        else:
            img = XLImage(src)
        ratio = min(_IMG_W / img.width, 96 / max(img.height, 1))
        img.width = int(img.width * ratio)
        img.height = int(img.height * ratio)
        img.anchor = f"{get_column_letter(col_idx)}{row_idx}"
        ws.add_image(img)
    except Exception:
        ws.cell(row=row_idx, column=col_idx, value="截图加载失败")


def _image_layout(records: list) -> tuple:
    """按本批记录的最大图片数动态生成图片列。

    一类图一个独立列组：smarty照片1..N / 房源照片1..N / 查重截图1..N。
    每张图独占一列，列宽统一 _IMG_COL_W，因此永远不会叠在一起。
    """
    groups = [_classify_shots(r.get("screenshots")) for r in records]
    n_sm = max([len(g[0]) for g in groups] + [1])
    n_ph = max([len(g[1]) for g in groups] + [1])
    n_oc = max([len(g[2]) for g in groups] + [1])

    headers = (COLUMNS[:8]
               + [f"smarty截图{k + 1}" for k in range(n_sm)]
               + [f"房源照片{k + 1}" for k in range(n_ph)]
               + [f"查重截图{k + 1}" for k in range(n_oc)]
               + COLUMNS[11:])   # 邮箱 / 数据源
    widths = (_BASE_WIDTHS
              + [_IMG_COL_W] * (n_sm + n_ph + n_oc)
              + _TAIL_WIDTHS)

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


def _backfill_write_back(rid: int, paths: list) -> None:
    """把补到的图并进记录 screenshots（重新读库合并，避免覆盖并发写入）。"""
    cur = store.get_record(rid) or {}
    shots = [s for s in (cur.get("screenshots") or []) if s]
    shots += [p for p in paths if p and p not in shots]
    store.update_record(rid, screenshots=shots)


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
            return streetview.grab_listing_photos(url, tag=tag) or []
        except Exception:
            return []
    addr = (r.get("address") or "").strip()
    if not addr:
        return []
    try:
        return streetview.grab_streetview_as_photo(addr, tag) or []
    except Exception:
        return []


def _backfill_parallel(records: list) -> None:
    """并行后台补图（2026-11-30 用户指正：核查步骤3早已抓过街景截图，
    文件就在 data/screenshots——先直接复用磁盘现成图（零浏览器秒级），
    磁盘真没有的才开浏览器抓 Google 街景当展示图；多工人并行）。"""
    import queue as _queue
    import re as _re
    import shutil
    import threading

    from . import config

    need = []
    for r in records:
        shots = r.get("screenshots") or []
        if not any("photo" in Path(p or "").name.lower() for p in shots):
            if (r.get("address") or "").strip() or (r.get("listing_url") or "").strip():
                need.append(r)
    _BACKFILL_STATE["total"] = len(need)
    if not need:
        return

    total = len(need)

    # ---- 第 0 步：挂磁盘现成街景图（核查步骤3的 r{id}_maps_*/_streetview_*），零浏览器 ----
    shots_dir = Path(config.SHOTS_DIR)
    sv_re = _re.compile(r"^(r\d+)_(?:maps|streetview)(?:_\d+)?\.(?:png|jpe?g|webp)$", _re.I)
    by_tag: dict = {}
    try:
        names = sorted(os.listdir(shots_dir))
    except OSError:
        names = []
    for f in names:
        m = sv_re.match(f)
        if m:
            by_tag.setdefault(m.group(1).lower(), []).append(f)

    remaining = []
    mounted = 0
    for r in need:
        rid = r["id"]
        files = by_tag.get(f"r{rid}") or []
        if not files:
            remaining.append(r)
            continue
        # 取最后两张（时间戳命名，越后越新；正对建筑的朝向通常在后面）
        picked = files[-2:]
        new_paths = []
        for i, f in enumerate(picked):
            dst = shots_dir / f"r{rid}_photo_sv_imp{i}{Path(f).suffix or '.png'}"
            try:
                shutil.copyfile(shots_dir / f, dst)
                new_paths.append(str(dst))
            except OSError:
                pass
        if new_paths:
            _backfill_write_back(rid, new_paths)
            _BACKFILL_STATE["done"] += 1
            _BACKFILL_STATE["ok"] += 1
            mounted += 1
            _bprint(f"  [复用] #{rid} ✓ 挂载核查时已有街景图 {len(new_paths)} 张"
                    f"（{_BACKFILL_STATE['done']}/{total}）")
        else:
            remaining.append(r)
    if mounted:
        _bprint(f"[导出兜底] 复用磁盘现成街景图完成：{mounted} 条（"
                f"{len(remaining)} 条磁盘无图需现抓）。")

    if not remaining:
        return

    n_workers = 3
    q = _queue.Queue()
    for r in remaining:
        q.put(r)
    lock = threading.Lock()
    _bprint(f"[导出兜底] {len(remaining)} 条记录磁盘无现成街景，后台并行补抓开始"
            f"（{n_workers} 线程直出 Google 街景）...")

    def worker(wid: int) -> None:
        ns = f"_w{wid + 1}"   # _w2/_w3/_w4 独立配置目录，绝不与主配置或彼此冲突
        browser.set_worker_ns(ns)
        try:
            while not _BACKFILL_STATE["stop"]:
                try:
                    r = q.get_nowait()
                except _queue.Empty:
                    return
                rid = r["id"]
                try:
                    sv = _backfill_one(r, "streetview")
                except Exception:
                    sv = []
                if sv:
                    try:
                        _backfill_write_back(rid, sv)
                    except Exception:
                        pass
                with lock:
                    _BACKFILL_STATE["done"] += 1
                    if sv:
                        _BACKFILL_STATE["ok"] += 1
                    done, ok = _BACKFILL_STATE["done"], _BACKFILL_STATE["ok"]
                if sv:
                    _bprint(f"  [街景{wid}] #{rid} ✓ Google 街景充当展示图（成功{ok}/已办{done}/{total}）")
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


def export_records(records: list, sheet_name: str = "核查通过记录",
                   out_path: str = "") -> str:
    """records：store.list_records() 过滤后的列表（顺序按导出先后）。返回 xlsx 路径。

    缺照片的记录不在本次导出里等（导出立即完成）；后台线程补图写库，
    下次导出就带上。前端在导出后轮询 /api/photo-backfill-status 提示用户。"""
    missing = [r for r in records
               if not any("photo" in Path(p or "").name.lower()
                          for p in (r.get("screenshots") or []))
               and ((r.get("address") or "").strip()
                    or (r.get("listing_url") or "").strip())]
    if missing:
        # 先复用库里现成的：上次后台补图可能刚写完
        fresh = {r["id"]: r for r in store.list_records()}
        for r in records:
            if r["id"] in fresh:
                r["screenshots"] = fresh[r["id"]].get("screenshots") or r.get("screenshots")
        still = [r for r in records
                 if not any("photo" in Path(p or "").name.lower()
                            for p in (r.get("screenshots") or []))
                 and ((r.get("address") or "").strip()
                      or (r.get("listing_url") or "").strip())]
        if still:
            started = start_photo_backfill_async(still)
            print(f"[导出兜底] {len(still)} 条缺照片，本次导出先用现有图；"
                  f"后台补图{'已启动' if started else '进行中'}，下次导出自动带上。")

    (groups, headers, widths, sm_start, ph_start,
     oc_start, email_col, source_col) = _image_layout(records)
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
            cell.font = body_font
            cell.border = thin
            cell.alignment = left if c in (3, 8, email_col) else center

        # 每张图独占一列：有多少张导多少张，锚点天然不重叠。
        for k, p in enumerate(smarty):
            _embed(ws, sm_start + k, row, p)
        for k, p in enumerate(photos):
            _embed(ws, ph_start + k, row, p)
        if not photos:
            ws.cell(row=row, column=ph_start, value="无房源照片")
        for k, p in enumerate(oc):
            _embed(ws, oc_start + k, row, p)
        ws.row_dimensions[row].height = _ROW_H * 0.75

    if not out_path:
        out_dir = config.DATA_DIR / "exports"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = str(out_dir / f"核查导出_{time.strftime('%Y%m%d_%H%M%S')}.xlsx")
    wb.save(out_path)
    return out_path
