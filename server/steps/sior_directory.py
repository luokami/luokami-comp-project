"""通过 SIOR 公开会员检索表单按姓和州查询，仅取当前搜索结果内的独立联系卡。"""
import re
import threading
import time
from urllib.parse import urlencode

from .. import proxy_runtime
from . import association_access

_BASE = "https://www.sior.com/find-an-sior/find-an-sior-member/"
_lock = threading.Lock()
_next_read = 0.
_blocked_until = 0.

_CARDS = r"""
() => {
    const clean = el => el && el.innerText.trim();
    const cards = [...document.querySelectorAll('.card-grid > .card')].map(card => {
        const field = sel => {
            const group = card.querySelectorAll(sel);
            return group.length === 1 ? clean(group[0]) : '';
        };
        const links = sel => [...card.querySelectorAll('.card-contacts a' + sel)]
            .filter(a => a.getClientRects().length).map(a => a.getAttribute('href').split(':')[1]);
        return {name:field('a.member-name-link'), company:field('.card-company'),
                region:field('.card-location'), url:card.querySelector('a.member-name-link')?.href,
                phones:links('[href^="tel:"]'), cells:links('.mobile[href^="tel:"]'),
                emails:links('[href^="mailto:"]')};
    });
    return {cards, count:clean(document.querySelector('.toolbar .count')),
            query:document.querySelector('[name=sior_q]')?.value,
            state:document.querySelector('[name=sior_state]')?.value,
            more:!!document.querySelector('a[href*="sior_page="], .pagination a, a[rel=next]')};
}
"""


def _parse(data, surname, state):
    if data.get("query") != surname or data.get("state") != state:
        return {"status": "unavailable"}
    count = data.get("count") or ""
    if data.get("more"):
        return {"status": "ambiguous"}
    rows = data.get("cards") or []
    if count.casefold().startswith("no results found") and not rows:
        return {"status": "miss"}
    n = re.search(r"showing\s+(\d+)\s+members?\b", count, re.I)
    if not n or int(n[1]) != len(rows) or not rows:
        return {"status": "unavailable"}
    cards = []
    for row in rows:
        url = row.get("url") or ""
        if not re.fullmatch(re.escape(_BASE) + r"\?sior_id=[a-fA-F0-9-]{36}", url) or not row.get("name"):
            return {"status": "ambiguous"}
        city, _, region = (row.get("region") or "").rpartition(",")
        emails = set(row.get("emails") or [])
        cells = set(row.get("cells") or [])
        cards.append(dict(name=row["name"], company=row.get("company") or "", city=city.strip(),
                          state=region.strip(), url=url, phones=row.get("phones") or [],
                          phone=next(iter(cells)) if len(cells) == 1 else "",
                          email=next(iter(emails)) if len(emails) == 1 else "",
                          ambiguous=len(emails) > 1 or len(cells) > 1))
    return {"status": "ok", "cards": cards}


def lookup(surname, state, stopped):
    global _next_read, _blocked_until
    if proxy_runtime.status()["state"] != "ready":
        return {"status": "unavailable"}
    url = _BASE + "?" + urlencode({"sior_q": surname, "sior_state": state})
    # 官网请求间隔为 10 秒，多个工人共享。遇验证、拒绝或限流不重试。
    while not stopped():
        if _lock.acquire(timeout=.25):
            break
    else:
        return {"status": "stopped"}
    try:
        if time.monotonic() < _blocked_until:
            return {"status": "blocked"}
        while (delay := _next_read - time.monotonic()) > 0:
            if stopped():
                return {"status": "stopped"}
            time.sleep(min(delay, .25))
        with association_access.page(stopped) as pg:
            if stopped():
                return {"status": "stopped"}
            _next_read = time.monotonic() + 10
            response = pg.goto(url, timeout=18000, wait_until="domcontentloaded")
            if not response or response.status != 200 or pg.url.split("?")[0] != _BASE:
                if response and response.status in (401, 403, 429):
                    _blocked_until = time.monotonic() + 300
                    return {"status": "blocked"}
                return {"status": "unavailable"}
            return _parse(pg.evaluate(_CARDS), surname, state)
    except Exception:
        return {"status": "stopped" if stopped() else "unavailable"}
    finally:
        _lock.release()
