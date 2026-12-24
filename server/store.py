"""SQLite 数据存取：records / known_addresses / smarty_cache / quota。

表结构以线上 app.db 为准（勿改动已有列，只做 IF NOT EXISTS 兜底建表）。
"""
import json
import os
import time
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

from . import addrutil, config, listing_increment, record_retry
from .shot_paths import local_shots, repair_renamed_views
from .steps.contact_quality import has_direct_contact
from .record_retry import valid_budget

_lock = threading.Lock()
_automatic = threading.local()


class ManualReviewPreserved(RuntimeError):
    pass


def recovery_owner(ticket):
    if getattr(ticket, "mode", None) != record_retry.LEGACY_FULL_REVIEW:
        return None
    row = ticket.row
    return dict(record_id=row["id"], mode=ticket.mode, attempt_id=ticket.attempt_id,
                origin_revision=record_retry.revision(row), source=row["source"], listing_url=row["listing_url"])


def _owner_matches(row, expected):
    if not row or row["id"] != expected.get("record_id") or row["conclusion"] != "核查中":
        return False
    context = (_quality_dict(row["quality"]).get("retry_context") or {})
    return (not row["reviewed"] and not _quality_dict(row["price_check"]).get("manual")
            and row["source"] == expected.get("source") and row["listing_url"] == expected.get("listing_url")
            and context.get("review_mode") == expected.get("mode") == record_retry.LEGACY_FULL_REVIEW
            and bool(expected.get("attempt_id")) and context.get("review_attempt_id") == expected["attempt_id"]
            and context.get("review_origin_revision") == expected.get("origin_revision"))


@contextmanager
def automatic_record_updates(ticket=None):
    previous = getattr(_automatic, "active", False)
    previous_owner = getattr(_automatic, "owner", None)
    _automatic.active = True
    _automatic.owner = recovery_owner(ticket)
    try:
        yield
    finally:
        _automatic.active = previous
        _automatic.owner = previous_owner


def _protect_manual(con, record_id):
    if getattr(_automatic, "active", False):
        row = con.execute("SELECT * FROM records WHERE id=?", (record_id,)).fetchone()
        owner = getattr(_automatic, "owner", None)
        if owner and not _owner_matches(row, owner):
            raise ManualReviewPreserved("专项复核领取者已变化，保留最新证据")
        legacy_manual = (row and _quality_dict(row["price_check"]).get("manual")
                         and (_quality_dict(row["quality"]).get("retry_context") or {}).get("review_mode")
                         == record_retry.LEGACY_FULL_REVIEW)
        if row and (row["reviewed"] or legacy_manual):
            raise ManualReviewPreserved("已人工复核，保留人工结论")

# ID 表达式最多展开多少个 ID，避免误输入超大范围拖垮页面/导出。
_ID_EXPR_LIMIT = 100000


