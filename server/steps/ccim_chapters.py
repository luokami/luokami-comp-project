"""地方分会的公开姓名检索。只读唯一命中行，归属再由上层交叉核对。"""
import re

from . import association_access
from .broker_directory import _name, _personal_numbers
from .contact_quality import _email_ok, _phone_key, identity, personal_name


# 仅接入能提供公司和城市州的地方名录，不用总会目录或跨区遍历。
_STATES = {
    "FL": "flccim.org", "IN": "ccimindiana.org", "IA": "ccimiowa.com",
    "AK": "ccimalaska.com", "CO": "cowyccim.org", "WY": "cowyccim.org",
}
_CITIES = {
    ("TN", "knoxville"): "easttennesseeccim.com",
    ("TN", "johnson city"): "easttennesseeccim.com",
    ("TN", "kingsport"): "easttennesseeccim.com",
    ("TN", "bristol"): "easttennesseeccim.com",
    ("CA", "san diego"): "ccimsandiego.com",
    ("AZ", "tucson"): "southernazccimchapter.com",
    ("AZ", "oro valley"): "southernazccimchapter.com",
    ("NV", "reno"): "nnevadaccim.com",
    ("NV", "sparks"): "nnevadaccim.com",
    ("NV", "las vegas"): "snccim.org",
    ("NV", "henderson"): "snccim.org",
}
_URL = "https://{}/directory.php"
_FORM = 'form#searchForm[action="directory.php"][method="post" i]'
_LOCATION = re.compile(r"([a-z][a-z .’'-]+),\s*([A-Z]{2})(?:\s+\d{5}(?:-\d{4})?)?", re.I)

# 不收集默认目录页，仅在服务端回显同一查询且计数恰为一条时读取该行。
_RESULT = r"""name => {
    const input = document.querySelector('form#searchForm input[name="searchString"]');
    if (!input || input.value.trim() !== name) return {};
    const label = document.querySelector(".records")?.innerText.trim() || "";
    const count = /^(\d+)\s+records? selected$/i.exec(label);
    if (!count) return {};
    if (+count[1] !== 1) return {count: +count[1]};
    const tables = document.querySelectorAll("table.mem-directory");
    if (tables.length !== 1 || tables[0].rows.length !== 2) return {};
    const [header, row] = tables[0].rows;
    const [person, place, contact] = row.cells;
    if (!contact || row.cells.length !== header.cells.length ||
        [...row.cells].some(c => !c.getClientRects().length || c.innerText.length > 1200)) return {};
    const links = person.querySelectorAll("a");
    if (links.length !== 1 || !links[0].getClientRects().length) return {};
    return {count:1, headers:[...header.cells].map(c => c.innerText.trim().toLowerCase()),
            name:links[0].innerText.trim(), person:person.innerText, place:place.innerText,
            contact:contact.innerText, emails:[...contact.querySelectorAll('a[href^="mailto:" i]')]
                .filter(a => a.getClientRects().length).map(a => a.getAttribute('href').slice(7))};
}"""


def _lines(value):
    return [s.strip() for s in value.splitlines() if s.strip()]


def _parse(data, name, domain):
    count = data.get("count")
    if count == 0:
        return {"status": "miss", "cards": []}
    if not isinstance(count, int):
        return {"status": "unavailable", "cards": []}
    ambiguous = {"status": "ambiguous", "cards": []}
    if count != 1:
        return ambiguous
    layout = "address" if domain in ("ccimsandiego.com", "southernazccimchapter.com") else "company"
    if data["headers"][:3] != ["member name", layout, "contact info"]:
        return {"status": "unavailable", "cards": []}
    person = _name(data["name"])
    if identity(person)[0] != identity(name)[0]:
        return ambiguous
    lines = _lines(data["place"])
    locations = [m for line in lines if (m := _LOCATION.fullmatch(line))]
    if len(locations) != 1 or len(lines) < 2:
        return ambiguous
    if domain == "ccimsandiego.com":
        labels = _lines(data["person"])
        if len(labels) < 2 or labels[0] != data["name"]:
            return ambiguous
        company = labels[1]
    else:
        company = lines[0]
    contacts = _lines(data["contact"])
    phones = {_phone_key(s): s for s in contacts if _phone_key(s)}
    emails = {s.strip().lower() for s in data["emails"] + [s for s in contacts if "@" in s]}
    if len(phones) > 1 or len(emails) > 1 or not all(_email_ok(e) for e in emails):
        return ambiguous
    loc = locations[0]
    return {"status": "ok", "cards": [dict(name=person, company=company,
            city=loc[1].strip(), state=loc[2].upper(), phone=next(iter(phones.values()), ""),
            email=next(iter(emails), ""), url=_URL.format(domain),
            personal_phone=bool(phones and next(iter(phones)) in _personal_numbers(contacts)))]}


def lookup(name, city, state):
    state = state.strip().upper()
    domain = _STATES.get(state) or _CITIES.get((state, city.strip().casefold()))
    name = _name(name)
    if not domain or not city.strip() or not personal_name(name) or len(name) > 100:
        return {"status": "unsupported", "cards": []}
    url = _URL.format(domain)
    unavailable = {"status": "unavailable", "cards": []}
    try:
        with association_access.page() as pg:
            response = pg.goto(url, wait_until="domcontentloaded", timeout=12000)
            if not response or response.status != 200 or pg.url != url:
                return unavailable
            form = pg.locator(_FORM)
            if form.count() != 1 or form.locator('input[name="formAction"][value="search"]').count() != 1:
                return unavailable
            form.locator('input[name="searchString"]').fill(name, timeout=2000)
            with pg.expect_navigation(wait_until="domcontentloaded", timeout=12000) as result:
                form.evaluate("f => { if (f.action === location.href) f.requestSubmit(); }", timeout=2000)
            response = result.value
            if not response or response.status != 200 or pg.url != url:
                return unavailable
            return _parse(pg.evaluate(_RESULT, name), name, domain)
    except Exception:
        # 可选名录单独失败，不能把网络、页面结构或浏览器异常解释为查无此人。
        return unavailable
