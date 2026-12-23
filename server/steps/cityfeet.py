"""步骤1（数据源）：CityFeet 商业地产出租房源采集（搜索页 + 详情页）。

与 LoopNet / Crexi 同构：返回同样的候选结构
  candidates: [{address, price, agent, phone, email, area, listing_url, spaces}]

实测结构（Louisville, KY）：
  * 列表页 /cont/<city-slug>-<state>/office-space-for-lease?pgnum=N，每页 30 条
    （`?page=2` 无效、`/2` 报 0 条，真正的翻页参数是 pgnum）
  * 卡片是 <article>，**内部没有链接**，详情 URL 在祖先 <a> 上
    （article.closest('a[href*="/cont/listing/"]')）
  * 卡片文案：街址 / 城市, 州 邮编 / 价格 / 面积 / Built 年份 / 类型
  * 详情页顶部直接给「每月总租金区间」：$938 - $1,500 USD/MO
  * 套间表是 <tr>：1st Floor Ste 12 | Office | 1,500 SF | $12.00 USD/SF/YR
  * 经纪人姓名 + 电话是明文（tel: 链接），比 Crexi 友好（Crexi 打码）

价格口径以详情页为准（卡片多为 $/SF/YR，面积是区间，按它折算会误杀小套间）。
"""
import re
from urllib.parse import urlsplit

from .. import loaded_photos, browser, card_capture
from ..addrutil import CITY_STATE_ZIP, listing_parts, matches_location, same_building
from ..terms_quality import raw_quote
from .contact_quality import extract_profile_url
from .listing_phone import supplement_phone
from .broker_directory import extract_brokerage, extract_broker_url
from . import listing_access, paginate
from .loopnet import (_broker_contact, _campus_address, _detail_meta, _parse_area, _parse_price,
                      _photo_urls, monthly_price)

_BASE = "https://www.cityfeet.com"
DETAIL_IS_PRICE_SOURCE = True
PAGE_OK_SIGNAL = True      # 当前页从 <title> 的 "- Page N -" 读，越界时回落第 1 页

_PTYPE = "office"          # office / industrial / retail / flex

_CARDS_JS = r"""
() => [...document.querySelectorAll("article")].map(a => {
    const link = a.closest('a[href*="/cont/listing/"]');
    return {url: link ? link.href : "", text: (a.innerText || "").slice(0, 400)};
}).filter(c => c.text)
"""

_PAGES_JS = r"""
() => {
    const nums = [...document.querySelectorAll("a[href*='pgnum']")]
        .map(a => parseInt((/pgnum=(\d+)/.exec(a.getAttribute("href") || "") || [])[1] || 0))
        .filter(n => n > 0);
    return nums.length ? Math.max(...nums) : 0;
}
"""

_DETAIL_JS = r"""
() => {
    const root = document.querySelector("main") || document.body;
    if (!root) return {};
    const body = root.innerText || "";
    const relevant = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible' &&
        !el.closest("nav,footer,[class*='related'],[class*='nearby'],[class*='similar']");
    const rows = [...root.querySelectorAll("tr")].filter(relevant).map(t =>
        [...t.querySelectorAll("td,th")].map(c => (c.innerText || "").trim()).filter(Boolean))
        .filter(r => r.length >= 3 && r.some(c => /sq\s*ft|sf/i.test(c)));
    const contacts = [];
    const nameSelector = '[itemprop="name"],.agent-name,.broker-name,.contact-name,[class*="brokerName"],[class*="contactName"]';
    for (const card of root.querySelectorAll('[itemtype$="/Person"],.agent,.broker,.contact-card,[class*="broker-card"],[class*="agent-card"],[class*="contactCard"]')) {
        if (card.closest('form,[role=form]') || card.querySelector('form,[role=form],input,textarea,select')) continue;
        const names = [...card.querySelectorAll(nameSelector)].filter(relevant);
        if (names.length !== 1) continue;
        const links = [...card.querySelectorAll('a[href^="tel:" i],a[href^="mailto:" i]')]
            .filter(a => relevant(a) && !/[*•]/.test(a.innerText)).map(a => a.getAttribute('href'));
        contacts.push({name:names[0].innerText.trim(), links, text:card.innerText || ""});
    }
    // 桌面版右侧名片只显示 Call，供手机使用的 tel 链接是同一名片的直接子节点。
    // 只取具名且结构唯一的名片，链接文字须与目标号码一致，不点按钮或读取输入框。
    const panels = [...root.querySelectorAll('.right-side > .contact-container')].filter(relevant);
    if (panels.length === 1) {
        const panel = panels[0];
        const lines = panel.innerText.split('\n').map(s => s.trim()).filter(Boolean);
        const tel = [...panel.querySelectorAll('a[href^="tel:" i]')];
        const digits = s => s.replace(/\D/g, '').replace(/^1(?=\d{10}$)/, '');
        if (lines[1] === 'Call' && lines[3] === 'First Name' && lines[4] === 'Last Name'
                && lines.filter(s => s === 'Call').length === 1 && !panel.closest('form,[role=form]')
                && tel.length === 1 && tel[0].parentElement === panel) {
            const href = tel[0].getAttribute('href');
            if (/^[+()\d.\s-]+$/.test(tel[0].textContent) && digits(href) === digits(tel[0].textContent))
                contacts.push({name:lines[0], links:[href], text:lines[0]});
        }
    }
    return {body, rows, contacts, loading: document.readyState === "loading"};
}
"""