def parse_id_expression(expr: str) -> list[int]:
    """解析记录 ID 表达式：逗号/空格分隔，支持 "1-100"、"1,3,5-8"。

    范围两端可倒写（100-1 会按 1-100 处理）；重复 ID 去重并保持出现顺序。
    非法片段直接抛 ValueError，交给接口层转 400，避免静默漏选。
    """
    out: list[int] = []
    seen: set[int] = set()
    for part in re.split(r"[,，\s]+", str(expr or "").strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*[-~—至]\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a > b:
                a, b = b, a
            if b - a + 1 > _ID_EXPR_LIMIT:
                raise ValueError(f"ID 范围 {part} 超过 {_ID_EXPR_LIMIT} 条上限")
            values = range(a, b + 1)
        elif part.isdigit():
            values = (int(part),)
        else:
            raise ValueError(f"无法识别的 ID：{part}（示例：1-100 或 1,3,5-8）")
        for v in values:
            if v not in seen:
                seen.add(v)
                out.append(v)
    if len(out) > _ID_EXPR_LIMIT:
        raise ValueError(f"ID 数量超过 {_ID_EXPR_LIMIT} 条上限")
    return out


def _compact_record_ids(con: sqlite3.Connection) -> None:
    """把 records.id 连续重排为 1..N（调用方必须已持有 _lock 并处于同一事务）。

    两阶段更新，先挪到负数临时 ID，避免 UPDATE 到尚未腾空的 id 撞主键。
    同步重置 sqlite_sequence，保证下一条新记录从 N+1 开始。
    """
    rows = con.execute("SELECT id, screenshots, quality FROM records ORDER BY id").fetchall()
    moves = [(row, new) for new, row in enumerate(rows, 1) if row["id"] != new]
    for row, new in moves:
        # 删除记录后物理 ID 会递补，但现有文件名不能猜改或覆盖。保存重排前确属该记录的文件名。
        previous = _row_to_dict(row)
        quality = previous["quality"]
        if previous["screenshots"]:
            quality["archived_shots"] = [Path(s).name for s in previous["screenshots"]]
        con.execute("UPDATE records SET id=?,quality=? WHERE id=?",
                    (-new, _quality_json(quality), row["id"]))
    for row, new in moves:
        con.execute("UPDATE records SET id=? WHERE id=?", (new, -new))
    con.execute("DELETE FROM sqlite_sequence WHERE name='records'")
    con.execute("INSERT INTO sqlite_sequence(name, seq) VALUES('records', ?)", (len(rows),))


_SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    address TEXT NOT NULL,
    address_norm TEXT NOT NULL,
    price TEXT DEFAULT '',
    agent TEXT DEFAULT '',
    phone TEXT DEFAULT '',
    listing_url TEXT DEFAULT '',
    step1 TEXT DEFAULT '',
    step2 TEXT DEFAULT '',
    step3 TEXT DEFAULT '',
    step4 TEXT DEFAULT '',
    conclusion TEXT DEFAULT '待人工',
    screenshots TEXT DEFAULT '[]',
    notes TEXT DEFAULT '',
    reviewed INTEGER DEFAULT 0,
    area TEXT DEFAULT '',
    email TEXT DEFAULT '',
    quality TEXT NOT NULL DEFAULT '{}',
    source TEXT DEFAULT ''       -- 步骤1 数据源：loopnet / crexi（两条线各自独立，互不替代）
);
CREATE TABLE IF NOT EXISTS known_addresses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    address_norm TEXT NOT NULL UNIQUE,
    raw TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS known_excluded (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    address_norm TEXT NOT NULL UNIQUE,
    raw TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'failed',   -- error=403/超时/API失败等技术异常, failed=未通过/待核查
    reason TEXT NOT NULL DEFAULT '',
    record_id INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS smarty_cache (
    address_norm TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    standard TEXT DEFAULT '',
    checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quota (
    day TEXT PRIMARY KEY,
    count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS failed_addresses (
    address_norm TEXT PRIMARY KEY,
    level TEXT NOT NULL,          -- exact=精确地址(含Suite) / building=楼栋级(去Suite)
    step TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS searched_pages (
    search_key TEXT NOT NULL,     -- city|state|价格区间
    page INTEGER NOT NULL,
    visited_at TEXT NOT NULL,
    PRIMARY KEY (search_key, page)
);
CREATE TABLE IF NOT EXISTS mined_suites (
    address_norm TEXT PRIMARY KEY,   -- 楼栋级归一化地址
    suites TEXT NOT NULL,            -- JSON 数组：挖到的房号级完整地址
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS page_limits (
    search_key TEXT PRIMARY KEY,     -- 与 searched_pages 同一套 key
    total_pages INTEGER NOT NULL,    -- 实测出来的真实末页（列表页文案的条数估值不可信）
    checked_at TEXT NOT NULL
);
"""

# 允许 update_record 更新的列
_UPDATABLE = {
    "address", "price", "agent", "phone", "email", "listing_url",
    "step1", "step2", "step3", "step4", "conclusion", "notes",
    "reviewed", "area", "screenshots", "quality",
}


# 街道后缀归一表：把缩写统一成全称。
# 根因（2026-11-18 实测）：同一栋楼因为写法差异被当成多栋楼重复入库——
# "501 Garasches Ln / 501 Garasches Lane"、"800 N King St / 800 N King Street"、
# "2700 Silverside Rd" 带不带 ZIP 等，records 里 26 个桶出现同楼多条。
# 归一必须消除这些写法差异，否则"一楼只要一个"的规则落不了地。
_SUFFIX_MAP = addrutil.STREET_SUFFIXES
# 判定“街道后缀后紧跟的是裸房号”用：缩写和全称都在里面。
_STREET_SUFFIX_WORDS = set(_SUFFIX_MAP) | set(_SUFFIX_MAP.values()) | {"broadway"}
# 方向词缩写/全称（North/N、South/S…）。不同来源写法不一致时仍须归到同一楼栋。
_DIRECTION_SHORT = {
    "north": "n", "south": "s", "east": "e", "west": "w",
    "northeast": "ne", "northwest": "nw", "southeast": "se", "southwest": "sw",
}
_DIRECTION_FULL = {v: k for k, v in _DIRECTION_SHORT.items()}


def _direction_alt(token: str) -> str:
    return _DIRECTION_SHORT.get(token) or _DIRECTION_FULL.get(token) or ""


def normalize(address: str) -> str:
    """地址归一化（楼栋级）：去房间号/楼层/ZIP + 街道后缀归一 + 去标点小写。

    用于查重比对——同一栋楼的不同写法（St/Street、Ln/Lane、带不带 ZIP+4、
    带不带楼层）必须归成同一个 key，否则一楼会被当成多楼重复入库。

    2026-12-03 补：OfficeSpace URL slug 会产出「7621 N Del Mar Ave 102」、
    「... Kirkwood Highway 1st」这种**不带 Ste/Floor 关键字的裸房号/楼层号**，
    以前只有显式关键字才删，导致同楼一个 key 带 102、一个不带，去重漏网。
    """
    s = str(address)
    # 1) 去套间/房间/单元号（"Ste 302A"、"Unit 5"、"#12"）
    s = re.sub(r"\b(suite|ste|room|rm|unit|apt|#)\s*\.?\s*#?\s*[\w-]+", " ", s, flags=re.I)
    # 2) 去楼层表达（"10th Floor"、"2nd Fl"、"Floor 3"）
    s = re.sub(r"\b\d+(?:st|nd|rd|th)?\s*(?:floor|fl)\b", " ", s, flags=re.I)
    s = re.sub(r"\b(?:floor|fl)\s*\d+", " ", s, flags=re.I)
    # 3) 去末尾 ZIP / ZIP+4（"19801"、"19801-5524"）——必须在标点清理前做
    s = re.sub(r"\s+\d{5}(?:-\d{4})?\s*$", " ", s.strip())
    # 4) 标点 → 空格、小写；街道后缀归一（St→street、Ln→lane…）
    tokens = [_SUFFIX_MAP.get(t, t) for t in re.sub(r"[^a-z0-9]+", " ", s.lower()).split()]
    # 5) 去街道后缀后紧跟的裸房号/楼层号（"Avenue 102" / "Highway 1st" / "Street 12A"）
    #    只删紧跟后缀的第一个 token：城市/州/街道名本身不会被误删。
    suffix_pos = [i for i, t in enumerate(tokens) if t in _STREET_SUFFIX_WORDS]
    if suffix_pos:
        i = suffix_pos[-1] + 1
        if i < len(tokens) and re.fullmatch(r"\d{1,5}(?:st|nd|rd|th)?[a-z]?", tokens[i]):
            tokens.pop(i)
    return " ".join(tokens)


def _norm_variants(address: str) -> tuple[str, ...]:
    """与历史 address_norm 兼容的查找键：方向词缩写/全称两种写法都覆盖。

    历史记录的 address_norm 保留了原始挂牌的方向写法（如 North / N），
    normalize 只归一街道后缀，因此新候选写法不同时必须同时比对两种键。
    """
    norm = normalize(address)
    if not norm:
        return (norm,)
    tokens = norm.split()
    positions = set()
    if len(tokens) > 1 and _direction_alt(tokens[1]):
        positions.add(1)
    suffix_pos = [i for i, t in enumerate(tokens) if t in _STREET_SUFFIX_WORDS]
    if suffix_pos:
        j = suffix_pos[-1] + 1
        if j < len(tokens) and _direction_alt(tokens[j]):
            positions.add(j)
    variants = {norm}
    for i in sorted(positions):
        alt = _direction_alt(tokens[i])
        additions = set()
        for value in variants:
            parts = value.split()
            parts[i] = alt
            additions.add(" ".join(parts))
        variants |= additions
    return tuple(sorted(variants))


def listing_key(address: str) -> str:
    """按明确房号隔离新挂牌和验证缓存，保留路号。收录表仍沿用 normalize。"""
    unit = addrutil.unit_key(address)
    # 多个套间/区间属于未能唯一定位的挂牌，不能复用整栋的验证结果。
    if not unit and addrutil.without_unit(address) != str(address or "").strip(" ,"):
        return "ambiguous:" + normalize_precise(address)
    parts = addrutil.listing_parts(address)
    if parts:
        street, city, state, _ = parts
        key = " ".join((*street, city, state))
    else:
        key = normalize(addrutil.without_unit(address) if unit else address)
    return key + "|unit:" + unit if unit else key


def _record_norm(address: str) -> str:
    """与原楼栋键兼容，额外处理独立 #A 及置于邮编后的房号。"""
    return normalize(addrutil.without_unit(address) if addrutil.unit_key(address) else address)


def canonical_listing_url(url: str) -> str:
    """挂牌链接的比对键：去查询串/锚点、去末尾斜杠、统一小写。

    同一条房源被复制两次只差 ?utm=... 或末尾斜杠时，不能当成两条记录。
    """
    s = re.sub(r"[?#].*$", "", str(url or "").strip().lower())
    return s.rstrip("/")


def normalize_precise(address: str) -> str:
    """精确归一化：保留房间号（Ste/Suite/Room），仅去标点小写。
    失败档案的 exact 级键——"123 Main St Ste 100" 失败只拉黑该 Suite，
    不影响同楼栋 Ste 200（用户要求：区分楼和房，不要杀错）。"""
    s = re.sub(r"[^a-z0-9]+", " ", str(address).lower())
    return " ".join(s.split())


def add_failed_address(address: str, step: str = "", reason: str = "",
                       building: bool = False) -> None:
    """登记失败档案。building=False 只记精确级（含 Suite 的地址，
    同楼其他 Suite 不受影响）；building=True 额外记楼栋级（无房号
    候选下次快速跳过，带房号候选仍放行）。"""
    with _lock:
        con = _con()
        try:
            rows = [(normalize_precise(address), "exact", step, reason)]
            if building:
                rows.append((normalize(address), "building", step, reason))
            for norm, level, st, rs in rows:
                if not norm:
                    continue
                con.execute(
                    "INSERT OR REPLACE INTO failed_addresses"
                    " (address_norm, level, step, reason, created_at) VALUES (?,?,?,?,?)",
                    (norm, level, st, rs, datetime.now().isoformat(timespec="seconds")))
            con.commit()
        finally:
            con.close()


def _obsolete_rejection(step, reason):
    """旧经营、查重及投递拒绝保留档案，允许按新政策重查。"""
    if step in ("预筛", "街景"):
        return True
    return step == "Smarty" and any(s in (reason or "") for s in (
        "CMRA", "私人邮箱", "空置", "NoStat", "投递点", "R7", "EWS", "后缀"))


def is_failed_address(address: str):
    """候选是否命中失败档案。返回 (是否跳过, 原因)。
    规则：精确级命中任何候选都跳过；楼栋级只跳过"无房号"候选
    （带 Ste/Suite 的新候选不受楼栋失败牵连——不杀错）。"""
    exact = normalize_precise(address)
    con = _con()
    try:
        row = con.execute("SELECT reason, step FROM failed_addresses"
                          " WHERE address_norm=? AND level='exact'", (exact,)).fetchone()
        if row and not _obsolete_rejection(row["step"], row["reason"]):
            return True, row["reason"] or row["step"] or "此前验证失败"
        if not addrutil.unit_key(address):
            norms = [n for n in _norm_variants(address) if n]
            if norms:
                row = con.execute(
                    "SELECT reason, step FROM failed_addresses WHERE address_norm IN (%s)"
                    " AND level='building'" % ",".join("?" * len(norms)), norms).fetchone()
                if row and not _obsolete_rejection(row["step"], row["reason"]):
                    return True, row["reason"] or row["step"] or "此前验证失败"
        return False, ""
    finally:
        con.close()


def _con() -> sqlite3.Connection:
    con = sqlite3.connect(config.DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.create_function("has_direct_contact", 3, has_direct_contact, deterministic=True)
    return con


_SEQ_COL = {"通过": "seq_pass", "不通过": "seq_fail", "待人工": "seq_manual"}

_EMAIL_TRACE_TRIGGER = """CREATE TRIGGER IF NOT EXISTS clear_changed_email_trace
        AFTER UPDATE OF agent, phone, email, address, source, listing_url, conclusion ON records
        WHEN NEW.email_trace = OLD.email_trace AND OLD.email_trace <> '{}'
          AND (NEW.agent IS NOT OLD.agent OR NEW.phone IS NOT OLD.phone OR NEW.email IS NOT OLD.email
            OR NEW.address IS NOT OLD.address OR NEW.source IS NOT OLD.source
            OR NEW.listing_url IS NOT OLD.listing_url OR NEW.conclusion IS NOT OLD.conclusion)
        BEGIN UPDATE records SET email_trace='{}' WHERE id=NEW.id; END"""

# Schema requirements only: preservation startup must never inspect or repair record contents.
_STARTUP_COLUMNS = {
    "records": {**dict.fromkeys(("created_at address address_norm price agent phone listing_url "
                                "step1 step2 step3 step4 conclusion screenshots notes area email "
                                "quality source price_check price_history email_trace").split(), "TEXT"),
                "id": "INTEGER", "reviewed": "INTEGER", **dict.fromkeys(_SEQ_COL.values(), "INTEGER")},
    "known_addresses": {"id": "INTEGER", "address_norm": "TEXT", "raw": "TEXT", "from_review": "INTEGER"},
    "known_excluded": {**dict.fromkeys("address_norm raw kind reason created_at".split(), "TEXT"),
                       "id": "INTEGER", "record_id": "INTEGER"},
    "smarty_cache": dict.fromkeys("address_norm status standard checked_at".split(), "TEXT"),
    "quota": {"day": "TEXT", "count": "INTEGER"},
    "failed_addresses": dict.fromkeys("address_norm level step reason created_at".split(), "TEXT"),
    "searched_pages": {"search_key": "TEXT", "page": "INTEGER", "visited_at": "TEXT"},
    "mined_suites": dict.fromkeys("address_norm suites note created_at".split(), "TEXT"),
    "page_limits": {"search_key": "TEXT", "total_pages": "INTEGER", "checked_at": "TEXT"},
    "sqlite_sequence": {"name": "", "seq": ""},
}
_STARTUP_PRIMARY_KEYS = {
    "records": ["id"], "known_addresses": ["id"], "known_excluded": ["id"],
    "smarty_cache": ["address_norm"], "quota": ["day"], "failed_addresses": ["address_norm"],
    "searched_pages": ["search_key", "page"], "mined_suites": ["address_norm"],
    "page_limits": ["search_key"], "sqlite_sequence": [],
}


def _startup_sql(sql):
    return re.sub(r"\s+", " ", re.sub(r"\bIF\s+NOT\s+EXISTS\b", "", sql or "", flags=re.I)).strip().rstrip(";").casefold()


def _validate_preserved_startup():
    """Validate an existing disk database with SQLite-enforced read-only access."""
    prefix = "LEGACY_REVIEW_PRESERVE_RECORDS=1: refusing startup without modifying database: "
    con = None
    try:
        if str(config.DB_PATH) == ":memory:":
            raise RuntimeError(prefix + "an existing on-disk database is required")
        path = Path(config.DB_PATH).resolve()
        for suffix in ("-wal", "-shm", "-journal"):
            if path.with_name(path.name + suffix).exists():
                raise RuntimeError(prefix + f"SQLite sidecar {suffix} is present; resolve it offline first")
        uri = path.as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=30)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        if con.execute("PRAGMA query_only").fetchone()[0] != 1:
            raise RuntimeError(prefix + "SQLite query_only is unavailable")
        con.execute("BEGIN")
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, required in _STARTUP_COLUMNS.items():
            if table not in tables:
                raise RuntimeError(prefix + f"missing table {table}")
            columns = {row["name"]: row for row in con.execute(f'PRAGMA table_info("{table}")')}
            for name, declared_type in required.items():
                if name not in columns or columns[name]["type"].upper() != declared_type:
                    raise RuntimeError(prefix + f"missing/incompatible column {table}.{name}")
            primary = [row["name"] for row in sorted(columns.values(), key=lambda row: row["pk"]) if row["pk"]]
            if primary != _STARTUP_PRIMARY_KEYS[table]:
                raise RuntimeError(prefix + f"incompatible primary key for {table}")
        for table in ("known_addresses", "known_excluded"):
            unique_address = False
            for index in con.execute(f'PRAGMA index_list("{table}")').fetchall():
                if index["unique"] and not index["partial"]:
                    name = index["name"].replace('"', '""')
                    keys = [row["name"] for row in con.execute(f'PRAGMA index_info("{name}")')]
                    unique_address |= keys == ["address_norm"]
            if not unique_address:
                raise RuntimeError(prefix + f"missing unique {table}.address_norm constraint")
        trigger = con.execute("SELECT sql FROM sqlite_master WHERE type='trigger' "
                              "AND name='clear_changed_email_trace' AND tbl_name='records'").fetchone()
        if not trigger or _startup_sql(trigger[0]) != _startup_sql(_EMAIL_TRACE_TRIGGER):
            raise RuntimeError(prefix + "missing/incompatible trigger clear_changed_email_trace")
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise RuntimeError(prefix + str(exc)) from exc
    finally:
        if con is not None:
            con.close()


def _renumber_list(con: sqlite3.Connection, conclusion: str) -> None:
    """把某结论列表内的固定显示 ID 重排为连续 1..N（调用方须持锁且在事务内）。"""
    col = _SEQ_COL.get(conclusion)
    if not col:
        return
    con.execute(f"UPDATE records SET {col}=NULL WHERE conclusion!=?", (conclusion,))
    rows = con.execute(
        f"SELECT id FROM records WHERE conclusion=? ORDER BY id", (conclusion,)
    ).fetchall()
    for new, row in enumerate(rows, 1):
        con.execute(f"UPDATE records SET {col}=? WHERE id=?", (new, row["id"]))


def _assign_list_seq(con: sqlite3.Connection, record_id: int, conclusion: str) -> None:
    """把一条记录编入某结论列表：取该列表当前最大固定ID+1（新增记录用）。"""
    col = _SEQ_COL.get(conclusion)
    if not col:
        return
    con.execute(f"UPDATE records SET {col}=NULL WHERE id=?", (record_id,))
    mx = con.execute(f"SELECT MAX({col}) FROM records WHERE conclusion=?",
                     (conclusion,)).fetchone()[0] or 0
    con.execute(f"UPDATE records SET {col}=? WHERE id=?", (mx + 1, record_id))


def _migrate(con: sqlite3.Connection) -> None:
    """轻量迁移：只加列，不动既有数据（线上 app.db 已存在，不能靠建表语句）。"""
    if not any(r["name"] == "from_review" for r in con.execute("PRAGMA table_info(known_addresses)")):
        # 历史收录没有来源，按独立导入保留，不能因一条改判而删除。
        con.execute("ALTER TABLE known_addresses ADD COLUMN from_review INTEGER NOT NULL DEFAULT 0")
    cols = {r["name"] for r in con.execute("PRAGMA table_info(records)")}
    if "source" not in cols:
        con.execute("ALTER TABLE records ADD COLUMN source TEXT DEFAULT ''")
    for col, default in (("price_check", ""), ("price_history", "[]"), ("quality", "{}"), ("email_trace", "{}")):
        if col not in cols:
            con.execute(f"ALTER TABLE records ADD COLUMN {col} TEXT NOT NULL DEFAULT '{default}'")
    con.execute(_EMAIL_TRACE_TRIGGER)
    # 三套独立显示 ID（通过/不通过/待人工各自从1编号、删除递补、平时固定不漂移）
    for col in _SEQ_COL.values():
        if col not in cols:
            con.execute(f"ALTER TABLE records ADD COLUMN {col} INTEGER")
    # 新记录在写入时归一。禁止每次启动再次处理旧键：复合公路号等旧键
    # 再次归一会丢掉剩余路号，也违背历史记录不迁移的约束。
    repair_renamed_views(con, config.SHOTS_DIR)
    # 历史待人工/待核查保留原结论，不在启动时批量改判。
    # 仅恢复未结束的流水线记录，不从历史结论或备注推断重试资格。
    _finish_interrupted(con)
    # 启动时不要按物理 ID 重新洗牌。只有旧库缺号、重号或断号才需要补排。
    for conclusion, col in _SEQ_COL.items():
        n, distinct, first, last = con.execute(
            f"SELECT COUNT(*), COUNT(DISTINCT {col}), MIN({col}), MAX({col}) "
            "FROM records WHERE conclusion=?", (conclusion,)).fetchone()
        if n and (distinct != n or first != 1 or last != n):
            _renumber_list(con, conclusion)


def init_db() -> None:
    with _lock:
        preserve = os.environ.get("LEGACY_REVIEW_PRESERVE_RECORDS")
        if preserve is not None:
            if preserve != "1":
                raise RuntimeError("LEGACY_REVIEW_PRESERVE_RECORDS must be '1' or unset; refusing startup")
            _validate_preserved_startup()
            return
        con = _con()
        try:
            con.executescript(_SCHEMA)
            _migrate(con)
            _separate_known_failures(con)
            con.commit()
        finally:
            con.close()


def _finish_interrupted(con, record_id=None, note="任务结束，该地址未完成核查") -> int:
    sql = """UPDATE records SET conclusion='待重试', notes=?
             WHERE conclusion='核查中' AND IFNULL(source,'')!=''"""
    args = (note,)
    if record_id is not None:
        sql += " AND id=?"
        args += (record_id,)
    # 异常退出后只检查本次恢复的记录，不在启动时扫描或重写其它待重试。
    recovered = con.execute(sql + " RETURNING id,email_trace", args).fetchall()
    for row in recovered:
        _archive_retries(con, kind="finished", record_id=row["id"], previous_trace=row["email_trace"])
    return len(recovered)


def flush_running_records(record_id=None, note="任务结束，该地址未完成核查", *, expected_owner=None) -> int:
    """仅标记仍在核查的流水线记录，保留已经完成的判定。"""
    with _lock:
        con = _con()
        try:
            con.execute("BEGIN IMMEDIATE")
            if expected_owner is not None:
                row = con.execute("SELECT * FROM records WHERE id=?", (record_id,)).fetchone()
                if not _owner_matches(row, expected_owner):
                    return 0
            count = _finish_interrupted(con, record_id, note)
            con.commit()
            return count
        finally:
            con.close()


def _quality_dict(raw) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _quality_json(value) -> str:
    if value is not None and not isinstance(value, dict):
        raise TypeError("quality must be a dictionary")
    return json.dumps(value or {}, ensure_ascii=False, allow_nan=False)


def _qualified_address(address: str, quality: dict) -> str:
    """仅当挂牌地址与已选套间一致时，才允许用该套间补充其他来源。"""
    unit = str(quality.get("unit") or "").strip().casefold()
    if not unit:
        return address
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", unit):
        return ""
    if addrutil.without_unit(address) != address.strip(" ,"):
        return address if unit == addrutil.unit_key(address) else ""
    return f"{address}, Suite {unit}"


def matching_listing_records(address: str, source: str, *, exclude_id=0, limit=10) -> list[dict]:
    """只读查询同一套间的其他来源，拒绝无房号、地址不完整和正在核查的记录。"""
    number = re.match(r"^\s*(\d+)", address or "")
    if not number or not source or not addrutil.unit_key(address) or limit <= 0:
        return []
    con = _con()
    try:
        # 显示地址可能经 USPS 更正，历史 address_norm 不保证与当前地址一致。
        rows = con.execute(
            """SELECT * FROM records WHERE id!=? AND source!='' AND lower(source)!=lower(?)
               AND conclusion!='核查中' AND ltrim(address) LIKE ? ORDER BY created_at DESC, id DESC""",
            (exclude_id, source, number[1] + "%"))
        matches = []
        for row in rows:
            other = _qualified_address(row["address"], _quality_dict(row["quality"]))
            if addrutil.same_listing(address, other):
                matches.append(_row_to_dict(row))
                if len(matches) >= limit:
                    break
        return matches
    finally:
        con.close()


def _find_existing_record_id(con: sqlite3.Connection, address: str,
                             listing_url: str = "", exclude_id: int = 0) -> int:
    return next(_existing_ids(con, address, listing_url, exclude_id), 0)


def _existing_ids(con, address, listing_url, exclude_id):
    """同一链接可展示同栋的多个套间，不能凭链接吞掉另一条明确的挂牌。"""
    norm = normalize(address)
    unit = addrutil.unit_key(address)
    norms = set(_norm_variants(address)) | set(_norm_variants(addrutil.without_unit(address)))
    norms.discard("")
    if norm and norms:
        rows = con.execute(
            "SELECT id,address,quality FROM records WHERE address_norm IN (%s) AND id!=?"
            % ",".join("?" * len(norms)),
            (*sorted(norms), exclude_id))
        for row in rows:
            # 无房号的旧卡片仍可按原楼栋地址重试；有明确房号的候选须核对已选套间。
            other = (_qualified_address(row["address"], _quality_dict(row["quality"]))
                     if unit else row["address"])
            if unit != addrutil.unit_key(other):
                continue
            if unit and addrutil.listing_parts(address) and addrutil.listing_parts(other):
                if not addrutil.same_listing(other, address):
                    continue
            yield int(row["id"])
    url = canonical_listing_url(listing_url)
    if not url:
        return 0
    for row in con.execute("SELECT id,address,quality,listing_url FROM records WHERE id!=? AND "
                           "instr(lower(listing_url),?)>0", (exclude_id, url)):
        if canonical_listing_url(row["listing_url"]) != url:
            continue
        other_unit = addrutil.unit_key(_qualified_address(row["address"], _quality_dict(row["quality"])))
        if not (unit and other_unit and unit != other_unit):
            yield int(row["id"])


def retry_address(row):
    return _qualified_address(row["address"], row["quality"]) or row["address"]


def _retry_matches(con, row):
    """只允许明确同套间的自动拒绝记录作为回写目标。保留其他去重拦截。"""
    address = _qualified_address(row["address"], row["quality"])
    ids = set(_existing_ids(con, address or row["address"], row["listing_url"], row["id"]))
    number = re.match(r"^\s*(\d+)", address)
    if number and addrutil.unit_key(address):
        for other in con.execute("SELECT id,address,quality FROM records WHERE id!=? AND ltrim(address) LIKE ?",
                                 (row["id"], number[1] + "%")):
            if addrutil.same_listing(address, _qualified_address(other["address"], _quality_dict(other["quality"]))):
                ids.add(other["id"])
    matches = []
    for i in sorted(ids):
        raw = con.execute("SELECT * FROM records WHERE id=?", (i,)).fetchone()
        if raw is None:
            return None, f"关联记录 #{i} 已变化，请刷新"
        matches.append({k: raw[k] for k in raw.keys() if k not in _SEQ_COL.values()})
    for other in matches:
        if other["conclusion"] == "通过":
            return None, f"已有通过记录 #{other['id']}，跳过重复挂牌"
    for other in matches:
        if other["reviewed"] or _quality_dict(other["price_check"]).get("manual") or other["conclusion"] != "不通过":
            return None, f"冲突记录 #{other['id']}（{other['conclusion']}，人工复核={other['reviewed']}），跳过"
        if not addrutil.same_listing(address, _qualified_address(other["address"], _quality_dict(other["quality"]))):
            return None, f"与 #{other['id']} 地址或链接重复，但无法确认同一套间，跳过"
    return (matches[0] if matches else None), ""


def retry_skip_reason(row, *, mode="retry"):
    con = _con()
    try:
        target, reason = _retry_matches(con, row)
        if not reason and target and mode == record_retry.LEGACY_FULL_REVIEW:
            return f"与记录 #{target['id']} 重复，专项复核不跨记录合并"
        return reason
    finally:
        con.close()


# 旧记录没有结构化的筛选条件。只认流水线步骤一产生的价格淘汰文案。
_OLD_RANGE = re.compile(r"要求\s*\$([\d,]+)\s*[-–—]\s*\$([\d,]+)\s*/月")
_OLD_LIMIT = re.compile(r"(?:要求\s*≤|是否\s*≤|也已超)\s*\$([\d,]+)\s*/月")
_UNKNOWN_PRICE = re.compile(
    r"^(?:全部 \d+ 个套间均未报价|价格面议/未披露|价格无法换算成月租|套间无有效报价或无法换算成月租|"
    r"单价栏数据异常|套间单价异常|套间报价单位、范围或面积无法核实|报价单位、范围或对应面积无法确认|"
    r"预算内套间缺少有效面积|详情页被反爬拦截，(?:价格字段缺失|整栋折算))")


def _legacy_policy_retry(row, budget, check) -> bool:
    """旧版整楼用途或邮递限制可重新核实，公司数门槛继续保留。"""
    if row["conclusion"] not in ("不通过", "待核查", "待人工"):
        return False
    note = row["notes"] or ""
    if not ((note.startswith("Smarty 未通过") and _obsolete_rejection("Smarty", note))
            or note.startswith(("经营核查：同楼存在经营", "经营核查：首层办公布局",
                                "经营核查：商户归属", "经营核查：同址检索", "经营核查：已启用的同址"))
            or (note.startswith("AI 预筛") and re.search(r"同楼|楼上|纯办公", note))):
        return False
    quality = _quality_dict(row["quality"])
    if quality.get("admission_policy") == "simple-office-v1":
        return False
    low, high = budget
    terms = quality.get("terms") or {}
    monthly = check.get("monthly") or []
    if monthly and not any(low <= m <= high for m in monthly):
        return False
    return not any(isinstance(m, (float, int)) and (m > high or m < low) for m in
                   (terms.get("base_monthly"), terms.get("known_monthly")))


def _can_retry_price(row, budget) -> bool:
    if not budget or not row["source"] or row["reviewed"]:
        return False
    if row["conclusion"] in ("待人工", "待核查"):
        return False  # 历史旧状态只读保留，不因新规则自动重新判定。
    check = json.loads(row["price_check"] or "{}")
    if check.get("manual"):
        return False
    if _legacy_policy_retry(row, budget, check):
        return True
    if row["conclusion"] == "待重试":
        context = _quality_dict(row["quality"]).get("retry_context")
        if isinstance(context, dict) and (last := context.get("technical_retry_at")) is not None:
            if (context.get("budget") == list(budget)
                    and (type(last) not in (int, float) or time.time() < last + 86400)):
                return False
        # 步骤 2 断点在专用队列领取，不能同时被列表卡片从头重跑。
        if check.get("smarty_hold"):
            return False
        resume = check.get("smarty_resume")
        if resume and (time.time() < resume["after"] or (
                resume["budget"] == list(budget) and resume["expires"] > time.time())):
            return False
        return True
    if (row["conclusion"] not in ("不通过", "待核查")
            or any(row[k] for k in ("step2", "step3", "step4"))):
        return False
    low, high = budget
    if check:
        if check.get("pending"):
            return (row["notes"] or "").startswith(("任务结束，该地址未完成核查", "处理异常：",
                                                    "历史残留：核查未完成", "任务中止/异常，未完成验证",
                                                    "采用套间 "))
        if check["budget"] == [low, high]:
            return False
        # 价格缺失时，预算变化后允许重新采集。确知报价时只复查新范围能覆盖的房源。
        return not check["monthly"] or any(low <= m <= high for m in check["monthly"])
    note = row["notes"] or ""
    match = _OLD_RANGE.search(note)
    if match:
        old_low, old_high = (int(n.replace(",", "")) for n in match.groups())
    else:
        limit = _OLD_LIMIT.search(note)
        old_low, old_high = None, int(limit[1].replace(",", "")) if limit else None
    if _UNKNOWN_PRICE.match(note):
        # 老版本有时连上限也没保存。允许首轮补采，之后按结构化预算去重。
        return old_high is None or high != old_high or (old_low is not None and low != old_low)
    if not note.startswith(("所有套间均超预算", "已报价套间均不在预算内", "价格超区间")):
        return False
    if old_high is not None:
        return high > old_high or (old_low is not None and low < old_low)
    return False


_CBRE_MISSING_QUOTE = re.compile(
    r"^(?:全部 \d+ 个套间均未报价|价格面议/未披露|套间报价单位、范围或面积无法核实|价格无法换算成月租|"
    r"报价单位、范围或对应面积无法确认|套间每平方英尺报价|仅有报价区间|套间报价缺少可确认|未读取到套间租金)")


def _cbre_quote_due(row, increment):
    """列表没有套间价。首次缺价隔天再读，连续缺价后降低复查频率。"""
    if (row["source"] != "cbre" or any(increment.get(k) for k in (
            "identity_conflict", "is_campus", "shared_gallery", "spaces_incomplete", "spaces",
            "building_unverified", "term_conflicts", "blocked", "excluded", "gone",
            "requires_verification", "auth_required"))
            or not _CBRE_MISSING_QUOTE.match(row["notes"] or "")):
        return False
    try:
        age = datetime.now() - datetime.fromisoformat(row["created_at"])
        history = json.loads(row["price_history"] or "[]")
    except (TypeError, ValueError, OverflowError):
        return False
    if not isinstance(history, list):
        return False
    repeated = (history and isinstance(history[-1], dict)
                and _CBRE_MISSING_QUOTE.match(str(history[-1].get("notes") or "")))
    return age >= timedelta(days=7 if repeated else 1)


def _changed_listing(row, address, listing_url, budget, increment):
    """同预算只重开相同来源、链接及楼栋的自动价格淘汰记录。"""
    if (not isinstance(increment, dict) or not valid_budget(budget) or not listing_url
            or row["reviewed"] or row["conclusion"] != "不通过" or not row["source"]
            or any(row[k] for k in ("step2", "step3", "step4"))
            or row["source"] != increment.get("source")
            or not addrutil.same_building(address, row["address"])
            or not addrutil.same_building(address, increment.get("address", ""))):
        return False
    url = canonical_listing_url(listing_url)
    if (not url or url != canonical_listing_url(row["listing_url"])
            or url != canonical_listing_url(increment.get("listing_url"))):
        return False
    check = _quality_dict(row["price_check"])
    note = row["notes"] or ""
    if (check.get("manual") or check.get("pending") or check.get("budget") != list(budget)
            or not isinstance(check.get("monthly"), list)
            or not (check["monthly"] or _UNKNOWN_PRICE.match(note)
                    or note.startswith(("已报价套间均不在预算内", "套间每平方英尺报价", "仅有报价区间",
                                         "套间报价缺少可确认", "未读取到套间租金")))):
        return False
    quality = _quality_dict(row["quality"])
    if quality.get("known_archive") or quality.get("conflicts"):
        return False
    current = listing_increment.offers(increment)
    selected = str(quality.get("unit") or "").casefold()
    unit = addrutil.unit_key(address)
    if (not check["monthly"] and not any(current.values()) and _cbre_quote_due(row, increment)
            and (not unit or unit in current and (not selected or selected == unit))
            and addrutil.unit_key(row["address"]) == unit):
        return True
    # 原挂牌只写楼栋，核价曾选中一个套间。新表同时列出原套间和其他明确套间时，
    # 按整张表比较；原始街址中明确写出的房号不能降级为整楼。
    if selected and selected != unit and (
            unit or addrutil.unit_key(row["address"]) or selected not in current or len(current) < 2):
        return False
    return listing_increment.changed(quality, check, current)


def _legacy_cbre_suites(row, address, listing_url, budget, card):
    """旧版只核验了第一间。相同未指定房号的原挂牌允许重新读取一次，重新执行全部核查。"""
    if (not isinstance(card, dict) or card.get("source") != "cbre" or row["source"] != "cbre"
            or not valid_budget(budget) or row["reviewed"] or row["conclusion"] != "不通过"
            or row["notes"] != "无法验证挂牌套间，不能用同楼其他房号代替，本轮跳过"
            or row["step3"] or row["step4"] or row["price_history"] not in (None, "", "[]")
            or any(card.get(k) for k in ("blocked", "gone", "excluded", "identity_conflict",
                                         "is_campus", "building_unverified", "spaces_incomplete",
                                         "term_conflicts", "requires_verification", "auth_required"))):
        return False
    q = _quality_dict(row["quality"])
    context = q.get("retry_context")
    scope = context.get("search_scope") if isinstance(context, dict) else None
    checks = q.get("smarty_checks")
    if (not isinstance(scope, dict) or scope.get("source") != "cbre" or not q.get("unit")
            or q.get("conflicts") or q.get("spaces_incomplete") or q.get("known_archive")
            or not isinstance(checks, list) or not checks
            or any(not isinstance(check, dict) or "unit" in check for check in checks)
            or checks[-1].get("kind") != "missing_suite" or not isinstance(q.get("spaces"), list)
            or _quality_dict(row["price_check"]).get("manual")):
        return False
    url = canonical_listing_url(listing_url)
    if not url or any(not isinstance(v, str) or canonical_listing_url(v) != url
                      for v in (row["listing_url"], scope.get("listing_url"), card.get("listing_url"))):
        return False
    if any(not isinstance(v, str) or addrutil.unit_key(v) or not addrutil.same_building(address, v)
           for v in (row["address"], scope.get("address"), card.get("address"), address)):
        return False
    from .listing_quality import space_unit
    return any(isinstance(s, dict) and s.get("office_status") == "office"
               and s.get("availability") != "unavailable" and not s.get("building_unverified")
               and not s.get("introductory") and type(s.get("monthly")) in (float, int)
               and 0 < s["monthly"] and budget[0] <= s["monthly"] <= budget[1]
               and isinstance(s.get("name"), str) and (unit := space_unit(s))
               and unit != str(q["unit"]).casefold() for s in q["spaces"])


def _can_claim_price(con, rid, address, listing_url, budget, increment=None) -> bool:
    """同链接仍须核实楼栋，且地址与链接不能分别指向两条记录。"""
    row = con.execute("SELECT * FROM records WHERE id=?", (rid,)).fetchone()
    if not row:
        return False
    if increment is not None and row["conclusion"] == "待重试":
        from .recovery import technical_managed
        if technical_managed(_row_to_dict(row)):
            return False
    changed = not _can_retry_price(row, budget)
    if (changed and not _changed_listing(row, address, listing_url, budget, increment)
            and not _legacy_cbre_suites(row, address, listing_url, budget, increment)):
        return False
    other = (_qualified_address(row["address"], _quality_dict(row["quality"]))
             if addrutil.unit_key(address) else row["address"])
    # 列表首次明确一个套间时，旧的整楼价格拒绝仍以同链接原子重查。
    if changed and not addrutil.unit_key(other) and addrutil.unit_key(address):
        if addrutil.unit_key(address) not in listing_increment.offers(increment):
            return False
        other = address
    if addrutil.unit_key(other) != addrutil.unit_key(address):
        return False
    # 与流水线核对详情地址的规则一致，允许卡片多写街区，拒绝邮编或路号冲突。
    from .steps import crexi
    if addrutil.unit_key(address):
        if not addrutil.same_listing(other, address) and (
                normalize_precise(other) != normalize_precise(address)):
            return False
    elif crexi._building_parts(row["address"]) and crexi._building_parts(address):
        if not crexi.same_building(row["address"], address):
            return False
    elif row["address_norm"] not in _norm_variants(address):
        return False
    if _find_existing_record_id(con, address, listing_url, exclude_id=rid):
        return False
    return True


def _retry_quality(quality, budget=None):
    if quality is not None and not isinstance(quality, dict):
        return quality  # 保留非法类型，交给 _quality_json 统一报 TypeError。
    result = dict(quality or {})
    context = dict(result["retry_context"]) if isinstance(result.get("retry_context"), dict) else {}
    checks = result.get("smarty_checks") or []
    if isinstance(checks, list) and checks and isinstance(checks[-1], dict) and checks[-1].get("kind") == "uncertain_delivery":
        context["smarty_delivery_uncertain"] = True
    if valid_budget(budget):
        context["budget"] = list(budget)
    if context:
        result["retry_context"] = context
    return result


def _claim_price_retry(con, rid: int, d: dict, budget=None, *, renumber=True) -> int:
    """在同一个写事务内保存完整旧快照并复用 ID。其他工人只会看到核查中。"""
    old = dict(con.execute("SELECT * FROM records WHERE id=?", (rid,)).fetchone())
    old["quality"] = _quality_dict(old["quality"])
    history = json.loads(old.pop("price_history") or "[]")
    history.append(old)
    con.execute(
        """UPDATE records SET created_at=?,address=?,address_norm=?,listing_url=?,source=?,
           price=?,area=?,agent=?,phone=?,email=?,step1=?,step2='',step3='',step4='',
           conclusion='核查中',notes='',reviewed=0,screenshots='[]',price_check='{"pending":true}',price_history=?,quality=?
           WHERE id=?""",
        (datetime.now().isoformat(timespec="seconds"), d["address"], _record_norm(d["address"]),
         d.get("listing_url", ""), d.get("source", ""), d.get("price", ""), d.get("area", ""),
         d.get("agent", ""), d.get("phone", ""), d.get("email", ""), d.get("step1", ""),
         json.dumps(history, ensure_ascii=False), _quality_json(_retry_quality(d.get("quality"), budget)), rid))
    if renumber:
        _renumber_list(con, old["conclusion"])
    return rid


def recovery_rows(city, sources):
    """只扫描本系统写入的自动补证和续查标记，历史普通失败不追加请求。"""
    con = _con()
    try:
        rows = con.execute("""SELECT * FROM records WHERE reviewed=0
            AND conclusion IN ('待重试','待核查') AND instr(lower(address),lower(?))>0
            AND (instr(price_check,'"smarty_resume"')>0 OR instr(price_check,'"review_after"')>0)
            ORDER BY id""", (city,))
        return [_row_to_dict(r) for r in rows if r["source"] in sources]
    finally:
        con.close()


def technical_rows(city, sources, since, until):
    """按原记录时间挑选待重试，具体故障原因与地点由恢复策略再次校验。"""
    if not city or not sources:
        return []
    con = _con()
    try:
        placeholders = ",".join("?" for _ in sources)
        rows = con.execute(f"""SELECT * FROM records WHERE reviewed=0 AND conclusion='待重试'
            AND source IN ({placeholders}) AND created_at BETWEEN ? AND ?
            AND instr(lower(address),lower(?))>0 ORDER BY created_at,id""", (*sources, since, until, city))
        return [_row_to_dict(r) for r in rows]
    finally:
        con.close()


def claim_recovery(original, attempted_ids, budget, *, explicit=False, cancelled=None, resume=None, decision=None,
                   mode="retry", attempt_id=""):
    """原记录未发生变化才能领取。复用原 ID 并保留领取前的完整快照。"""
    rid = original["id"]
    with _lock:
        con = _con()
        try:
            con.execute("BEGIN IMMEDIATE")
            raw = con.execute("SELECT * FROM records WHERE id=?", (rid,)).fetchone()
            legacy = mode == record_retry.LEGACY_FULL_REVIEW
            if mode not in ("retry", "technical", record_retry.LEGACY_FULL_REVIEW):
                return False
            if mode == "technical" and explicit:
                return False
            if legacy and (not explicit or resume is not None or not attempt_id or decision is None):
                return False
            states = ("待人工", "待核查") if legacy else ("待重试",)
            current = _row_to_dict(raw) if raw else None
            matches = current == original
            if legacy and current:
                # 同批领取前一条会重排展示序号；它不属于证据或人工决定版本。
                matches = ({k: v for k, v in current.items() if k not in _SEQ_COL.values()}
                           == {k: v for k, v in original.items() if k not in _SEQ_COL.values()})
            if (not raw or rid in attempted_ids or raw["reviewed"]
                    or raw["conclusion"] not in states
                    or not matches):
                return False
            check = _quality_dict(raw["price_check"])
            now = time.time()
            if mode == "technical":
                from .recovery import technical_eligible
                identity = retry_address(current)
                if (check.get("manual") or not technical_eligible(current, budget)
                        or _is_known_address(con, identity) or is_failed_address(identity)[0]):
                    return False
            elif explicit:
                if legacy:
                    from .legacy_review import plan_row
                    retry = plan_row(original, budget)
                else:
                    retry = record_retry.plan(original, budget)
                if not retry["eligible"] or retry["requires_budget"]:
                    return False
            elif raw["conclusion"] == "待重试":
                marker = check.get("smarty_resume")
                if not marker or marker["budget"] != list(budget) or not marker["after"] <= now < marker["expires"]:
                    return False
            elif check.get("budget") != list(budget) or not 0 < check.get("review_after", 0) <= now:
                return False
            if explicit and decision is not None:
                target, reason = _retry_matches(con, original)
                decision.update(target=target, reason=reason)
                if reason:
                    return False
                if legacy and target:
                    decision["reason"] = f"与记录 #{target['id']} 重复，专项复核不跨记录合并"
                    return False
            elif _find_existing_record_id(con, raw["address"], raw["listing_url"], exclude_id=rid):
                return False
            # 工人等待写锁期间可能收到停止指令，在事务内首次写入之前再确认。
            if cancelled is not None and cancelled():
                return False
            if mode == "technical":
                quality = _retry_quality(original["quality"], budget)
                quality["retry_context"]["technical_retry_at"] = now
                original = dict(original, quality=quality)
            _claim_price_retry(con, rid, original, budget, renumber=not legacy)
            if legacy:
                quality = _retry_quality(original["quality"], budget)
                quality.setdefault("retry_context", {}).update(
                    review_mode=mode, review_attempt_id=attempt_id,
                    review_origin_revision=record_retry.revision(original))
                con.execute("UPDATE records SET quality=? WHERE id=?", (_quality_json(quality), rid))
                decision.update(mode=mode, attempt_id=attempt_id,
                                origin_revision=record_retry.revision(original),
                                source=original["source"], listing_url=original["listing_url"])
            if resume:
                # 领取与证据恢复在同一事务内，立即取消也不会清掉已完成步骤。
                con.execute("UPDATE records SET screenshots=?,step2=?,step3=?,step4=? WHERE id=?", (
                    json.dumps(original.get("screenshots") or [], ensure_ascii=False),
                    original.get("step2", "") if resume.get("skip_smarty") else "",
                    original.get("step3", "") if resume.get("reuse_r3") else "",
                    original.get("step4", "") if resume.get("reuse_r4") else "", rid))
            con.commit()
            attempted_ids.add(rid)
            return True
        finally:
            con.close()


def city_listing_addresses(city: str, budget=None) -> list:
    """不读取截图和联系信息。核价任务另外标明可重查的旧地址。"""
    con = _con()
    try:
        if budget:
            rows = con.execute(
                "SELECT address,source,conclusion,reviewed,step2,step3,step4,price_check,notes,quality FROM records "
                "WHERE instr(lower(address),lower(?))>0", (city,))
            entries = [(r["address"], r["source"], _can_retry_price(r, budget)) for r in rows]
            entries.extend((r[0], "", False) for r in con.execute(
                "SELECT raw FROM known_addresses WHERE instr(lower(raw),lower(?))>0", (city,)))
            return entries
        return con.execute(
            "SELECT address, source FROM records WHERE instr(lower(address), lower(?)) > 0 "
            "UNION ALL SELECT raw, '' FROM known_addresses WHERE instr(lower(raw), lower(?)) > 0",
            (city, city)).fetchall()
    finally:
        con.close()


def has_record_for_address(address: str, listing_url: str = "",
                           exclude_id: int = 0, *, budget=None, previous_address="", increment=None) -> bool:
    """默认任何结论都去重。采集任务明确传入预算时，允许单独重查价格淘汰项。

    为什么必须有这道闸：收录表只在「通过」时写入，待人工/不通过/核查中的
    记录不进收录表——手动重贴链接或任务重跑时，同一地址会再次走全流程
    重复入库（2026-12-01 用户实证：导出表同一地址出现两行）。records 表
    先按楼栋和明确的套间号查重，链接变体也兼容，但不合并不同明确套间。
    """
    con = _con()
    try:
        rid = _find_existing_record_id(con, previous_address or address, listing_url, exclude_id)
        if not rid:
            return bool(previous_address)
        return not (budget and _can_claim_price(con, rid, address, listing_url, budget, increment))
    finally:
        con.close()


def insert_record(d: dict, *, budget=None, previous_address="", attempted_ids=None, increment=None) -> int:
    """插入或原子领取复核。持锁登记本任务已处理的 ID，避免重复调用付费接口。"""
    addr = d.get("address", "")
    quality = d.get("quality")
    if increment is not None and valid_budget(budget):
        if not isinstance(increment, dict) or increment.get("source") != d.get("source"):
            return 0
        quality = _retry_quality(quality, budget)
        quality["retry_context"]["listing_offers"] = listing_increment.offers(increment)
        d = dict(d, quality=quality)
    identity = (_qualified_address(addr, quality) or addr) if isinstance(quality, dict) else addr
    # 新记录默认"核查中"：流水线跑到判定步骤才会写终局结论。
    # 不再把"待人工"当默认值——否则任务运行中/中断时，半成品记录全堆进人工队列。
    conclusion = d.get("conclusion", "核查中")
    with _lock:
        con = _con()
        try:
            con.execute("BEGIN IMMEDIATE")
            url = d.get("listing_url", "")
            rid = _find_existing_record_id(con, previous_address or identity, url)
            if previous_address or rid:
                if attempted_ids is not None and rid in attempted_ids:
                    return 0
                if not budget or conclusion != "核查中" or not _can_claim_price(con, rid, identity, url, budget, increment):
                    return 0
                old_addr = con.execute("SELECT address FROM records WHERE id=?", (rid,)).fetchone()[0]
                for key in {addr, old_addr}:
                    if is_known_address(key) or is_failed_address(key)[0]:
                        return 0
                _claim_price_retry(con, rid, d, budget)
                con.commit()
                if attempted_ids is not None:
                    attempted_ids.add(rid)
                return rid
            cur = con.execute(
                """INSERT INTO records (created_at, address, address_norm, price, agent,
                     phone, email, listing_url, step1, screenshots, area, source, conclusion, quality)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    datetime.now().isoformat(timespec="seconds"),
                    addr, _record_norm(addr),
                    d.get("price", ""), d.get("agent", ""), d.get("phone", ""),
                    d.get("email", ""), d.get("listing_url", ""),
                    d.get("step1", ""), json.dumps(d.get("screenshots") or [], ensure_ascii=False),
                    d.get("area", ""), d.get("source", ""), conclusion, _quality_json(_retry_quality(d.get("quality"), budget)),
                ),
            )
            new_id = int(cur.lastrowid)
            # 新记录入列即分配所属列表的固定显示 ID（末尾号+1）
            _assign_list_seq(con, new_id, conclusion)
            con.commit()
            if attempted_ids is not None:
                attempted_ids.add(new_id)
            return new_id
        finally:
            con.close()


def recent_broker_contacts(agent):
    """只读取同一具名经纪人近期已通过的名片，调用方还需核对公司、电话和证据。"""
    from .steps.broker_directory import _key

    with _lock:
        con = _con()
        try:
            rows = con.execute("""SELECT agent,phone,email,quality,listing_url,source,address
                                  FROM records WHERE conclusion='通过'
                                  AND phone<>'' AND email<>'' AND
                                  datetime(created_at)>=datetime('now','localtime','-30 days')""").fetchall()
            return [dict(dict(r), quality=_quality_dict(r["quality"])) for r in rows
                    if _key(r["agent"]) == _key(agent)]
        finally:
            con.close()


def shared_broker_phone(agent, phone):
    """只读姓名和号码，检查跨城查询的电话是否已知由其他人共用。"""
    from .steps.broker_directory import _key
    from .steps.contact_quality import _phone_key

    with _lock:
        con = _con()
        try:
            return any(_phone_key(row["phone"]) == phone and _key(row["agent"]) != _key(agent)
                       for row in con.execute("SELECT agent,phone FROM records WHERE phone<>''"))
        finally:
            con.close()


def save_verified_email(original, result, *, trace_only=False):
    """只写入原来那条已通过的记录，并在同一事务保留核价、选图等证据。"""
    from .steps.contact_quality import _phone_key, is_missing_contact
    with _lock:
        con = _con()
        try:
            con.execute("BEGIN IMMEDIATE")
            raw = con.execute("SELECT * FROM records WHERE id=?", (original["id"],)).fetchone()
            row = _row_to_dict(raw) if raw else None
            if (not same_photo_record(row, original) or row["conclusion"] != "通过"
                    or any(row[k] != original.get(k) for k in ("agent", "email", "phone"))):
                return False
            quality = row["quality"]
            if quality.get("broker_context") != (original.get("quality") or {}).get("broker_context"):
                return False

            trace_json = _quality_json(result.get("email_trace") or {})
            if trace_only:
                if not result.get("email_trace"):
                    return False
                con.execute("UPDATE records SET email_trace=? WHERE id=?", (trace_json, row["id"]))
                con.commit()
                return True
            new_email = str(result.get("email") or "").strip().lower()
            new_phone = str(result.get("phone") or "").strip()
            channels = quality.setdefault("contact_channels", [])
            missing = quality.get("missing") if isinstance(quality.get("missing"), list) else []
            meta = {k: result.get(k, "") for k in ("kind", "source", "url")}
            meta["score"] = result.get("score", 0)

            updated = False
            email_val = row["email"]
            phone_val = row["phone"]

            if new_email and is_missing_contact(row.get("email")):
                email_val = new_email
                quality.setdefault("contacts", {})["email"] = dict((result.get("field_sources") or {}).get("email", meta))
                if "邮箱" not in channels:
                    channels.append("邮箱")
                if "邮箱" in missing:
                    missing.remove("邮箱")
                    quality["filled"] = quality.get("filled", 0) + 1
                updated = True

            if new_phone and _phone_key(new_phone) and is_missing_contact(row.get("phone")):
                phone_val = new_phone
                quality.setdefault("contacts", {})["phone"] = dict((result.get("field_sources") or {}).get("phone", meta))
                if "电话" not in channels:
                    channels.append("电话")
                if "电话" in missing:
                    missing.remove("电话")
                    quality["filled"] = quality.get("filled", 0) + 1
                updated = True

            if not updated:
                return False

            con.execute("UPDATE records SET email=?, phone=?, quality=?, email_trace=? WHERE id=?",
                        (email_val, phone_val, _quality_json(quality), trace_json, row["id"]))
            con.commit()
            return True
        finally:
            con.close()


def save_street_export(record_id: int, original: dict, choices: dict) -> bool:
    """只写入属于该记录的视角选择。打开复核页后截图或其他证据有变则拒绝覆盖。"""
    with _lock:
        con = _con()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM records WHERE id=?", (record_id,)).fetchone()
            if not row or _row_to_dict(row) != original:
                return False
            quality = {**original["quality"], "street_export": choices}
            con.execute("UPDATE records SET quality=? WHERE id=?", (_quality_json(quality), record_id))
            con.commit()
            return True
        finally:
            con.close()


def same_photo_record(current, original):
    """物理编号可重排，后台补图必须同时核对所取挂牌的身份。"""
    return bool(current and original and all(current.get(k) == original.get(k) for k in
                ("id", "created_at", "address", "source", "listing_url")))


def save_photo_backfill(original, paths):
    """在同一事务内复核归属并写回，避免覆盖任务期间的重新核查或人工选图。"""
    with _lock:
        con = _con()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM records WHERE id=?", (original["id"],)).fetchone()
            current = _row_to_dict(row) if row else None
            if (not same_photo_record(current, original) or current["screenshots"] != original.get("screenshots")
                    or current["quality"].get("street_export") != (original.get("quality") or {}).get("street_export")):
                return False
            extra = local_shots(current["id"], paths, config.SHOTS_DIR)
            if not extra:
                return False
            shots = list(dict.fromkeys(current["screenshots"] + extra))
            con.execute("UPDATE records SET screenshots=? WHERE id=?",
                        (json.dumps(shots, ensure_ascii=False), current["id"]))
            con.commit()
            return True
        finally:
            con.close()


def update_record(record_id: int, *, price_check=None, expected_record=None, **fields) -> bool | None:
    """指定快照时仅在记录仍一致时写入并返回成功标志。无快照时保留原有返回值。"""
    old = expected_record if expected_record is not None else get_record(record_id)
    old_conclusion = (old or {}).get("conclusion") or ""
    archive = (old or {}).get("quality", {}).get("retry_archive")
    if old_conclusion == "无法重试" and isinstance(archive, dict):
        if "quality" in fields:
            fields["quality"] = {**(fields["quality"] or {}), "retry_archive": archive}
        if (archive.get("kind") == "missing_identity" and not archive.get("blocked_reason")
                and "conclusion" not in fields and not fields.get("reviewed")
                and any(k in fields and fields[k] != old[k] for k in ("address", "listing_url"))):
            # 先用原核查证据和补齐的身份复核，不能靠编辑清空证据而绕过限制。
            proposed = dict(old, conclusion="待重试", address=fields.get("address", old["address"]),
                            listing_url=fields.get("listing_url", old["listing_url"]))
            if archive.get("unit"):
                proposed["quality"] = dict(old["quality"], unit=archive["unit"])
            if record_retry.plan(proposed)["eligible"]:
                expected_record = old
                fields["conclusion"] = "待重试"
                if fields.get("notes", old["notes"]) == archive.get("reason"):
                    fields["notes"] = archive.get("previous_notes", "")
    cleared_quality = "quality" in fields and fields["quality"] == {}
    if (old and isinstance(fields.get("quality"), dict) and "street_export" not in fields["quality"]
            and isinstance(old["quality"].get("street_export"), dict)
            and all(k not in fields or fields[k] == old[k] for k in ("address", "source", "listing_url"))):
        # 重试替换核查证据或人工清空核价时，只保留同一挂牌仍在用的图片选择（含排除）。
        shots = fields.get("screenshots", old["screenshots"]) or []
        names = {Path(path).name for path in shots if isinstance(path, str) and path}
        choices = {name: value for name, value in old["quality"]["street_export"].items() if name in names}
        if choices:
            fields["quality"] = {**fields["quality"], "street_export": choices}
    if old and "quality" in fields and old["quality"].get("archived_shots"):
        fields["quality"] = {**(fields["quality"] or {}), "archived_shots": old["quality"]["archived_shots"]}
    if (old and "quality" in fields and old["quality"].get("known_archive")
            and all(k not in fields or fields[k] == old[k] for k in ("address", "source", "listing_url"))):
        fields["quality"] = {**(fields["quality"] or {}), "known_archive": old["quality"]["known_archive"]}
    if old and "quality" in fields:
        previous = _retry_quality(old["quality"]).get("retry_context") or {}
        old_check = _quality_dict(old.get("price_check"))
        old_resume = old_check.get("smarty_resume") or {}
        if isinstance(old_resume, dict) and isinstance(old_resume.get("after"), (int, float)):
            previous["smarty_retry_after"] = old_resume["after"]
        fields["quality"] = _retry_quality(fields["quality"])
        if previous:
            context = {**fields["quality"].get("retry_context", {}), **previous}
            fields["quality"]["retry_context"] = context
    elif old and ("notes" in fields or "conclusion" in fields):
        old_check = _quality_dict(old.get("price_check"))
        old_resume = old_check.get("smarty_resume") or {}
        if isinstance(old_resume, dict) and isinstance(old_resume.get("after"), (int, float)):
            quality = _retry_quality(old["quality"])
            quality.setdefault("retry_context", {})["smarty_retry_after"] = old_resume["after"]
            fields["quality"] = quality
    if (old and not cleared_quality and fields.get("quality") and "verification" not in fields["quality"]
            and old["quality"].get("verification")):
        fields["quality"] = {**fields["quality"], "verification": old["quality"]["verification"]}
    cols, vals = [], []
    if (price_check is None and old_conclusion in ("不通过", "待核查", "待重试")
            and (old.get("price_check") or old["notes"])
            and any(k in fields and fields[k] != old[k] for k in
                    ("address", "listing_url", "price", "area", "agent", "phone", "email", "source", "notes", "conclusion", "reviewed",
                     "step2", "step3", "step4"))):
        # 人工修改过的淘汰决定优先，不能让旧预算标记再次覆盖。
        price_check = {"manual": True}
    if price_check is not None:
        cols.append("price_check")
        vals.append(json.dumps(price_check))
    for k, v in fields.items():
        if k not in _UPDATABLE:
            continue
        if k == "screenshots":
            v = json.dumps(v or [], ensure_ascii=False)
        if k == "quality":
            v = _quality_json(v)
        if k == "address" and v:
            cols.append("address_norm")
            vals.append(_record_norm(v))
        cols.append(k)
        vals.append(v)
    if not cols:
        return False if expected_record is not None else None
    with _lock:
        con = _con()
        try:
            if expected_record is not None or getattr(_automatic, "owner", None):
                con.execute("BEGIN IMMEDIATE")
            if expected_record is not None:
                current = con.execute("SELECT * FROM records WHERE id=?", (record_id,)).fetchone()
                if not current or _row_to_dict(current) != expected_record:
                    return False
            _protect_manual(con, record_id)
            new_conclusion = str(fields.get("conclusion") or "")
            finishing_retry = old_conclusion in ("核查中", "无法重试") and new_conclusion == "待重试"
            sql = f"UPDATE records SET {', '.join(f'{c}=?' for c in cols)} WHERE id=?"
            # RETURNING 取得 AFTER 触发器清空之前的记录，仅供同事务归档时恢复。
            if finishing_retry:
                sql += " RETURNING email_trace"
            updated = con.execute(sql, (*vals, record_id))
            trace = updated.fetchone() if finishing_retry else None
            # 编号与结论一并提交，避免退出写锁后人工改判导致二次重排。
            if new_conclusion and new_conclusion != old_conclusion:
                _assign_list_seq(con, record_id, new_conclusion)
                if old_conclusion in _SEQ_COL:
                    _renumber_list(con, old_conclusion)
                if trace:
                    same_contact = all(k not in fields or fields[k] == old[k] for k in
                                       ("address", "source", "listing_url", "agent", "phone", "email"))
                    _archive_retries(con, kind="finished", record_id=record_id,
                                     previous_trace=trace["email_trace"] if same_contact else None)
            con.commit()
            return True if expected_record is not None else None
        finally:
            con.close()


def set_record_display_address(record_id: int, address: str) -> None:
    """只改 records.address（列表/导出显示的 USPS 标准地址），不动 address_norm。

    address_norm 是楼栋级去重和 Smarty 缓存的 key，必须继续指向原始挂牌地址，
    否则换成标准地址后会再次调用 Smarty、也会破坏既有去重结果。
    """
    if not address:
        return
    with _lock:
        con = _con()
        try:
            if getattr(_automatic, "owner", None):
                con.execute("BEGIN IMMEDIATE")
            _protect_manual(con, record_id)
            con.execute("UPDATE records SET address=? WHERE id=?", (address, record_id))
            con.commit()
        finally:
            con.close()


def _row_to_dict(row: sqlite3.Row, *, include_trace=False) -> dict:
    d = dict(row)
    raw_trace = d.pop("email_trace", None)
    d["quality"] = _quality_dict(d.get("quality"))
    if include_trace and raw_trace and raw_trace != "{}":
        d["quality"]["email_trace"] = _quality_dict(raw_trace)
    d["price_history"] = json.loads(d.get("price_history") or "[]")
    d["retry34"] = bool(d.get("conclusion") == "待重试" and d.get("reviewed")
                        and _quality_dict(d.get("price_check")).get("retry34"))
    try:
        d["screenshots"] = local_shots(d["id"], json.loads(d.get("screenshots") or "[]"), config.SHOTS_DIR,
                                       d["quality"].get("archived_shots"))
    except Exception:
        d["screenshots"] = []
    return d


def records_stats(keyword: str = "", source: str = "", date: str = "", direct_only: bool = False) -> dict:
    """记录计数（给页面顶部的统计条用）。

    故意不吃 conclusion 过滤：点了「通过」之后其它数字仍要显示真实值，
    否则每点一次筛选，别的分类全变 0，看不出总量。keyword/source/date 跟着变。
    """
    conds, args = [], []
    if direct_only:
        conds.append("has_direct_contact(agent, phone, email)")
    if source:
        conds.append("source=?")
        args.append(source.strip().lower())
    if date:
        conds.append("substr(created_at,1,10)=?")
        args.append(date)
    if keyword:
        like = f"%{keyword}%"
        conds.append("(address LIKE ? OR agent LIKE ? OR phone LIKE ? OR email LIKE ?"
                     " OR listing_url LIKE ? OR notes LIKE ?)")
        args += [like] * 6
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    con = _con()
    try:
        out = {"通过": 0, "不通过": 0, "待人工": 0, "待重试": 0, "待核查": 0, "核查中": 0}
        for k, n in con.execute(
                "SELECT conclusion, COUNT(*) FROM records" + where + " GROUP BY conclusion",
                args).fetchall():
            out[k or "其他"] = n
        out["total"] = sum(out.values())
        out["reviewed"] = con.execute(
            "SELECT COUNT(*) FROM records" + where
            + (" AND " if where else " WHERE ") + "reviewed=1", args).fetchone()[0]
        return out
    finally:
        con.close()


def list_records(conclusion: str = "", keyword: str = "",
                 source: str = "", date: str = "", direct_only: bool = False, *, include_trace=False,
                 visible: int = 0, offset: int = 0) -> list[dict]:
    """核查记录列表（已通过按显示编号倒序，其余按物理 ID 倒序）。
    conclusion 精确过滤；keyword 模糊匹配地址/中介/电话/邮箱/网址；
    source 按步骤1 数据源过滤（loopnet / crexi，两条线分开查看）；
    date 为 YYYY-MM-DD，只返回当天创建的记录（按日期导出用）。

    返回的每条记录带 seq：所属结论列表的固定显示 ID（存库，1..N 连续）。
    通过/不通过/待人工各自独立编号；删除时该列表重排递补；平时切筛选/刷新不漂移。
    "全部结论"视图用物理 id 在全部记录中的时间正序序号（仅展示用，不用于选择）。
    """
    # visible=0 保留原有完整列表。首屏附带未展开记录的选择及邮箱信息，续页只取新增行。
    args = []
    conds = []
    if direct_only:
        conds.append("has_direct_contact(agent, phone, email)")
    if conclusion:
        conds.append("conclusion=?")
        args.append(conclusion)
    if source:
        conds.append("source=?")
        args.append(source.strip().lower())
    if date:
        conds.append("substr(created_at,1,10)=?")
        args.append(date)
    if keyword:
        like = f"%{keyword}%"
        conds.append("(address LIKE ? OR agent LIKE ? OR phone LIKE ? OR email LIKE ?"
                     " OR listing_url LIKE ? OR notes LIKE ?)")
        args += [like] * 6
    where = " WHERE " + " AND ".join(conds) if conds else ""
    # 老房源复核通过也会取得新的 seq_pass，应与新通过房源一样排在前面。
    # 仅改变读取顺序，不重编任何编号；缺失/零编号仍沿用显示端的物理 ID 回退。
    sort_key = "COALESCE(NULLIF(seq_pass, 0), id)" if conclusion == "通过" else "id"
    order_by = f"{sort_key} DESC, id DESC" if conclusion == "通过" else "id DESC"
    sql = "SELECT * FROM records" + where + " ORDER BY " + order_by
    con = _con()
    try:
        summaries = []
        total = None
        if visible > 0:
            offset = max(0, offset)
            con.execute("BEGIN")
            rows = con.execute(sql + " LIMIT ? OFFSET ?", [*args, visible, offset]).fetchall()
            if not offset and len(rows) == visible:
                # 同一读快照中按相同排序键续读，避免老房源新通过后遗漏或重复摘要。
                # 隐藏行不解析核查日志、不遍历截图目录。
                columns = ("id,created_at,source,address,agent,phone,email,listing_url,conclusion,"
                           "seq_pass,seq_fail,seq_manual")
                if include_trace:
                    columns += """, email_trace, CASE WHEN conclusion='通过' AND json_valid(quality)
                                    THEN json_extract(quality,'$.contacts.email') END AS email_proof"""
                last = rows[-1]
                last_key = (last["seq_pass"] or last["id"]) if conclusion == "通过" else last["id"]
                summaries = con.execute(
                    "SELECT " + columns + " FROM records" + where +
                    (" AND " if where else " WHERE ") + f"({sort_key}, id) < (?, ?) ORDER BY " + order_by,
                    [*args, last_key, last["id"]]).fetchall()
            elif offset and not conclusion:
                total = con.execute("SELECT COUNT(*) FROM records" + where, args).fetchone()[0] - offset
            con.commit()
        else:
            rows = con.execute(sql, args).fetchall()
        out = [_row_to_dict(r, include_trace=include_trace) for r in rows]
        for row in summaries:
            d = dict(row)
            trace = d.pop("email_trace", None)
            proof = d.pop("email_proof", None)
            d["quality"] = {}
            if trace and trace != "{}":
                d["quality"]["email_trace"] = _quality_dict(trace)
            if proof:
                d["quality"]["contacts"] = {"email": _quality_dict(proof)}
            out.append(d)
        if conclusion:
            # 有明确结论范围：直接用存库的固定显示 ID
            for d in out:
                d["seq"] = d.get(_SEQ_COL.get(conclusion, "")) or d["id"]
        else:
            # 全部记录视图：物理 id 时间正序序号（仅展示）
            n = total if total is not None else len(out)
            for i, d in enumerate(out):
                d["seq"] = n - i
        return out
    finally:
        con.close()


def record_dates(source: str = "", keyword: str = "", direct_only: bool = False) -> list[dict]:
    """有记录的日期清单（倒序）+ 每天条数，给记录页的日期筛选下拉。"""
    conds, args = [], []
    if direct_only:
        conds.append("has_direct_contact(agent, phone, email)")
    if source:
        conds.append("source=?")
        args.append(source.strip().lower())
    if keyword:
        like = f"%{keyword}%"
        conds.append("(address LIKE ? OR agent LIKE ? OR phone LIKE ? OR email LIKE ?"
                     " OR listing_url LIKE ? OR notes LIKE ?)")
        args += [like] * 6
    where = " WHERE " + " AND ".join(conds) if conds else ""
    con = _con()
    try:
        rows = con.execute(
            "SELECT substr(created_at,1,10) AS date, COUNT(*) AS n"
            " FROM records" + where + " GROUP BY date ORDER BY date DESC", args).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def resolve_record_ids(seq_expr: str, conclusion: str = "") -> list[int]:
    """把用户输入的显示 ID 表达式解析成物理主键 id 列表。

    显示 ID 是存库的固定编号：通过/不通过/待人工三套独立（seq_pass/seq_fail/
    seq_manual），删除才递补、平时不漂移。conclusion 为空时按"全部记录"的
    时间正序序号解析（仅兼容旧行为，前端固定传 conclusion）。
    """
    seqs = parse_id_expression(seq_expr)
    if not seqs:
        return []
    con = _con()
    try:
        col = _SEQ_COL.get(conclusion)
        if col:
            marks = ",".join("?" * len(seqs))
            rows = con.execute(
                f"SELECT id, {col} AS s FROM records WHERE conclusion=?"
                f" AND {col} IN ({marks})", (conclusion, *seqs)).fetchall()
            id_by_seq = {r["s"]: r["id"] for r in rows}
        elif conclusion:
            # 与 list_records 一致，临时状态展示物理 ID，不能套用全部列表的序号。
            rows = con.execute("SELECT id FROM records WHERE conclusion=?", (conclusion,))
            id_by_seq = {r["id"]: r["id"] for r in rows}
        else:
            rows = con.execute("SELECT id FROM records ORDER BY id").fetchall()
            id_by_seq = {i: r["id"] for i, r in enumerate(rows, 1)}
        return [id_by_seq[s] for s in seqs if s in id_by_seq]
    finally:
        con.close()


def records_by_ids(ids):
    """按本次任务的物理主键读回图片和核查结果，兼容 SQLite 参数数量限制。"""
    con = _con()
    rows = {}
    try:
        for start in range(0, len(ids), 500):
            group = ids[start:start + 500]
            marks = ",".join("?" for _ in group)
            for row in con.execute(f"SELECT * FROM records WHERE id IN ({marks})", group):
                rows[row["id"]] = _row_to_dict(row)
        return rows
    finally:
        con.close()


def get_record(record_id: int, *, include_trace=False):
    con = _con()
    try:
        row = con.execute("SELECT * FROM records WHERE id=?", (record_id,)).fetchone()
        return _row_to_dict(row, include_trace=include_trace) if row else None
    finally:
        con.close()


def delete_record(record_id: int) -> bool:
    """删除单条记录；和批量删除一样，删除后把剩余 ID 连续递补。"""
    return delete_records([record_id]) > 0


def delete_records(ids: list) -> int:
    """按 id 批量删除核查记录（记录页「删除选中」用）。返回实际删除条数。

    删除和 ID 递补在同一个事务/同一把锁里完成：大 ID 往小 ID 补，
    剩余记录始终保持 1..N 连续，下一条新增记录从 N+1 开始。
    """
    raw_ids = ids or []
    ids, seen = [], set()
    for item in raw_ids:
        s = str(item).strip()
        if s.isdigit():
            v = int(s)
            if v > 0 and v not in seen:
                seen.add(v)
                ids.append(v)
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    with _lock:
        con = _con()
        try:
            # 先记住被删记录所属的结论列表，删完后各自重排递补
            affected = [r[0] for r in con.execute(
                f"SELECT DISTINCT conclusion FROM records WHERE id IN ({marks})",
                ids).fetchall()]
            cur = con.execute(f"DELETE FROM records WHERE id IN ({marks})", ids)
            deleted = cur.rowcount
            if deleted:
                _compact_record_ids(con)
                for conclusion in affected:
                    _renumber_list(con, conclusion)
            con.commit()
            return deleted
        finally:
            con.close()


# ---------- 已检查页记忆（同一搜索条件不重复翻同一页） ----------

def page_key(city: str, state: str, price_min: int, price_max: int,
             source: str = "loopnet") -> str:
    """翻页记忆按「数据源」隔离：LoopNet 与 Crexi 的总页数/页码互不相干。"""
    src = str(source or "loopnet").strip().lower()
    # Office 搜索的页序/总数与旧全品类不兼容；只换键，不迁移或删除历史数据。
    scope = "|office-v1" if src in {"loopnet", "crexi", "cbre"} else ""
    return (f"{src}{scope}|{str(city).strip().lower()}|{str(state).strip().lower()}"
            f"|{int(price_min)}-{int(price_max)}")


def page_interval_hours(key):
    return 6 if key.startswith("officespace|") else 24


def page_window(key, *, max_age_hours=None):
    """页码与末页证据使用同一时钟。任一证据过期即允许重新检查。"""
    hours = page_interval_hours(key) if max_age_hours is None else max_age_hours
    now = datetime.now()

    def expiry(stamp):
        try:
            start = datetime.fromisoformat(stamp)
            end = start + timedelta(hours=hours)
            return end if start <= now < end else None
        except (TypeError, ValueError, OverflowError):
            return None

    con = _con()
    try:
        limit = con.execute("SELECT total_pages,checked_at FROM page_limits WHERE search_key=?", (key,)).fetchone()
        rows = con.execute("SELECT page,visited_at FROM searched_pages WHERE search_key=?", (key,)).fetchall()
    finally:
        con.close()
    fresh = {page: end for page, stamp in rows if (end := expiry(stamp))}
    until = expiry(limit[1]) if limit else None
    total = limit[0] if until else 0
    complete = 0 < total <= len(fresh) and all(i in fresh for i in range(1, total + 1))
    due = min(until, min(fresh[i] for i in range(1, total + 1))) if complete else None
    return set(fresh), total, due


def page_seen_set(key: str, max_age_hours=None) -> set:
    return page_window(key, max_age_hours=max_age_hours)[0]


def page_mark(key: str, page_no: int) -> None:
    with _lock:
        con = _con()
        try:
            con.execute(
                "INSERT OR REPLACE INTO searched_pages (search_key, page, visited_at) VALUES (?,?,?)",
                (key, int(page_no), datetime.now().isoformat(timespec="seconds")))
            con.commit()
        finally:
            con.close()


def mark_completed_pages(pages):
    """多源并行时整批提交断点，避免跨源同址证据只记住了其中一页。"""
    with _lock:
        con = _con()
        try:
            now = datetime.now().isoformat(timespec="seconds")
            con.executemany("INSERT OR REPLACE INTO searched_pages (search_key, page, visited_at)"
                            " VALUES (?,?,?)", [(key, int(number), now) for key, number in pages])
            con.commit()
        finally:
            con.close()


def page_reset(key: str) -> int:
    """把该条件的翻页记录清空（所有页都查过时重置一轮）。"""
    with _lock:
        con = _con()
        try:
            cur = con.execute("DELETE FROM searched_pages WHERE search_key=?", (key,))
            con.commit()
            return cur.rowcount
        finally:
            con.close()


# ---------- 真实末页探测结果（列表页条数估值靠不住，实测一次就记住） ----------

def page_limit_get(key: str, max_age_days=None) -> int:
    hours = None if max_age_days is None else max_age_days * 24
    return page_window(key, max_age_hours=hours)[1]


def page_limit_set(key: str, total_pages: int) -> None:
    with _lock:
        con = _con()
        try:
            con.execute(
                "INSERT OR REPLACE INTO page_limits (search_key, total_pages, checked_at) "
                "VALUES (?,?,?)",
                (key, int(total_pages), datetime.now().isoformat(timespec="seconds")))
            con.commit()
        finally:
            con.close()


# ---------- 历史清理 ----------

def history_stats() -> dict:
    """各历史表当前条数（给前端清空前确认用）。"""
    con = _con()
    try:
        return {
            "records": con.execute("SELECT COUNT(*) FROM records").fetchone()[0],
            "failed": con.execute("SELECT COUNT(*) FROM failed_addresses").fetchone()[0],
            "known": con.execute("SELECT COUNT(*) FROM known_addresses").fetchone()[0],
            "smarty_cache": con.execute("SELECT COUNT(*) FROM smarty_cache").fetchone()[0],
        }
    finally:
        con.close()


def clear_history(include_known: bool = False, include_smarty_cache: bool = False) -> dict:
    """清空历史查验痕迹：核查记录 + 失败档案（可选 收录地址表 / Smarty 缓存）。

    失败档案不跟着清的话，历史淘汰过的地址仍会被快速跳过，随机抽页拿到
    的候选依旧跑不动；收录表默认保留（那是已通过的成果），要一起清需显式传参。
    """
    with _lock:
        con = _con()
        try:
            out = {
                "records": con.execute("DELETE FROM records").rowcount,
                "failed": con.execute("DELETE FROM failed_addresses").rowcount,
                "searched_pages": con.execute("DELETE FROM searched_pages").rowcount,
                "known": 0,
                "smarty_cache": 0,
            }
            if include_known:
                out["known"] = con.execute("DELETE FROM known_addresses").rowcount
            if include_smarty_cache:
                out["smarty_cache"] = con.execute("DELETE FROM smarty_cache").rowcount
            # 记录自增 ID 归零，清空后重新从 #1 开始归档
            con.execute("DELETE FROM sqlite_sequence WHERE name='records'")
            con.commit()
            return out
        finally:
            con.close()


# ---------- 收录地址表 ----------

def count_known() -> int:
    con = _con()
    try:
        return con.execute("SELECT COUNT(*) FROM known_addresses").fetchone()[0]
    finally:
        con.close()


def _is_known_address(con, address: str) -> bool:
    norms = [n for n in _norm_variants(address) if n]
    if not norms:
        return False
    known = con.execute("SELECT from_review FROM known_addresses WHERE address_norm IN (%s)"
                        % ",".join("?" * len(norms)), norms).fetchall()
    if not known or not addrutil.unit_key(address) or any(not r[0] for r in known):
        return bool(known)
    # 独立导入的收录表仍按楼栋拦截。核查收录且双方房号明确时才区分套间。
    passed = con.execute("SELECT address,quality FROM records WHERE conclusion='通过' AND address_norm IN (%s)"
                         % ",".join("?" * len(norms)), norms).fetchall()
    for raw in passed:
        other = _qualified_address(raw["address"], _quality_dict(raw["quality"]))
        if not addrutil.unit_key(other) or addrutil.unit_key(other) == addrutil.unit_key(address):
            return True
    return not passed


def is_known_address(address: str) -> bool:
    con = _con()
    try:
        return _is_known_address(con, address)
    finally:
        con.close()


def _archive_retries(con, *, kind="known", record_id=None, expected_record=None, cancelled=None,
                     previous_trace=None) -> int:
    """调用方持有写事务。单条核查收尾时先查收录，再判断原挂牌身份和预算。"""
    sql = "SELECT id,address,quality FROM records WHERE conclusion='待重试'"
    if record_id is not None:
        sql += " AND id=?"
    candidates = con.execute(sql, () if record_id is None else (record_id,)).fetchall()
    count = 0
    for rid, address, saved_quality in candidates:
        known = _is_known_address(con, _qualified_address(address, _quality_dict(saved_quality)) or address)
        if kind != "finished" and kind != ("known" if known else "unretryable"):
            continue
        row = con.execute("SELECT * FROM records WHERE id=?", (rid,)).fetchone()
        if expected_record is not None and _row_to_dict(row) != expected_record:
            continue
        quality = _quality_dict(row["quality"])
        if known:
            conclusion = "已收录"
            reason = "地址已在收录表中，停止重试，原核查未完成"
            quality["known_archive"] = {"reason": reason, "previous_notes": row["notes"]}
        else:
            saved = dict(row, quality=quality)
            decision = record_retry.plan(saved)
            if decision["eligible"] and decision["requires_budget"]:
                archive_kind, reason = "missing_budget", "历史记录未保存原预算，无法自动核查"
            elif not decision["eligible"] and decision["reason"] == record_retry.MISSING_IDENTITY:
                archive_kind, reason = "missing_identity", decision["reason"]
            else:
                continue
            conclusion = "无法重试"
            quality["retry_archive"] = {"kind": archive_kind, "reason": reason, "previous_notes": row["notes"]}
            if quality.get("unit"):
                quality["retry_archive"]["unit"] = quality["unit"]
            blocked = record_retry.saved_rejection(saved)
            if blocked:
                quality["retry_archive"]["blocked_reason"] = blocked
        if cancelled is not None and cancelled():
            break
        con.execute("""UPDATE records SET conclusion=?, notes=?, quality=?
                       WHERE id=? AND conclusion='待重试'""", (conclusion, reason, _quality_json(quality), rid))
        # clear_changed_email_trace 触发器会随结论变更清空历史证据，归档没有更改联系人。
        trace = previous_trace if previous_trace is not None else row["email_trace"]
        if trace != "{}":
            con.execute("UPDATE records SET email_trace=? WHERE id=?", (trace, rid))
        count += 1
    return count


def _archive_saved_retries(kind, expected_record, cancelled) -> int:
    with _lock:
        con = _con()
        try:
            con.execute("BEGIN IMMEDIATE")
            count = _archive_retries(
                con, kind=kind, record_id=expected_record["id"] if expected_record is not None else None,
                expected_record=expected_record, cancelled=cancelled)
            con.commit()
            return count
        finally:
            con.close()


def archive_known_retries(*, expected_record=None, cancelled=None) -> int:
    """清理存量重复项。传入排队快照时，仅处理该条且要求领取前内容未变化。"""
    return _archive_saved_retries("known", expected_record, cancelled)


def archive_unretryable_retries(*, expected_record=None, cancelled=None) -> int:
    """归档缺原挂牌身份或需手填原预算的待重试，不移走仍在冷却中的记录。"""
    return _archive_saved_retries("unretryable", expected_record, cancelled)


def reject_street_review(row):
    """只锁定本条不通过结论，保留原核查证据、选图和失败序号。"""
    with _lock:
        con = _con()
        try:
            con.execute("BEGIN IMMEDIATE")
            raw = con.execute("SELECT * FROM records WHERE id=?", (row["id"],)).fetchone()
            from .manual_street import photo_shortage
            if not raw or raw["reviewed"] or _row_to_dict(raw) != row or (
                    raw["conclusion"] != "不通过" and not photo_shortage(row)):
                raise ManualReviewPreserved("记录已更新，请重新查看")
            check = _quality_dict(raw["price_check"])
            check.update(manual=True, street_rejected_at=datetime.now().astimezone().isoformat(timespec="seconds"))
            con.execute("UPDATE records SET conclusion='不通过', reviewed=1, price_check=? WHERE id=?",
                        (json.dumps(check, ensure_ascii=False), row["id"]))
            if row["conclusion"] == "待重试":
                _assign_list_seq(con, row["id"], "不通过")
            con.commit()
        finally:
            con.close()


def approve_street_review(row, quality, message):
    """在一次写事务中复核原记录、重复收录与人工选图，保留原始判定快照。"""
    with _lock:
        con = _con()
        try:
            con.execute("BEGIN IMMEDIATE")
            rid = row["id"]
            raw = con.execute("SELECT * FROM records WHERE id=?", (rid,)).fetchone()
            from .manual_street import photo_shortage
            if not raw or _row_to_dict(raw) != row or raw["reviewed"] or (
                    raw["conclusion"] != "不通过" and not photo_shortage(row)):
                raise ManualReviewPreserved("记录已更新，请重新查看")
            addr = retry_address(row)
            if not normalize(addr) or _is_known_address(con, addr):
                raise ManualReviewPreserved("该地址已收录，不重复通过")
            failed, reason = is_failed_address(addr)
            if failed:
                raise ManualReviewPreserved("该地址已有失败档案：" + reason)
            target, reason = _retry_matches(con, row)
            if reason:
                raise ManualReviewPreserved(reason)
            if target:
                raise ManualReviewPreserved(f"同套间另有记录 #{target['id']}，请先核对重复挂牌")
            con.execute("""UPDATE records SET conclusion='通过', reviewed=1, notes=?, step3=?, quality=?,
                           price_check='{"manual":true}', seq_fail=NULL WHERE id=?""",
                        (message, "pass：" + message, json.dumps(quality, ensure_ascii=False), rid))
            _assign_list_seq(con, rid, "通过")
            if row["conclusion"] == "不通过":
                _renumber_list(con, "不通过")
            con.execute("INSERT OR IGNORE INTO known_addresses(address_norm,raw,from_review) VALUES(?,?,1)",
                        (normalize(row["address"]), row["address"]))
            _drop_known_excluded(con, row["address"])
            con.commit()
        finally:
            con.close()


def apply_manual_review(record_id, conclusion, notes, expected):
    """在同一个事务里校验房源身份、锁定人工结论并同步收录地址。"""
    with _lock:
        con = _con()
        try:
            con.execute("BEGIN IMMEDIATE")
            old = con.execute("SELECT * FROM records WHERE id=?", (record_id,)).fetchone()
            if (not old or expected.get("expected_created_at") != old["created_at"]
                    or expected.get("expected_listing_url") != old["listing_url"]
                    or (not old["listing_url"] and expected.get("expected_address") != old["address"])):
                return False
            con.execute("""UPDATE records SET conclusion=?,reviewed=1,notes=COALESCE(?,notes),
                        price_check='{"manual":true}' WHERE id=?""", (conclusion, notes, record_id))
            if old["conclusion"] != conclusion:
                _assign_list_seq(con, record_id, conclusion)
                _renumber_list(con, old["conclusion"])
            address = old["address"]
            norm = normalize(address)
            if conclusion == "通过" and norm:
                con.execute("INSERT OR IGNORE INTO known_addresses(address_norm,raw,from_review) VALUES (?,?,1)",
                            (norm, address))
                _drop_known_excluded(con, address)
                _archive_retries(con)
            elif old["conclusion"] == "通过":
                others = con.execute("SELECT address FROM records WHERE conclusion='通过'")
                if not any(normalize(r["address"]) == norm for r in others):
                    con.execute("DELETE FROM known_addresses WHERE address_norm=? AND from_review=1", (norm,))
            con.commit()
            return True
        finally:
            con.close()


def finalize_automatic_pass(record_id, address, *, retry=None):
    """自动通过与收录在同一事务内，不能跨越人工复核写入。"""
    with _lock:
        con = _con()
        try:
            con.execute("BEGIN IMMEDIATE")
            _protect_manual(con, record_id)
            if retry is not None:
                raw = con.execute("SELECT * FROM records WHERE id=?", (record_id,)).fetchone()
                if not raw or raw["reviewed"] or raw["conclusion"] != "核查中":
                    raise ManualReviewPreserved("重试记录已变化")
                current = _row_to_dict(raw)
                if retry.get("mode") == record_retry.LEGACY_FULL_REVIEW:
                    context = current["quality"].get("retry_context") or {}
                    if (_quality_dict(current["price_check"]).get("manual")
                            or current["source"] != retry.get("source")
                            or current["listing_url"] != retry.get("listing_url")
                            or context.get("review_mode") != record_retry.LEGACY_FULL_REVIEW
                            or not retry.get("attempt_id")
                            or context.get("review_attempt_id") != retry["attempt_id"]
                            or context.get("review_origin_revision") != retry.get("origin_revision")):
                        retry["reason"] = "专项复核领取版本已变化，保留最新记录"
                        return None
                target, reason = _retry_matches(con, current)
                qualified = _qualified_address(current["address"], current["quality"])
                if reason or target != retry["target"] or _is_known_address(con, qualified or address):
                    retry["reason"] = reason or "同址记录或收录状态已变化，保留原结论"
                    return None
                if target and retry.get("mode") == record_retry.LEGACY_FULL_REVIEW:
                    retry["reason"] = "专项复核不跨记录合并"
                    return None
                if target:
                    source_id, record_id = record_id, target["id"]
                    current["quality"]["archived_shots"] = [Path(s).name for s in current["screenshots"]]
                    current["quality"]["passed_from_retry"] = source_id
                    _claim_price_retry(con, record_id, current)
                    con.execute("""UPDATE records SET step2=?,step3=?,step4=?,screenshots=?,price_check=?,
                                   notes=?,seq_fail=NULL WHERE id=?""",
                                (*[raw[k] for k in ("step2","step3","step4","screenshots","price_check","notes")], record_id))
                    con.execute("UPDATE records SET conclusion='已收录',notes=? WHERE id=?",
                                (f"手动重试通过，结果已合并到 #{record_id}", source_id))
            old = con.execute("SELECT conclusion FROM records WHERE id=?", (record_id,)).fetchone()
            con.execute("UPDATE records SET conclusion='通过' WHERE id=?", (record_id,))
            con.execute("INSERT OR IGNORE INTO known_addresses(address_norm, raw, from_review) VALUES (?,?,1)",
                        (normalize(address), address))
            if not retry or retry.get("mode") != record_retry.LEGACY_FULL_REVIEW:
                _drop_known_excluded(con, address)
                _archive_retries(con)
            _assign_list_seq(con, record_id, "通过")
            if old and old["conclusion"] in _SEQ_COL and old["conclusion"] != "通过":
                _renumber_list(con, old["conclusion"])
            con.commit()
            return record_id
        finally:
            con.close()


def import_known_addresses(addresses, source: str = "") -> int:
    """批量收录（source 参数保留兼容旧调用，如 'auto'/'manual'）。返回新增条数。"""
    n = 0
    with _lock:
        con = _con()
        try:
            for raw in addresses:
                raw = (raw or "").strip()
                if not raw:
                    continue
                cur = con.execute(
                    "INSERT OR IGNORE INTO known_addresses (address_norm, raw) VALUES (?,?)",
                    (normalize(raw), raw))
                n += cur.rowcount
                if not cur.rowcount and source != "auto":
                    con.execute("UPDATE known_addresses SET from_review=0 WHERE address_norm=?", (normalize(raw),))
            if con.in_transaction:
                _archive_retries(con)
            con.commit()
        finally:
            con.close()
    return n


def remove_known_address(address: str) -> bool:
    """从收录表移除单条（误收录/误通过时纠错用）。"""
    with _lock:
        con = _con()
        try:
            cur = con.execute("DELETE FROM known_addresses WHERE address_norm=?",
                              (normalize(address),))
            con.commit()
            return cur.rowcount > 0
        finally:
            con.close()


def remove_known_by_id(kid: int) -> bool:
    """按 ID 从收录表移除单条。"""
    with _lock:
        con = _con()
        try:
            cur = con.execute("DELETE FROM known_addresses WHERE id=?", (int(kid),))
            con.commit()
            return cur.rowcount > 0
        finally:
            con.close()


def remove_known_ids(ids) -> int:
    """按 ID 批量移除。返回实际删除条数。"""
    ids = [int(i) for i in (ids or []) if str(i).strip().lstrip("-").isdigit()]
    if not ids:
        return 0
    with _lock:
        con = _con()
        try:
            cur = con.execute(
                "DELETE FROM known_addresses WHERE id IN (%s)" % ",".join("?" * len(ids)), ids)
            con.commit()
            return cur.rowcount
        finally:
            con.close()


def update_known_batch(items) -> dict:
    """按 ID 批量修改地址。

    items: [{"id": 1, "address": "新地址"}, ...]
    先查重再更新（不依赖 IntegrityError，避免整批回滚），
    返回 {"ok": 成功数, "duplicate": 与其他条目重复数, "notfound": ID 不存在数, "empty": 空地址数}。"""
    ok = dup = notfound = empty = 0
    rows = []
    for it in (items or []):
        try:
            kid = int(it.get("id"))
        except (TypeError, ValueError):
            notfound += 1
            continue
        addr = (it.get("address") or "").strip()
        if not addr:
            empty += 1
            continue
        rows.append((kid, normalize(addr), addr))
    if not rows:
        return {"ok": 0, "duplicate": 0, "notfound": 0, "empty": empty}
    with _lock:
        con = _con()
        try:
            for kid, norm, addr in rows:
                clash = con.execute(
                    "SELECT 1 FROM known_addresses WHERE address_norm=? AND id<>?",
                    (norm, kid)).fetchone()
                if clash:
                    dup += 1
                    continue
                cur = con.execute(
                    "UPDATE known_addresses SET address_norm=?, raw=?, from_review=0 WHERE id=?",
                    (norm, addr, kid))
                if cur.rowcount:
                    ok += 1
                else:
                    notfound += 1
            if ok:
                _archive_retries(con)
            con.commit()
        finally:
            con.close()
    return {"ok": ok, "duplicate": dup, "notfound": notfound, "empty": empty}


def update_known_address(kid: int, new_address: str) -> str:
    """按 ID 修改收录地址（同步重算归一化键）。

    返回 "ok" / "notfound" / "duplicate" / "empty"。"""
    new_address = (new_address or "").strip()
    if not new_address:
        return "empty"
    with _lock:
        con = _con()
        try:
            try:
                cur = con.execute(
                    "UPDATE known_addresses SET address_norm=?, raw=?, from_review=0 WHERE id=?",
                    (normalize(new_address), new_address, int(kid)))
            except sqlite3.IntegrityError:
                con.rollback()
                return "duplicate"
            if cur.rowcount:
                _archive_retries(con)
            con.commit()
            return "ok" if cur.rowcount > 0 else "notfound"
        finally:
            con.close()


def list_known() -> list[dict]:
    con = _con()
    try:
        rows = con.execute("SELECT id, address_norm, raw FROM known_addresses ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


_TECH_FAILURE = re.compile(
    r"403|429|超时|timeout|timed out|504|502|503|api\s*[（(]?\s*调用\s*[)）]?\s*失败|调用失败|"
    r"网络(?:异常|错误|超时|连接|不可用|失败)|连接(?:失败|异常|超时|被重置|拒绝)|"
    r"读取失败|读取异常|访问失败|页面读取|验证码|captcha|人机|额度|quota|限速|"
    r"拒绝访问|DeepSeek|Gateway|技术问题|未取得可用", re.I)


def _known_record_map(con) -> dict:
    mapping: dict = {}
    for r in con.execute(
            "SELECT id,address,address_norm,conclusion,notes,step1,step2,step3,step4 FROM records"):
        keys = {r["address_norm"]} | set(_norm_variants(r["address"] or ""))
        for key in keys:
            if key:
                mapping.setdefault(key, []).append(r)
    return mapping


def _known_keys(raw: str, address_norm: str) -> set:
    return {address_norm} | {n for n in _norm_variants(raw or "") if n}


def _classify_known_failures(rows):
    """返回 None 表示保留在通过收录表；否则 (kind, record_id, reason)。"""
    rows = [r for r in rows if r["conclusion"] != "无法重试"]
    if not rows or any(r["conclusion"] in ("通过", "已收录") for r in rows):
        return None
    technical = []
    for r in rows:
        text = " ".join(str(r[k] or "") for k in
                        ("conclusion", "notes", "step1", "step2", "step3", "step4"))
        if r["conclusion"] == "待重试" or _TECH_FAILURE.search(text):
            technical.append(r)
    picked = technical or rows
    kind = "error" if technical else "failed"
    picked = sorted(picked, key=lambda r: r["id"], reverse=True)
    lines, seen = [], set()
    for r in picked:
        msg = (r["notes"] or r["step1"] or "").strip()
        line = (f"{r['conclusion']}：{msg}" if msg else r["conclusion"])[:180]
        if line not in seen:
            seen.add(line)
            lines.append(line)
    return kind, int(picked[0]["id"]), "；".join(lines)[:300]


def _separate_known_failures(con) -> dict:
    """把误入收录表的未通过/技术异常地址移到 known_excluded，不删除数据。"""
    mapping = _known_record_map(con)
    moved = {"error": 0, "failed": 0}
    now = datetime.now().isoformat(timespec="seconds")
    for k in con.execute(
            "SELECT id,address_norm,raw,from_review FROM known_addresses").fetchall():
        if k["from_review"]:
            continue
        hits, seen = [], set()
        for key in _known_keys(k["raw"], k["address_norm"]):
            for r in mapping.get(key, []):
                if r["id"] not in seen:
                    seen.add(r["id"])
                    hits.append(r)
        cls = _classify_known_failures(hits)
        if not cls:
            continue
        kind, record_id, reason = cls
        con.execute(
            "INSERT OR REPLACE INTO known_excluded"
            " (address_norm, raw, kind, reason, record_id, created_at) VALUES (?,?,?,?,?,?)",
            (k["address_norm"], k["raw"], kind, reason, record_id, now))
        con.execute("DELETE FROM known_addresses WHERE id=?", (k["id"],))
        moved[kind] += 1
    return moved


def separate_known_failures() -> dict:
    with _lock:
        con = _con()
        try:
            result = _separate_known_failures(con)
            con.commit()
            return result
        finally:
            con.close()


def list_known_excluded() -> list[dict]:
    con = _con()
    try:
        rows = con.execute(
            "SELECT id,address_norm,raw,kind,reason,record_id,created_at"
            " FROM known_excluded ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def _drop_known_excluded(con, address: str) -> None:
    norms = [n for n in _norm_variants(address) if n]
    if norms:
        con.execute("DELETE FROM known_excluded WHERE address_norm IN (%s)"
                    % ",".join("?" * len(norms)), norms)


# ---------- Smarty 缓存与每日额度 ----------

def smarty_cache_key(address: str) -> str:
    """没有标准地址的失败结果也要隔离邮编，避免影响相同街道的其他投递区。"""
    parts = addrutil.listing_parts(address)
    zipcode = parts[3] if parts else ""
    # 隔离旧投递限制的 fail 和曾把 DPV S 当成有效地址的标准化缓存。
    return f"address-v2|zip:{zipcode}|{listing_key(address)}"


def smarty_cache_get(address_norm: str):
    con = _con()
    try:
        row = con.execute("SELECT status, standard FROM smarty_cache WHERE address_norm=?",
                          (address_norm,)).fetchone()
        if row and row["standard"]:
            # 老缓存没有套间后缀。不能把旧套间的绿卡复用到新楼栋查询。
            expected = address_norm.partition("|unit:")[2]
            if expected != addrutil.unit_key(row["standard"]):
                return None
        return dict(row) if row else None
    finally:
        con.close()


def smarty_cache_put(address_norm: str, status: str, standard: str = "") -> None:
    with _lock:
        con = _con()
        try:
            con.execute(
                "INSERT OR REPLACE INTO smarty_cache (address_norm, status, standard, checked_at)"
                " VALUES (?,?,?,?)",
                (address_norm, status, standard, datetime.now().isoformat(timespec="seconds")))
            con.commit()
        finally:
            con.close()


def backfill_standard_addresses() -> dict:
    """把 Smarty 绿卡里已保存的 USPS 标准地址回填到 records.address。

    只处理最终结论为「通过」的核查记录，且只取 smarty_cache.status='pass'
    且 standard 非空的记录，按 address_norm 对应；
    故意不改 address_norm —— 它是楼栋级去重和 Smarty 缓存 key，必须继续指向原始挂牌地址。
    可重复执行：已经一致的行会跳过。
    """
    with _lock:
        con = _con()
        try:
            rows = []
            for row in con.execute("SELECT id,address,quality FROM records WHERE conclusion='通过'"):
                address = _qualified_address(row["address"], _quality_dict(row["quality"]))
                if not address:
                    continue
                key = smarty_cache_key(address)
                hit = con.execute("SELECT standard, status FROM smarty_cache WHERE address_norm IN (?,?) "
                                  "ORDER BY address_norm=? DESC LIMIT 1", (key, listing_key(address), key)).fetchone()
                if hit and hit["status"].partition("|")[0] != "pass":
                    continue
                if not hit or not hit["standard"] or hit["standard"] == row["address"]:
                    continue
                # 旧版缓存只有楼栋键，严禁将一个房号的绿卡回填到另一套间。
                if (addrutil.unit_key(address) != addrutil.unit_key(hit["standard"])
                        or not addrutil.same_building(address, hit["standard"])):
                    continue
                rows.append({**dict(row), "standard": hit["standard"]})
            for row in rows:
                con.execute("UPDATE records SET address=? WHERE id=?",
                            (row["standard"], row["id"]))
            con.commit()
            return {
                "updated": len(rows),
                "samples": [{"id": r["id"], "from": r["address"], "to": r["standard"]}
                            for r in rows[:5]],
            }
        finally:
            con.close()


def mined_get(address: str):
    """取该楼栋已挖到的房号（跨任务缓存，避免反复消耗免费通道的调用次数）。
    返回 (suites列表, note) 或 None。"""
    con = _con()
    try:
        row = con.execute("SELECT suites, note FROM mined_suites WHERE address_norm=?",
                          (normalize(address),)).fetchone()
        if not row:
            return None
        try:
            suites = json.loads(row["suites"])
        except Exception:
            suites = []
        return list(suites or []), (row["note"] or "")
    finally:
        con.close()


def mined_put(address: str, suites: list, note: str = "") -> None:
    with _lock:
        con = _con()
        try:
            con.execute(
                "INSERT OR REPLACE INTO mined_suites (address_norm, suites, note, created_at)"
                " VALUES (?,?,?,?)",
                (normalize(address), json.dumps(suites, ensure_ascii=False), note,
                 datetime.now().isoformat(timespec="seconds")))
            con.commit()
        finally:
            con.close()


def quota_today() -> int:
    con = _con()
    try:
        row = con.execute("SELECT count FROM quota WHERE day=?", (date.today().isoformat(),)).fetchone()
        return row[0] if row else 0
    finally:
        con.close()


def quota_incr() -> int:
    with _lock:
        con = _con()
        try:
            con.execute(
                "INSERT INTO quota (day, count) VALUES (?,1)"
                " ON CONFLICT(day) DO UPDATE SET count=count+1",
                (date.today().isoformat(),))
            con.commit()
            return con.execute("SELECT count FROM quota WHERE day=?",
                               (date.today().isoformat(),)).fetchone()[0]
        finally:
            con.close()


init_db()
