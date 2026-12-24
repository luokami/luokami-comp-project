"""记录成功生成的正式导出，按完整地址及房号识别重复房源。"""
from contextlib import closing
from functools import wraps
from pathlib import Path
from threading import RLock
import sqlite3
from datetime import datetime, date

from . import config, store, addrutil

_LOCK = RLock()


def select_dates(records, *, latest_only=False, date_from="", date_to=""):
    try:
        for value in (date_from, date_to):
            if value:
                if date.fromisoformat(value).isoformat() != value:
                    raise ValueError("invalid date format")
    except ValueError:
        raise ValueError("导出日期格式应为 YYYY-MM-DD") from None
    if date_from and date_to and date_from > date_to:
        raise ValueError("开始日期不能晚于结束日期")
    selected = [r for r in records if (not date_from or r.get("created_at", "")[:10] >= date_from)
                and (not date_to or r.get("created_at", "")[:10] <= date_to)]
    if latest_only and selected:
        latest = max(r.get("created_at", "")[:10] for r in selected)
        selected = [r for r in selected if r.get("created_at", "")[:10] == latest]
    return selected


def serialized(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with _LOCK:
            return function(*args, **kwargs)
    return wrapped


def identity(record):
    address = str(record.get("address") or "").strip()
    if address:
        key = store.listing_key(address)
        unit = str((record.get("quality") or {}).get("unit") or "").strip()
        if not addrutil.unit_key(address) and unit and addrutil.unit_key("Suite " + unit):
            key += "|unit:" + addrutil.unit_key("Suite " + unit)
        return "address:" + key
    url = store.canonical_listing_url(record.get("listing_url") or "")
    return "url:" + url if url else "id:" + str(record.get("id"))


def previous():
    path = Path(config.DATA_DIR) / "export_history.sqlite3"
    if not path.is_file():
        return set()
    with closing(sqlite3.connect(path, timeout=10)) as db:
        return {r[0] for r in db.execute("SELECT identity FROM exported")}


def remember(records, filename):
    path = Path(config.DATA_DIR) / "export_history.sqlite3"
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS exported(
            identity TEXT PRIMARY KEY, record_id INTEGER, filename TEXT, exported_at TEXT)""")
        db.executemany("INSERT OR REPLACE INTO exported VALUES (?,?,?,?)",
                       [(identity(r), r.get("id"), Path(filename).name,
                         datetime.now().isoformat(timespec="seconds")) for r in records])