def _slug(city: str, state: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", f"{city} {state}".lower()).strip("-")


def _list_url(city: str, state: str, page: int) -> str:
    url = f"{_BASE}/cont/{_slug(city, state)}/{_PTYPE}-space-for-lease"
    return f"{url}?pgnum={page}" if page > 1 else url


def _listing_address(text: str) -> str:
    """只认页首当前挂牌的街址和城市州，不能拿页尾经纪公司或相似房源的地址。"""
    lines = [ln.strip(" \t|,") for ln in text.splitlines() if ln.strip()][:35]
    addresses = set()
    for i, line in enumerate(lines):
        if re.match(r"(?i)^(?:similar|nearby|other (?:properties|listings)|contact (?:us|broker)|"
                    r"broker information|listing agents?|property details|spaces? available)\b", line):
            break
        # 邮编后以双空格分隔的街区可能是 Pittsburg/Antioch。不能吞掉套间、第二个地址或报价。
        line = re.sub(r"(?i)(\b[A-Z]{2}\s+\d{5}(?:-\d{4})?)\s{2,}[a-z][a-z .'’&/-]*$", r"\1", line)
        if CITY_STATE_ZIP.fullmatch(line) and i:
            line = f"{lines[i - 1]}, {line}"
        if listing_parts(line) and not re.search(r"\$|\b(?:SF|sqft|PPL|spaces? available)\b", line, re.I):
            addresses.add(re.sub(r"\s+", " ", line))
    return addresses.pop() if len(addresses) == 1 else ""


def _parse_card(text: str) -> dict:
    addr = _listing_address(text or "")
    price = _parse_price(text)
    undisclosed = "rate upon request" in (text or "").lower() or not price
    return {"address": re.sub(r"\s+", " ", addr).strip(" |,"), "price": price,
            "area": _parse_area(text), "undisclosed": undisclosed, "raw_price": raw_quote(text)}


def _monthly_from_text(text: str):
    """保留原始报价。范围、起价、多个金额或单价均不能直接当成月租。"""
    price = _parse_price(text)
    return monthly_price(price), price


def _spaces_from_rows(rows: list) -> list:
    """同一行对应一个套间。保留有歧义的行，防止回退到整栋价格。"""
    out = []
    for row in rows or []:
        if len(row) < 2:
            continue
        # 详情单元格可能含第二个报价。它单独留作冲突检查，不能覆盖报价列。
        notes = row[4:] if len(row) >= 5 and re.search(r"\bSF\b", row[2], re.I) and re.search(
            r"(?im)^(?:date available|lease term|service type|built out as|space type|building address):", row[4]) else []
        detail = "\n".join(row[1:4] if notes else row[1:])
        if not re.search(r"\d[\d,.]*\s*(?:SF|sq\.?\s*ft)\b", detail, re.I):
            continue
        size = _parse_area(detail)
        rate = _parse_price(detail)
        use = row[1] if re.fullmatch(r"[a-z][a-z /&-]*", row[1], re.I) else ""
        out.append({"name": row[0], "size": size, "rate": rate, "raw_price": raw_quote(detail),
                    "use_type": use, "available_date": "",
                    "monthly": monthly_price(rate, size) if size else None})
        _unit_notes(out[-1], "\n".join(notes).splitlines())
    return out


_FIELDS = {"date available": "available_date", "lease term": "lease_term", "service type": "service_type",
           "built out as": "build_out", "space type": "space_type", "in contiguous block": "contiguous",
           "address": "street_evidence", "building address": "street_evidence"}
_END = re.compile(r"(?i)^(?:Description|Amenities|Transportation|Property Details|First Name|"
                  r"Parking|Attachments|Marketing Brochure(?:/Flyer)?|Property Highlights|Map|Links)$")


def _unit_notes(space, lines):
    notes, labeled = [], False
    for line in lines:
        text = line.strip()
        if _END.fullmatch(text):
            break
        label, sep, value = text.partition(":")
        field = _FIELDS.get(label.strip().casefold()) if sep else ""
        if field:
            labeled = True
            if field == "street_evidence" and field in space and value.strip() != space[field]:
                space["street_conflict"] = True
            else:
                space[field] = value.strip()
        elif sep and label.strip().casefold() in {"description", "space description"}:
            notes.append(value.strip())
        elif text and not labeled:
            notes.append(text)
    space["description"] = "\n".join(notes)
    for key in ("service_type", "lease_term", "build_out"):
        space.setdefault(key, "")


def _visible_spaces(lines):
    """逐行识别当前套间。描述、优惠和施工信息限于本行及其详情区。"""
    spaces, current = [], None
    active, notes = False, []
    for line in lines:
        cells = [cell.strip() for cell in line.split("\t")]
        if current is not None and (len(cells) >= 4 or _END.fullmatch(line.strip())):
            _unit_notes(current, notes)
            current, notes = None, []
        if cells[:4] == ["Name", "Space Use", "Size", "Rent"]:
            active = True
            continue
        if not active:
            continue
        if _END.fullmatch(line.strip()):
            break
        if len(cells) >= 4:
            if not cells[0] or not re.search(r"\bSF\b", cells[2], re.I):
                continue
            size = _parse_area(cells[2])
            rate = _parse_price(cells[3])
            current = dict(name=cells[0], size=size, rate=rate, raw_price=cells[3],
                           use_type=cells[1], available_date="",
                           monthly=monthly_price(rate, size) if size else None)
            spaces.append(current)
            notes.extend(x for x in cells[4:] if x and x != "Details")
        elif current is not None:
            notes.append(line)
    if current is not None:
        _unit_notes(current, notes)
    return spaces


_STREET = (r"\d{1,6}[a-z]?\s+(?:[a-z0-9.'-]+\s+){1,6}(?:street|st|road|rd|avenue|ave|lane|ln|"
           r"boulevard|blvd|drive|dr|way|place|pl|pkwy|parkway|court|ct)\b")
_CAMPUS_PAIR = re.compile(rf"\b({_STREET})\s+(?:and|&)\s+({_STREET})", re.I)
_MULTIPLE = re.compile(r"(?<![\w/])(?:two|three|four|five|six|seven|eight|nine|ten|multi|multiple|[2-9]\d*)"
                       r"(?:-(?:office-)?(?:buildings?|towers?)| (?:office )?(?:buildings|towers))\b"
                       r"|\b(?:office|medical center) campus\b", re.I)


def _campus_meta(text, address, spaces):
    addresses = [address] if address else []
    for pair in _CAMPUS_PAIR.finditer(text):
        candidates = [_campus_address(street, address) for street in pair.groups()]
        if address and any(same_building(a, address) for a in candidates):
            addresses.extend(a for a in candidates if a and a not in addresses)
    for space in spaces:
        direct = "" if space.get("street_conflict") else _campus_address(space.get("street_evidence", ""), address)
        space["building_address"] = direct
        if direct and direct not in addresses:
            addresses.append(direct)
    is_campus = len(addresses) > 1 or bool(_MULTIPLE.search(text))
    for space in spaces:
        if not is_campus and "street_evidence" not in space:
            space["building_address"] = address
        space["building_unverified"] = not bool(space["building_address"])
        if is_campus:
            space["building_sf"] = None
    return dict(campus_addresses=addresses, is_campus=is_campus)


def _form_contact(lines):
    """表单前紧邻的具名经纪人卡，排除普通正文、表单占位文字与脚注。"""
    clean = [line.strip() for line in lines if line.strip()]
    for index, label in enumerate(clean):
        if label != "First Name" or clean[index:index + 5] != ["First Name", "Last Name", "Phone", "Email", "Your Message"]:
            continue
        # 可选的公司行在电话之后，不能把公司名或询盘表单标题误作邮箱。
        for pos in (index - 1, index - 2, index - 3):
            if pos < 1:
                continue
            links = ["tel:" + clean[pos]]
            if "@" in clean[pos + 1]:
                links.append("mailto:" + clean[pos + 1])
            elif pos == index - 3:
                continue
            person = _broker_contact([dict(name=clean[pos - 1], links=links)])
            if person["phone"]:
                return person
        # 仅公开 “Call” 按钮也保留其具名联系人，不点击号码、不填表。
        if index >= 3 and clean[index - 2].casefold() == "call":
            return _broker_contact([dict(name=clean[index - 3])])
    return _broker_contact([])


def parse_detail_text(text: str, *, rows=None, contacts=None) -> dict:
    """浏览器和离线回放共享的详情解析，表格优先，DOM 行只用于缺少文本表头时。"""
    text = re.split(r"(?im)^\s*(?:similar|nearby|other) (?:listings|properties)\b", text, maxsplit=1)[0]
    address = _listing_address(text)
    lines = text.splitlines()
    header = re.split(r"(?im)^(?:Property Details|\d+ Spaces Available|Name\tSpace Use|First Name)\s*",
                      text, maxsplit=1)[0]
    spaces = _visible_spaces(lines) or _spaces_from_rows(rows)
    contact = _broker_contact(contacts or [], _form_contact(lines))
    meta = _detail_meta(text, spaces)
    meta.update(_campus_meta(text, address, spaces))
    if meta["is_campus"]:
        meta["building_sf"] = None
    return dict(address=address, unverified_address=not address, spaces=spaces, price=_parse_price(header),
                raw_price=raw_quote(header), area=_parse_area(header, labeled_only=True), photo_urls=[],
                brokerage=extract_brokerage(text, contact["agent"], "cityfeet"),
                **meta, **contact)


def search_candidates(city: str, state: str, price_min: int, price_max: int,
                      limit: int = 30, tag: str = "search", page: int = 1) -> dict:
    page_no = max(int(page or 1), 1)
    url = _list_url(city, state, page_no)
    pg = None
    try:
        pg = browser.new_listing_page()
        cards, meta = listing_access.search_page(pg, "CityFeet", url, _CARDS_JS,
                                                 f"{tag}_cityfeet")
        if not cards and (meta.get("blocked") or not meta.get("retryable") or meta.get("http_status") != 200
                          or listing_access._search_path(pg.url) != listing_access._search_path(url)):
            return meta
        # 分页条最大页码（?pgnum=N）。读不到会返回 0 → pipeline 会退化为逐页探测
        try:
            total = int(pg.evaluate(_PAGES_JS) or 0)
        except Exception:
            total = 0
        # CityFeet 页面没有 aria-current 之类的标记，当前页只写在 <title>：
        #   第 1 页 "Chicago Office Space For Lease - CityFeet"
        #   第 3 页 "Chicago Office Space For Lease - Page 3 - CityFeet"
        cur = 0
        try:
            title = pg.title() or ""
            m = re.search(r"-\s*Page\s*(\d+)\s*-", title, re.I)
            cur = int(m.group(1)) if m else (1 if "for lease" in title.lower() else 0)
        except Exception:
            cur = 0
        if page_no > 1 and cur and cur != page_no:
            r = paginate.out_of_range(page_no, cur)
            r["message"] = f"CityFeet 第 {page_no} 页超出末页（站点回落到第 {cur} 页）"
            r.update(meta)
            r["total_pages"] = total      # 分页条是准的，直接把真值带给上层
            return r
        # 公共列表解析器会略过没有邮编的卡片，保留已加载的同站卡片供截图核对。
        try:
            raw = pg.evaluate(_CARDS_JS)
        except Exception:
            raw = []
        known = {c.get("url") for c in cards}
        skipped = []
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            link = item.get("url") or ""
            if (isinstance(link, str) and link not in known and cur == page_no
                    and link.lower().startswith("https://www.cityfeet.com/cont/listing/")):
                skipped.append(link)
                card_capture.missing(link, item)
        if not cards:
            return {**meta, **card_capture.missing_fields(skipped, address_only=cur == page_no)}
    except Exception as e:
        return listing_access.navigation_error("CityFeet", e)
    finally:
        browser.safe_close(pg)

    candidates, seen = [], set()
    for c in cards:
        parsed = _parse_card(c.get("text", ""))
        addr = parsed["address"]
        if not addr and c.get("url"):
            skipped.append(c["url"])
            card_capture.missing(c["url"], c)
        if not matches_location(addr, city, state):
            continue
        key = re.sub(r"[^a-z0-9]+", "", addr.lower())
        if key in seen:
            continue
        seen.add(key)
        candidates.append({
            "address": addr,
            "price": parsed["price"],
            "raw_price": parsed["raw_price"],
            "agent": "",
            "phone": "",
            "email": "",
            "area": parsed["area"],
            "undisclosed": parsed["undisclosed"],
            "listing_url": c.get("url", ""),
            "spaces": [],
        })
        if len(candidates) >= limit:
            break

    msg = (f"CityFeet 第 {page_no}/{total or '?'} 页采集到 {len(candidates)} 个候选"
           f"（{city} {_PTYPE} 出租；价格以详情页为准）"
           if candidates else f"CityFeet 第 {page_no} 页未解析到候选")
    return {"status": "pass" if candidates else "warn", "message": msg,
            **card_capture.missing_fields(skipped, address_only=bool(not candidates and cur == page_no)),
            "candidates": candidates, **meta, "total_pages": total,
            "page_ok": True}


def fetch_broker_info(listing_url: str) -> dict:
    """详情页补抓：月租区间 / 套间表 / 经纪人 / 电话 / 邮箱。"""
    info = {"address": "", "price": "", "agent": "", "phone": "", "email": "", "area": "",
            "spaces": [], "photo_urls": []}
    target = urlsplit(listing_url or "")
    if (target.scheme != "https" or target.netloc.lower() not in {"www.cityfeet.com", "cityfeet.com"}
            or not target.path.lower().startswith("/cont/listing/")):
        info["unverified_address"] = True
        return info
    pg = None
    try:
        pg = browser.new_listing_page()
        detail, body = listing_access.detail_page(
            pg, "CityFeet", listing_url, _DETAIL_JS,
            lambda d: parse_detail_text(d["body"], rows=d.get("rows"), contacts=d.get("contacts")),
            client=browser)
        if not body:
            return {**info, **detail}
        detail["photo_urls"] = _photo_urls(pg)
        supplement_phone(pg, listing_url, detail)
        if detail["agent"]:
            detail["profile_url"] = extract_profile_url(pg, detail["agent"], listing_url)
            detail["broker_url"] = extract_broker_url(pg, detail["agent"], listing_url)
        if not listing_access.same_detail(pg.url, listing_url):
            return {**info, "unverified_address": True}
        loaded_photos.expect(pg, detail)
        return detail
    except Exception as e:
        return {**info, **listing_access.navigation_error("CityFeet", e)}
    finally:
        browser.safe_close(pg)


def candidates_from_urls(urls: list, *, fetch_detail=None) -> dict:
    """手动链接兜底：逐条打开 CityFeet 详情页解析候选。"""
    result = listing_access.manual_details(
        urls, fetch_detail or fetch_broker_info, client=browser, detail_loaded=True,
        accept=lambda d: d.get("price") or d.get("agent") or d.get("spaces"))
    for info in result["candidates"]:
        info["undisclosed"] = not info.get("price")
    return result
