"""步骤1：LoopNet 商业地产房源采集（搜索页 + 详情页）。

返回候选结构（pipeline 约定）：
  candidates: [{address, price, agent, phone, email, area, listing_url}]
自动任务由流水线决定是否请求详情页，手动链接直接读取详情页。
"""
import json
import hashlib
import random
import re
import threading
import time
from urllib.parse import urlsplit
from collections import Counter

from .. import loaded_photos, browser, config, card_capture
from ..addrutil import CITY_STATE_ZIP, listing_parts, matches_location, same_building, unit_key
from ..source_recovery import ReadDeferred
from ..terms_quality import AREA_UNIT, NUMBER, is_fee_label, monthly_price, raw_quote, rent_part
from .contact_quality import extract_profile_url, personal_name, sanitize_contact
from .listing_phone import ambiguous_contacts, supplement_phone
from .broker_directory import extract_brokerage, extract_broker_url
from . import listing_access, paginate

_BASE = "https://www.loopnet.com"
# 分页条明写 "Page 4 of 19"（真值，不需要二分探测），只在越界时用它兜第二道底：
# LoopNet 越界通常返回 404 页，但偶发也会把第 1 页再发一遍。
PAGE_OK_SIGNAL = True

_LIKING_JS = r"""
(withPhotos = false) => {
    const out = [];
    const seen = new Set();
    // 列表卡片 → 详情页链接
    const linkSelector = "a[href*='/Listing/' i]";
    const link = a => a.origin + a.pathname.replace(/\/?$/, "/");
    const visible = x => x.getClientRects().length && getComputedStyle(x).visibility === "visible";
    for (const a of document.querySelectorAll(linkSelector)) {
        const href = link(a);
        if (!/^https:\/\/www\.loopnet\.com\/Listing\/(?:[^/]+\/)?\d+\/$/i.test(href)) continue;
        if (seen.has(href)) continue;
        // 图片链接和文字链接经常分开。只向上扩到包含唯一挂牌的边界。
        let card = null;
        for (let node = a.parentElement; node && node !== document.body; node = node.parentElement) {
            if (node.matches('main,nav,footer,[role="list"],ul,ol')) break;
            const links = [...node.querySelectorAll(linkSelector)];
            if (links.some(other => link(other) !== href)) break;
            if (visible(node) && /\b[A-Z]{2}\s+\d{5}\b/.test(node.innerText)) {
                card = node;
                if (node.matches('article,li,[role="listitem"],[data-listing-id]')) break;
            }
        }
        if (!card) continue;
        seen.add(href);
        const entry = {url: href, text: card.innerText.slice(0, 1200)};
        const people = '[itemtype$="/Person"],.broker,.agent,.contact-card,.broker-info,.agent-info,.broker-card';
        const agents = [...card.querySelectorAll(people)].filter(visible);
        if (agents.length === 1) {
            const names = [...agents[0].querySelectorAll('[itemprop="name"],.broker-name,.agent-name,.contact-name,[class*="broker-name" i],[class*="agent-name" i]')].filter(visible);
            if (names.length === 1) {
                entry.agent = names[0].innerText.trim();
                for (const [key, scheme] of [["phone","tel:"], ["email","mailto:"]]) {
                    const links = new Set([...agents[0].querySelectorAll('a[href]')].filter(visible)
                        .filter(x => x.href.toLowerCase().startsWith(scheme) && !/[*•]/.test(x.innerText))
                        .map(x => x.href));
                    if (links.size === 1) entry[key] = [...links][0];
                }
            }
        }
        if (withPhotos) {
            // 仅认本卡片已经解码的大图，不取列表整屏、经纪人头像、公司标识或其它卡片。
            const photos = [...card.querySelectorAll('img')].filter(img => {
                const r = img.getBoundingClientRect();
                return visible(img) && img.complete && img.naturalWidth >= 320 && img.naturalHeight >= 150
                    && r.width >= 180 && r.height >= 100 && getComputedStyle(img).opacity !== '0'
                    && !img.closest(people + ',[class*="logo" i],[class*="agent" i],[class*="broker" i]')
                    && !/logo|headshot|placeholder|avatar|no[-_ ]?(photo|image)|portrait|icon|sprite/i.test(
                        [img.alt,img.className,img.currentSrc].join(" "));
            });
            if (photos.length === 1) {
                entry.photo = photos[0].currentSrc;
                entry.photo_index = Array.prototype.indexOf.call(document.images, photos[0]);
            }
        }
        out.push(entry);
        if (out.length >= 40) break;
    }
    return out;
}
"""


def _slug(city: str, state: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", f"{city} {state}").strip("-").lower()
    return s


_RENT_LABEL = re.compile(
    r"^(?:rental rate|lease rate|asking rate|rate|rent|for lease)(?:\s+-\s+|\s*[:|]?\s*)", re.I)
# 报价可能分行；保留范围两端和起价限定词，不可单独截取其中一端。
_QUALIFIER = re.compile(
    r"(?:\b(?:from|starting(?:\s+at)?|up to|as low as|minimum|to|per (?:person|seat|desk))"
    r"\s*:?|(?<!-)[-–—−+])\s*$", re.I)
_TRAILING = re.compile(
    r"^[([]?\s*(?:[-–—−+](?!-)|to\b|(?:and|or)\s+(?:up|above|more|higher)\b|"
    r"starting(?:\s+at)?\b|from\b|(?:per\s+|/)\s*\w+)", re.I)
_FEE_LABEL = re.compile(r"(?:parking|cam|maintenance|additional rent|fee|deposit|taxes)\s*:?$", re.I)


def _parse_price(text: str) -> str:
    """保留完整报价。多个金额、单位不清或有附加条件时，留给核价环节判为未知。"""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    quotes = []
    for i, line in enumerate(lines):
        if not re.search(r"\$\s*\d", line):
            continue
        if re.search(r"\$\s*[\d,.]+\s*(?:billion|million|thousand|[mbk]|per hour)\b", line, re.I):
            continue
        quote = _RENT_LABEL.sub("", rent_part(line))
        if i and (_QUALIFIER.search(lines[i - 1]) or _FEE_LABEL.search(lines[i - 1])
                  or is_fee_label(lines[i - 1])):
            quote = lines[i - 1] + " " + quote
        if i + 1 < len(lines) and _TRAILING.match(lines[i + 1]):
            quote += " " + lines[i + 1]
        if quote not in quotes:
            quotes.append(quote)
    return " | ".join(quotes)


def _parse_address(text: str, city: str, state: str) -> str:
    """只拼接紧邻且完整的城市州行。保留区间两端，后续仍须核实具体门牌。"""
    lines = [s.strip() for s in text.splitlines() if s.strip()]
    addresses = set()
    for i, line in enumerate(lines):
        if not re.match(r"^\d{1,6}(?:\s*[-–—]\s*\d{1,6})?\s+\w", line):
            continue
        line = re.sub(r"^(\d{1,6})\s*[-–—]\s*(\d{1,6})\s+", r"\1-\2 ", line)
        if not CITY_STATE_ZIP.search(line) and i + 1 < len(lines) and CITY_STATE_ZIP.fullmatch(lines[i + 1]):
            line = line.rstrip(" ,") + ", " + lines[i + 1]
        location = CITY_STATE_ZIP.search(line)
        if not location or not listing_parts(line):
            continue
        if re.search(r"\b(st|street|ave|avenue|rd|road|blvd|boulevard|dr|drive|wy|way|"
                     r"hwy|highway|pkwy|pky|parkway|ln|lane|ct|court|cir|circle|pl|place|ter|terrace)\b",
                     line[:location.start()], re.I):
            addresses.add(line)
    return addresses.pop() if len(addresses) == 1 else ""


def _card_terms(text):
    """网站把用途和租金、面积和套间数挤在同一行。仅拆固定标签，保留范围和限定词。"""
    text = re.sub(r"(?im)^[ \t]*(office(?:/medical)?|medical office)[ \t]*[·•|][ \t]*(?=\$)", "", text)
    return re.sub(r"(?im)(\bSF)[ \t]*[·•|][ \t]*1 space[ \t]*$", r"\1", text)


_USE_NAME = (r"(?:medical office|office(?: park)?|industrial(?: park)?|warehouse|retail|flex|"
             r"restaurant|land|coworking|medical|showroom|office/retail|retail/office|office/industrial)")
_USE_TITLE = re.compile(
    rf"(?i)(?:(?:[\d,.]+(?:\s*[-–]\s*[\d,.]+)?\+?\s*SF\s+(?:of\s+)?|\d+\s+))?"
    rf"(?P<use>{_USE_NAME})(?:\s+spaces?)?\s+(?:available(?:\s+for\s+lease)?|for\s+lease)"
    rf"(?:\s+[\d,.]+(?:\s*[-–]\s*[\d,.]+)?\+?\s*SF)?")


def _card_use(text):
    """仅接受完整标题或类型标签，街道、楼盘名称和周边配套描述一律不算。"""
    uses = set()
    for line in text.splitlines():
        inline = re.match(rf"(?i)^({_USE_NAME})\s*[·•|]\s*\$", line.strip())
        if inline:
            uses.add(inline[1])
        title = _USE_TITLE.fullmatch(line.strip())
        if title:
            uses.add(title["use"])
        count = re.fullmatch(rf"(?i)\d+\s+({_USE_NAME})\s+spaces?", line.strip())
        if count:
            uses.add(count[1])
    for tag in re.finditer(rf"(?im)^(?:Property Type|Space Use|Property Subtype)[ \t]*:?\s+({_USE_NAME})[ \t]*$", text):
        uses.add(tag[1])
    return uses.pop() if len(uses) == 1 else ""


_AREA_RE = re.compile(rf"({NUMBER})\s*(k?)\s*{AREA_UNIT}\b", re.I)
_AVAILABLE_AREA = re.compile(
    r"^(?:available (?:space|sf)|space available|rentable (?:area|space)|size|1 space)"
    r"(?:\s+-\s+|\s*[:|•]?\s*)", re.I)
_OFFICE_SUFFIX = re.compile(r"\s+(?:of\s+)?office space(?: available| for lease)?$", re.I)


def _parse_area(text: str, *, labeled_only: bool = False) -> str:
    """面积必须唯一。整栋面积、区间及价格中的 SF 均不能用作套间面积。"""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    sizes = set()
    for i, line in enumerate(lines):
        if "$" in line or not _AREA_RE.search(line):
            continue
        prev = lines[i - 1] if i else ""
        if re.search(r"(?:building|property|lot) size|max contiguous", line, re.I) or re.fullmatch(
                r"(?:(?:total )?(?:building|property|lot) size|max contiguous)\s*:?", prev, re.I):
            continue
        if labeled_only and not (_AVAILABLE_AREA.match(line) or _AVAILABLE_AREA.fullmatch(prev)):
            continue
        if _QUALIFIER.search(prev) or (i + 1 < len(lines) and _TRAILING.match(lines[i + 1])):
            return ""
        match = _AREA_RE.fullmatch(_OFFICE_SUFFIX.sub("", _AVAILABLE_AREA.sub("", line)))
        if not match:
            return ""
        value = float(match[1].replace(",", "")) * (1000 if match[2] else 1)
        if not value.is_integer() or value <= 0:
            return ""
        sizes.add(str(int(value)))
    return sizes.pop() if len(sizes) == 1 else ""


def _parse_phone(text: str) -> str:
    m = re.search(r"(\(\d{3}\)\s?\d{3}[- ]\d{4}|\d{3}-\d{3}-\d{4})", text)
    return m.group(1) if m else ""


def _parse_broker(text: str) -> str:
    names = re.findall(r"(?m)^(?:Brokered by|Listed by|Broker|Contact)\s*[:\-]?\s*"
                       r"([A-Z][A-Za-z.'-]+(?: +[A-Z][A-Za-z.'-]+){1,4})[ \t]*$", text)
    if len(names) != 1 or re.search(r"\b(?:Broker|Agent|Contact|Listing|Pricing|Info)\b", names[0]):
        return ""
    return names[0]


def _card_contact(card: dict) -> dict:
    text = card.get("text") or ""
    if card.get("agent") and personal_name(card["agent"]):
        contact = {key: card.get(key, "") for key in ("agent", "phone", "email")}
    else:
        # 纯文本只能使用唯一姓名紧随的号码，不能给它挂上页脚、总机或其他人的号码。
        agent = _parse_broker(text)
        lines = text.splitlines()
        phone = next((_parse_phone(lines[i + 1]) for i, line in enumerate(lines[:-1])
                      if agent and line.strip().endswith(agent)), "")
        contact = {"agent": agent, "phone": phone, "email": ""}
    sanitize_contact(contact)
    return contact


def _scoped_links(card, name):
    """只读姓名旁连续的电话/邮箱行。遇到其它姓名、助理、表单等内容即结束。

    links 不包含位置信息，出现分界后不能确定链接属于谁，只保留分界前的明文。
    """
    values = set()
    for line in str(card.get("text") or "").splitlines():
        text = line.strip()
        if not text or text.casefold() == name.casefold():
            continue
        # 独立的联系按钮是链接文案。不能用前缀匹配，否则 “Call John Smith” 也会被跳过。
        if re.fullmatch(r"(?:phone|email|e-mail|call|direct|mobile|office|tel)\s*:?", text, re.I):
            continue
        value = re.sub(r"(?i)^(?:Direct|Mobile|Phone|Email|Office)\s*:\s*", "", text)
        field, scheme = ("email", "mailto:") if "@" in value else ("phone", "tel:")
        item = {field: value}
        sanitize_contact(item)
        if not item[field]:
            return values
        values.add(scheme + item[field])
    values.update(str(link).strip() for link in card.get("links") or [])
    return values


def _broker_contact(contacts: list, known=None) -> dict:
    """选一张具名卡片，不从其它名片或整页补字段。"""
    if known and known.get("identity_conflict"):
        return dict(agent="", phone="", email="", identity_conflict=True)
    rows = [{k: known.get(k, "") for k in ("agent", "phone", "email")}] if known and known.get("agent") else []
    evidence = [(r["agent"], r["phone"], r["email"]) for r in rows]
    for card in contacts:
        name = str(card.get("name") or "").strip()
        if not personal_name(name) or not re.fullmatch(r"[A-Za-zÀ-ž.'’\-]+(?: +[A-Za-zÀ-ž.'’\-]+){1,4}", name):
            continue
        links = _scoped_links(card, name)
        row = {"agent": name}
        for field, scheme in (("phone", "tel:"), ("email", "mailto:")):
            values = {}
            for link in sorted(links):
                if not link.lower().startswith(scheme):
                    continue
                item = {field: link}
                sanitize_contact(item)
                if item[field]:
                    evidence.append((name, item.get("phone", ""), item.get("email", "")))
                    key = (re.sub(r"^\+?1(?=\d{10}$)", "", re.sub(r"\D", "", item[field]))
                           if field == "phone" else item[field].casefold())
                    values[key] = item[field]
            row[field] = next(iter(values.values())) if len(values) == 1 else ""
        rows.append(row)
    if ambiguous_contacts(evidence):
        return dict(agent="", phone="", email="", identity_conflict=True)
    return max(rows, key=lambda r: (bool(r["phone"]), bool(r["email"])),
               default=dict(agent="", phone="", email=""))


def _detail_meta(text, spaces):
    """两站共享的明确标签。页面总面积不能作为套间的可租面积。"""
    totals = re.findall(r"(?im)^\s*(\d+)\s+Spaces? Available\s*$", text)
    total = max(map(int, totals), default=0)
    buildings = set(re.findall(r"(?im)^[ \t]*(?:Total )?Building Size:?\s+(\d+(?:,\d{3})*)\s+SF\s*$", text))
    building = int(buildings.pop().replace(",", "")) if len(buildings) == 1 else None
    for unit in spaces:
        unit["building_sf"] = building
    uses = {s.get("use_type") for s in spaces}
    dates = {s.get("available_date") for s in spaces}
    return dict(building_sf=building, use_type=uses.pop() if len(uses) == 1 else "",
                available_date=dates.pop() if len(dates) == 1 and total <= len(spaces) else "",
                spaces_total=total, spaces_incomplete=total > len(spaces),
                inquiry_button=bool(re.search(r"(?im)^Request Details\s*$", text)),
                contact_form=bool(re.search(r"(?i)First Name\s+Last Name\s+Phone\s+Email\s+Your Message", text)))


def _leasing_contact(text):
    """只用具名 Call 按钮紧跟的直线号码，不把多人共用的 Request Details 号码配给首人。"""
    # 新版卡片把两个按钮合在一行。要求卡片标题、Call 和 Contact 三处同名。
    sections = re.split(r"(?m)^Leasing (?:Agents?|Team)[ \t]*$", text)
    if len(sections) > 1:
        block = re.split(r"(?m)^(?:Request Details|About the Owner|Owner|Listing ID:|Similar |Nearby |Other )",
                         sections[-1], maxsplit=1)[0]
        contacts = {}
        for match in re.finditer(r"(?m)^Call ([^\n]+)\n([^\n]+)\n(?:(\S+@\S+)\n)?Contact \1[ \t]*$", block):
            result = dict(agent=match[1].strip(), phone=match[2].strip(), email=match[3] or "")
            sanitize_contact(result)
            if personal_name(result["agent"]) and result["phone"]:
                key = (result["agent"].casefold(), re.sub(r"\D", "", result["phone"])[-10:])
                contacts[key] = result
        for match in re.finditer(
                r"(?m)^[ \t]*([A-Za-zÀ-ž.'’\-]+(?: +[A-Za-zÀ-ž.'’\-]+){1,4})"
                r"(?:,[ \t]+(?:Executive Director|Managing Director|Vice President|Broker|Associate))?[ \t]*\n"
                r"[ \t]*Call +\1 +([+()\d .-]+?) +Contact +\1(?: +Contact)?[ \t]*$", block):
            result = dict(agent=match[1], phone=match[2], email="")
            sanitize_contact(result)
            if personal_name(result["agent"]) and result["phone"]:
                key = (result["agent"].casefold(), re.sub(r"\D", "", result["phone"])[-10:])
                contacts.setdefault(key, result)
        # 兼容桌面和移动端重复卡片。多人共号、同人多号均不认作直线。
        for (name, phone), result in contacts.items():
            if sum(n == name or p == phone for n, p in contacts) == 1:
                return result
        if contacts:
            return dict(agent="", phone="", email="", identity_conflict=True)
    return dict(agent="", phone="", email="")


def _campus_address(street, address):
    """只继承同一项目的城市州。不同门牌必须有独立邮编证据。"""
    location = CITY_STATE_ZIP.search(address or "")
    if not location or not re.match(r"^\d+\S*\s+\S+", street):
        return ""
    if CITY_STATE_ZIP.search(street):
        return street if listing_parts(street) else ""
    if "," in street:
        return ""
    candidate = f"{street}, {location[1]}, {location[2]}"
    return address if same_building(candidate, address) else candidate


def _table_spaces(lines, address, *, all_buildings=False):
    """按表头绑定单元格。一个园区可含多栋楼，不能把隔壁楼的套间放在当前地址下。"""
    out, columns, building = [], {}, address
    label = ""
    for line in lines:
        if "\t" not in line:
            if " | " in line:
                label = line.split(" | ", 1)[1].strip()
                building = _campus_address(label.split(" - ", 1)[0].strip(), address)
                columns = {}
            elif line.strip() not in {"", "Details"}:
                columns = {}
            continue
        cells = [cell.strip() for cell in line.split("\t")]
        if cells[0] == "Space":
            columns = {key: i for i, key in enumerate(cells) if key}
            continue
        if not address or not building or not cells[0] or (not all_buildings and building != address):
            continue
        if not {"Space", "Space Use", "Size", "Rental Rate"}.issubset(columns):
            continue
        row = {key: cells[i] for key, i in columns.items() if i < len(cells)}
        if not row.get("Size") or not re.search(r"\bSF\b", row["Size"], re.I):
            continue
        rate = row.get("Rental Rate", "")
        size = _parse_area(row["Size"])
        base = _parse_price(rate)
        out.append(dict(name=row["Space"], size=size, raw_price=rate, rate=base,
                        monthly=monthly_price(base, size) if size else None,
                        building_address=building, building_unverified=False, building_label=label,
                        description=row.get("Description", ""), service_type=row.get("Service Type", ""),
                        lease_term=row.get("Term", ""), build_out=row.get("Build-Out", ""),
                        use_type=row.get("Space Use", ""), available_date=row.get("Availability", "")))
    return out


_STREET_END = (r"(?:st(?:reet)?|ave(?:nue)?|rd|road|blvd|boulevard|dr(?:ive)?|way|"
               r"hwy|highway|pkwy|parkway|ln|lane|ct|court|cir|circle|pl|place|ter|terrace)"
               r"\.?(?:\s+[NSEW]{1,2})?")
_HEADING_QUALIFIER = re.compile(r"(?i)^(?:(?:suite|ste|unit|room|rm|apt|bldg|building|floor|fl)\b|#|\d+(?:st|nd|rd|th) floor\b)")


def _heading_parts(line):
    parts = []
    for part in re.split(r"\s+[|·•–—-]\s+", line):
        if parts and _HEADING_QUALIFIER.match(part):
            # 网站在地址前后都可能放套间号。后置限定移到城市前，不能丢成裸楼。
            location = CITY_STATE_ZIP.search(parts[-1])
            idx = location.start() if location else len(parts[-1])
            parts[-1] = parts[-1][:idx] + " " + part + parts[-1][idx:]
        else:
            parts.append(part)
    return parts


def _header_addresses(text):
    """只在同一挂牌标题内组装相邻地址行，不从搜索城市、网址或附近物业补字段。"""
    lines = [line.strip(" ,") for line in text.splitlines() if line.strip()]
    for i, line in enumerate(lines):
        line = re.sub(r"(?<=\d)\s*[-–—]\s*(?=\d)", "-", line)
        for part in _heading_parts(line):
            value = part.strip()
            if not re.match(r"^\d+\S*\s+\S", value):
                continue
            following = lines[i + 1:i + 4]
            if following and re.fullmatch(rf"(?i)\d+\S*\s+.+\s+{_STREET_END}", value):
                location = following[0]
                if len(following) > 1 and re.fullmatch(r"[A-Z]{2}(?:\s+\d{5}(?:-\d{4})?)?", following[1]):
                    location += ", " + following.pop(1)
                if CITY_STATE_ZIP.fullmatch(location):
                    value += ", " + location
                    following.pop(0)
            if following and re.search(r",\s*[A-Z]{2}$", value) and re.fullmatch(r"\d{5}(?:-\d{4})?", following[0]):
                value += " " + following[0]
            if not listing_parts(value):
                # 标题里的街道和城市常只有空格，须同时有街道后缀、州和邮编。
                match = re.fullmatch(rf"(?i)(\d+\S*\s+.+?\s+{_STREET_END})\s+"
                                     r"([A-Za-z .'-]+,\s*[A-Z]{2}\s+\d{5}(?:-\d{4})?)", value)
                if match:
                    value = f"{match[1]}, {match[2]}"
            if listing_parts(value):
                yield value


def _detail_key(info):
    # 核价字段和套间明细必须稳定，推荐、营销文字、计数器等变化不重置等待。
    # 有 See More 的长表可能只展示一部分，保留已核实的行和 spaces_incomplete。
    if info.get("terms_loading") or (info.get("spaces_total") and not info.get("campus_spaces") and not info.get("raw_price")):
        return None
    return tuple(info.get(key) for key in ("address", "raw_price", "price", "area", "use_type",
                 "building_sf", "spaces_total", "campus_spaces", "is_campus", "spaces_incomplete"))


def parse_detail_text(text: str, *, headings=(), title="") -> dict:
    """同一入口供浏览器和保存的 innerText 回放。财务宣传、收入和周边物业不参与核价。"""
    inquiry_button = bool(re.search(r"(?im)^Request Details\s*$", text))
    text = re.split(r"(?im)^\s*(?:similar|nearby|other|recommended) (?:listings|properties)\b", text, maxsplit=1)[0]
    lines = text.splitlines()
    header = re.split(r"(?im)^(?:Highlights|Available Spaces|Property Details|\d+ Spaces? Available)\s*$",
                      "\n".join(lines[:35]), maxsplit=1)[0]
    visible = list(_header_addresses(header))
    headings = [heading.strip() for heading in headings if isinstance(heading, str) and heading.strip() in text]
    for heading in headings:
        visible.extend(_header_addresses(heading))
    # 网页标题仅作交叉核对，不单独作为挂牌地址，也不将多个相邻楼栋合成一个。
    evidence = visible + list(_header_addresses(title))
    address = max(visible, key=lambda a: (bool(unit_key(a)), bool(listing_parts(a)[3])), default="")
    units = {unit_key(a) for a in evidence if unit_key(a)}
    zips = {listing_parts(a)[3] for a in evidence if listing_parts(a)[3]}
    conflict = bool(address and (len(units) > 1 or len(zips) > 1 or
                                any(not same_building(address, other) for other in evidence)))
    if address and not conflict:
        # 单独一行的标题街址只能否决错楼，不能补全缺失的城市、州或邮编。
        for heading in [*headings, title]:
            street = re.split(r"\s+[|·•]\s+|\n", heading)[0].strip(" ,")
            street = re.sub(r"(?<=\d)\s*[-–—]\s*(?=\d)", "-", street)
            if re.fullmatch(rf"(?i)\d+\S*\s+.+\s+{_STREET_END}", street):
                if not same_building(address, street + CITY_STATE_ZIP.search(address)[0]):
                    conflict = True
                    break
    if conflict:
        address = ""
    campus_spaces = _table_spaces(lines, address, all_buildings=True)
    spaces = [space for space in campus_spaces if space["building_address"] == address]
    addresses = list(dict.fromkeys([address] + [s["building_address"] for s in campus_spaces])) if address else []
    labels = {}
    for space in campus_spaces:
        labels.setdefault(space["building_address"], set()).add(space["building_label"].casefold())
    is_campus = len(addresses) > 1 or any(len(v) > 1 for v in labels.values()) or text.count("View Building Details") > 1
    raw = "\n".join(line.strip() for line in header.splitlines() if re.match(
        r"(?i)^\s*(?:rental rate|lease rate|asking rate|rent\b|from\s+\$|\$|rate upon request)", line))
    price = _parse_price(raw)
    meta = _detail_meta(text, spaces)
    for space in campus_spaces:
        if is_campus:
            space["building_sf"] = None  # 园区合计面积无法分配至具体楼栋。
        if len(labels[space["building_address"]]) > 1:
            space["building_unverified"] = True
    if is_campus:
        meta["building_sf"] = None
    if not spaces:
        meta["use_type"] = _card_use(header)
    meta["inquiry_button"] = inquiry_button
    meta["terms_loading"] = bool(re.search(
        r"(?im)^\s*loading(?:[ .…]*$|\s+(?:leasing|available|space|unit|suite|rent|price|rate|property|listing)\w*\b)",
        text))
    contact = _leasing_contact(text)
    return dict(address=address, unverified_address=not address, address_conflict=conflict, spaces=spaces, price=price,
                campus_spaces=campus_spaces, campus_addresses=addresses, is_campus=is_campus,
                raw_price=raw_quote(raw) or raw, area=_parse_area(header, labeled_only=True), photo_urls=[],
                brokerage=extract_brokerage(text, contact["agent"], "loopnet"),
                undisclosed=not price, **meta, **contact)


# cross_lookup 仍使用原有共享配置。本站列表和手动详情单独打开。
_PROFILE = "chrome_profile_feeds"

# 保留原有的跨任务请求间隔和本地统计。
_MIN_GAP = 12.0       # 相邻两次请求的最小间隔（秒）
_JITTER = 4.0         # 随机抖动，避免固定间隔本身成为机器特征
_BURST = 3            # 连续请求达到该次数后插入一次长冷却
_COOL = 90.0          # 长冷却时长（秒）
_STATE = config.DATA_DIR / "loopnet_state.json"
_throttle_lock = threading.Lock()
_state_lock = threading.Lock()
_last_req = {"t": 0.0, "n": 0}
_pending_read = None


def _load_state() -> dict:
    today = time.strftime("%Y-%m-%d")
    try:
        d = json.loads(_STATE.read_text(encoding="utf-8"))
        if isinstance(d, dict) and d.get("date") == today:
            return d
    except Exception:
        pass
    return {"date": today, "reqs": 0, "blocks": 0}


def _save_state(d: dict) -> None:
    try:
        _STATE.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _intervals(blocks):
    factor = 1 + min(int(blocks), 3) * 0.6
    gap = _MIN_GAP * factor + random.uniform(0, _JITTER * factor)
    cooldown = (_COOL + random.uniform(0, 15)) * factor if (_last_req["n"] + 1) % _BURST == 0 else 0
    return gap, cooldown


def _start_read(state):
    _last_req["n"] += 1
    _last_req["t"] = time.time()
    state["reqs"] = int(state.get("reqs", 0)) + 1
    _save_state(state)


def read_delay() -> float:
    """同一轮等待只抽取一次间隔。查询本身不占用请求次数。"""
    global _pending_read
    if not _throttle_lock.acquire(blocking=False):
        return 0.2
    try:
        with _state_lock:
            blocks = _load_state().get("blocks", 0)
        key = (_last_req["n"], _last_req["t"], blocks)
        now = time.time()
        if _pending_read is None or _pending_read[0] != key:
            gap, cooldown = _intervals(blocks)
            # 长间隔从上次实际请求计时，与外层403冷却重叠，不能到期后重新起算。
            _pending_read = (key, _last_req["t"] + gap + cooldown)
        return max(0.0, _pending_read[1] - now)
    finally:
        _throttle_lock.release()


def _claim_scheduled():
    global _pending_read
    if not _throttle_lock.acquire(blocking=False):
        raise ReadDeferred(0.2)
    try:
        with _state_lock:
            state = _load_state()
            key = (_last_req["n"], _last_req["t"], state.get("blocks", 0))
            if _pending_read is None or _pending_read[0] != key:
                raise ReadDeferred(0.2)
            wait = _pending_read[1] - time.time()
            if wait > 0:
                raise ReadDeferred(max(0.2, wait))
            _pending_read = None
            _start_read(state)
    finally:
        _throttle_lock.release()


def _throttle() -> None:
    """独立调用仍按原间隔等候，任务调度路径改用 read_delay。"""
    with browser.cooperative_lock(_throttle_lock, "等待LoopNet限速队列"):
        with _state_lock:
            gap, cooldown = _intervals(_load_state().get("blocks", 0))
        wait = _last_req["t"] + gap - time.time()
        if wait > 0:
            with browser.read_wait("LoopNet请求间隔", wait):
                browser.interruptible_sleep(wait)
        if cooldown:
            with browser.read_wait("LoopNet限流冷却", cooldown):
                browser.interruptible_sleep(cooldown)
        with _state_lock:
            _start_read(_load_state())


def _record_block() -> None:
    with _state_lock:
        st = _load_state()
        st["blocks"] = int(st.get("blocks", 0)) + 1
        _save_state(st)


def _search_url(city: str, state: str, price_min: int, price_max: int, page_no: int) -> str:
    """LoopNet 页码走路径段：/for-lease/2/?pr=0-2000。
    注意 &pg=2 这种 query 参数会被静默忽略（永远返回第 1 页，实测确认）。"""
    base = f"{_BASE}/search/office-space/{_slug(city, state)}/for-lease/"
    if page_no > 1:
        base += f"{page_no}/"
    return f"{base}?pr={price_min}-{price_max}"


def _parse_total_pages(page) -> int:
    """从分页条读总页数（"Showing Results 1 - 40, Page 1 of 19"），
    兜底取 data-page 最大值；无分页条则视为只有 1 页。"""
    try:
        txt = page.evaluate(
            "() => { const e = document.querySelector('.pagination__range');"
            " return e ? e.innerText : ''; }") or ""
        m = re.search(r"of\s+([\d,]+)", txt, re.I)
        if m:
            return max(int(m.group(1).replace(",", "")), 1)
    except Exception:
        pass
    try:
        vals = page.eval_on_selector_all(
            "[data-page]", "els => els.map(e => parseInt(e.dataset.page, 10))"
                           ".filter(n => n > 0)")
        if vals:
            return max(vals)
    except Exception:
        pass
    return 1


_ASSET = re.compile(r"^https://(?:(?:[\w-]+\.)*(?:loopnet|cityfeet|costar)\.com|images\d*\.loopnet\.co\.uk)/", re.I)
_CARD_BYTES = 512 * 1024


def _loaded_photo(request, images):
    # 只保存浏览器自身已加载完的响应句柄。切勿为截取卡片图片另发下载请求。
    if request.resource_type == "image" and _ASSET.match(request.url) and len(images) < 200:
        images[request.url] = request


def _element_photo(page, card):
    """响应缓存缺失时截取图片元素。前后均须无遮挡，DOM 重排或轮播换图即放弃。"""
    from .listing_photo_capture import _IMAGE_STATE
    index = card.get("photo_index", -1)
    if index < 0:
        return b""
    image = page.locator("img").nth(index)
    before = image.evaluate(_IMAGE_STATE, timeout=500)
    if (not all(before.get(k) for k in ("visible", "complete", "uncovered"))
            or before.get("src") != card["photo"] or browser.stop_requested()):
        return b""
    body = image.screenshot(type="jpeg", quality=90, scale="device", timeout=700)
    if (browser.stop_requested() or image.evaluate(_IMAGE_STATE, timeout=500) != before
            or card not in page.evaluate(_LIKING_JS, True)):
        return b""
    return body


def _card_pixels(page, card, request):
    if request is not None:
        try:
            response = request.response()
            if (response and response.status == 200 and response.url == card["photo"]
                    and int(response.headers.get("content-length", 0)) <= _CARD_BYTES):
                body = response.body()
                if body and len(body) <= _CARD_BYTES:
                    return body
        except Exception:
            pass
    return _element_photo(page, card)


def _capture_cards(page, cards, images, city, state, limit):
    """截取稳定挂牌的主图原始像素。卡片显示约 290px，整页裁切或放大会损失比对细节。"""
    from .listing_photo_capture import _asset_key
    if browser.stop_requested():
        return
    deadline = time.monotonic() + 3
    captures = page.evaluate(_LIKING_JS, True)
    by_url = {c["url"]: c for c in captures}
    assets = Counter(_asset_key(c["photo"]) for c in captures if c.get("photo"))
    used = {}
    pending = []
    remaining = 4 * 1024 * 1024
    for card in cards:
        if browser.stop_requested() or time.monotonic() >= deadline:
            return  # 未完成整页查重时，不能将前面截取的图当作独有证据
        current = by_url.get(card["url"], {})
        src = current.get("photo")
        if (not src or not _ASSET.match(src) or current.get("text") != card["text"]
                or re.search(r"logo|avatar|headshot|placeholder|no[-_ ]?(photo|image)|sprite|\.svg\b", src, re.I)
                or not _asset_key(src) or assets[_asset_key(src)] != 1):
            continue
        address = _parse_address(card["text"], city, state)
        try:
            body = _card_pixels(page, current, images.get(src))
            if not body or len(body) > _CARD_BYTES:
                continue
            digest = hashlib.sha256(body).digest()
            used[digest] = used.get(digest, 0) + 1
            if (used[digest] > 1 or len(body) > remaining or not matches_location(address, city, state)
                    or re.match(r"^\d+-\d+", address)):
                continue
            remaining -= len(body)
            pending.append((digest, card, address, body))
        except Exception:
            continue  # 浏览器淘汰缓存或关闭页面时只放弃本图
    for digest, card, address, body in pending:
        if used[digest] == 1 and limit > 0:
            card["_loopnet_card"] = {"url": card["url"], "address": address, "image": body}
            limit -= 1


def save_card_photo(cand, addr, record_id):
    """只在核价和详情页身份检查后落盘，禁止异址、不同套间、园区共享图集串用。"""
    from . import streetview
    card = cand.pop("_loopnet_card", None)
    if not isinstance(card, dict) or cand.get("shared_gallery") or cand.get("is_campus"):
        return ""
    source = card.get("address", "")
    url = card.get("url", "")
    image = card.get("image")
    if (not isinstance(image, bytes) or len(image) > _CARD_BYTES or not image
            or not re.fullmatch(r"https://www\.loopnet\.com/Listing/(?:[^/]+/)?\d+/", url, re.I)
            or url != cand.get("listing_url") or not same_building(source, addr)
            or (unit_key(source) and unit_key(source) != unit_key(addr))
            or re.match(r"^\d+-\d+", source) or browser.stop_requested()):
        return ""
    try:
        return streetview._save_photo(image, f"r{record_id}", 0, rendered=True) or ""
    except (OSError, ValueError):
        return ""


_LISTING_IDS_JS = r"""() => {
    const ids = new Map();
    for (const a of document.querySelectorAll("a[href*='/Listing/' i]")) {
        if (a.origin !== "https://www.loopnet.com" || a.username || a.password ||
            a.closest('nav,footer,header,form,aside,[class*="recommend" i],[class*="similar" i],[class*="related" i]')
            || !a.getClientRects().length || getComputedStyle(a).visibility !== "visible") continue;
        const m = /^\/Listing\/(?:[^/]+\/)?(\d+)\/?$/i.exec(a.pathname);
        if (!m) continue;
        const url = a.origin + a.pathname;
        const el = a.closest('article,li,[role="listitem"],[data-listing-id]') || a;
        const distinct = [...el.querySelectorAll("a[href*='/Listing/' i]")].some(
            b => b.origin + b.pathname !== url);
        const text = distinct || el.querySelector("input,textarea,iframe,form") ? "" : el.innerText.trim().slice(0,1200);
        if (!ids.has(m[1]) || text.length > ids.get(m[1]).text.length) ids.set(m[1], {id:m[1],url,text});
    }
    return [...ids.values()];
}"""


def _missing_card_ids(page, cards):
    """完整地址是入选条件，不是统计条件。图片和文字链接按同一挂牌 ID 只计一次。"""
    ids = page.evaluate(_LISTING_IDS_JS)
    if not isinstance(ids, list):
        return set()
    ready = {urlsplit(c["url"]).path.rstrip("/").split("/")[-1] for c in cards}
    missing = set()
    for item in ids:
        key = item.get("id") if isinstance(item, dict) else item
        if isinstance(key, str) and key.isdigit() and key not in ready:
            missing.add(key)
            if isinstance(item, dict):
                card_capture.missing(key, item)
    return missing


def search_candidates(city: str, state: str, price_min: int, price_max: int,
                      limit: int = 6, tag: str = "search", page: int = 1, *, _scheduled=False) -> dict:
    """直接打开搜索页，确认有挂牌后再解析分页。"""
    from ..store import listing_key
    page_no = max(int(page or 1), 1)
    url = _search_url(city, state, price_min, price_max, page_no)
    page = None
    try:
        if _scheduled:
            _claim_scheduled()
        else:
            _throttle()
        page = browser.new_listing_page()
        images = {}
        page.on("requestfinished", lambda request: _loaded_photo(request, images))
        cards, meta = listing_access.search_page(page, "LoopNet", url, _LIKING_JS,
                                                 f"{tag}_loopnet")
        if not cards:
            if meta.get("blocked"):
                _record_block()
            elif (meta.get("http_status") == 200 and meta.get("retryable")
                  and listing_access._search_path(page.url) == listing_access._search_path(url)):
                missing = _missing_card_ids(page, cards)
                if missing:
                    marker = paginate.check(page, page_no)["page_ok"]
                    if marker is False:
                        return meta
                    return {**meta, "status": "warn", "retryable": False, "parse_failed": True,
                            "rescue_address_only": bool(marker or page_no == 1),
                            "skipped_count": len(missing), "skipped_listing_ids": sorted(missing),
                            "total_pages": _parse_total_pages(page),
                            "message": f"LoopNet 第 {page_no} 页 {len(missing)} 条挂牌均未取得完整地址"}
            return meta
        final_url = urlsplit(str(page.url))
        if final_url.hostname not in {"www.loopnet.com", "loopnet.com"} or not final_url.path.startswith("/search/office-space/"):
            return listing_access.failure("LoopNet 重定向后丢失 Office 筛选", retryable=True)
        total_pages = _parse_total_pages(page)
        info = paginate.check(page, page_no)
        if page_no > 1 and info["page_ok"] is False:
            return {"status": "warn", "not_found": True, "page_ok": False,
                    "message": f"LoopNet 第 {page_no} 页超出末页"
                               f"（站点回落到第 {info['actual']} 页）",
                    "candidates": [], **meta, "total_pages": max(page_no - 1, 0)}
        missing = _missing_card_ids(page, cards)
        try:
            _capture_cards(page, cards, images, city, state, limit)
        except Exception:
            pass  # 图片是补充证据，不能影响本页候选提取
    except ReadDeferred:
        raise
    except Exception as e:
        return listing_access.navigation_error("LoopNet", e)
    finally:
        browser.safe_close(page)

    candidates, seen = [], set()
    outside = 0
    for c in cards:
        addr = _parse_address(c.get("text", ""), city, state)
        if not addr:
            ident = urlsplit(c["url"]).path.rstrip("/").split("/")[-1]
            missing.add(ident)
            card_capture.missing(ident, c)
            continue
        if CITY_STATE_ZIP.search(addr) and not matches_location(addr, city, state):
            outside += 1
            continue
        key = listing_key(addr)
        if key in seen or len(candidates) >= limit:
            continue
        seen.add(key)
        card_text = _card_terms(c.get("text", "") or "")
        card_price = _parse_price(card_text)
        candidates.append({
            "address": addr,
            "price": card_price,
            "raw_price": raw_quote(card_text),
            **_card_contact(c),
            "area": _parse_area(card_text),
            "use_type": _card_use(c.get("text", "")),
            # 面议仅描述卡片，详情页可能另有逐套间公开报价。
            "undisclosed": (not card_price) and (
                "undisclosed" in card_text.lower()
                or "contact for pricing" in card_text.lower()
                or "rate upon request" in card_text.lower()),
            "listing_url": c["url"],
            **({"_loopnet_card": c["_loopnet_card"]} if "_loopnet_card" in c else {}),
        })
    msg = (f"LoopNet 第 {page_no}/{total_pages or '?'} 页采集到 {len(candidates)} 个候选房源"
           f"（区间 ${price_min}-${price_max}/月）"
           if candidates else
           f"LoopNet 第 {page_no} 页未解析到候选地址（卡片结构可能变化，已留档搜索页截图）")
    skipped = len(missing)
    filtered = not skipped and bool(cards) and outside == len(cards)
    if filtered:
        msg = f"LoopNet 第 {page_no} 页仅有异地挂牌，排除 {outside} 条"
    return {"status": "pass" if candidates else "warn", "message": msg, "filtered": filtered,
            "rescue_address_only": bool(skipped and not candidates and (page_no == 1 or info["page_ok"])),
            "candidates": candidates, **meta,
            "total_pages": total_pages, "page_ok": True, "skipped_count": skipped,
            "skipped_listing_ids": sorted(missing), "parse_failed": bool(skipped and not candidates)}


def candidates_from_urls(urls: list, *, fetch_detail=None) -> dict:
    """手动房源链接兜底：逐条打开详情页解析候选。"""
    return listing_access.manual_details(urls, fetch_detail or fetch_broker_info, client=browser,
                                         screenshot=True, detail_loaded=True)


_SPACES_JS = r"""
() => {
    const out = [];
    for (const tr of document.querySelectorAll("table tr")) {
        const cells = [...tr.children].map(td => (td.innerText || "").trim());
        if (cells.length < 3) continue;
        const joined = cells.join(" ");
        if (/^space/i.test(cells[0]) && /size/i.test(joined)) continue;   // 表头
        const detail = cells.slice(1).join("\n");
        if (!/\d[\d,.]*\s*(SF|sq\.?\s*ft)\b/i.test(detail)) continue;
        out.push({name: cells[0], size: detail, rate: detail});
    }
    return out;
}
"""


def _parse_spaces(page) -> list:
    """详情页「可用套间/空间」表：每行 = 套间名 + 面积 + 单价。
    例：["3rd Floor, Ste 302", "Office", "384 SF", "$28.00 /SF/YR", ...]
        ["33rd Floor, Ste 3320", "Office", "200 SF", "--", "$1,750 /MO", ...]"""
    try:
        rows = page.evaluate(_SPACES_JS) or []
    except Exception:
        return []
    spaces = []
    for r in rows:
        size = _parse_area(r.get("size", ""))
        rate = _parse_price(r.get("rate", ""))
        spaces.append({"name": r.get("name", ""), "size": size, "rate": rate,
                       "raw_price": raw_quote(r.get("rate", "")),
                       "monthly": monthly_price(rate, size) if size else None})
    return spaces


_CONTACT_JS = r"""
() => {
    const visible = el => el.getClientRects().length && !el.closest("nav,footer,[class*='similar']");
    const contacts = [];
    for (const card of document.querySelectorAll('[itemtype$="/Person"],.broker,.agent,.contact-card,[class*="broker-card"]')) {
        if (card.closest('form,[role=form]') || card.querySelector('form,[role=form],input,textarea,select')) continue;
        const names = [...card.querySelectorAll('[itemprop="name"],.agent-name,.broker-name,.contact-name')].filter(visible);
        if (names.length !== 1) continue;
        const links = [...card.querySelectorAll('a[href^="tel:" i],a[href^="mailto:" i]')]
            .filter(el => visible(el) && !/[*•]/.test(el.innerText)).map(el => el.getAttribute('href'));
        contacts.push({name:names[0].innerText.trim(), links, text:card.innerText || ""});
    }
    return contacts;
}
"""


_DETAIL_JS = r"""
() => {
    const current = /\/Listing\/(?:[^/]+\/)?(\d+)\/?$/i.exec(location.pathname);
    const canonical = document.querySelector('link[rel="canonical"]')?.href;
    const listed = canonical && /\/Listing\/(?:[^/]+\/)?(\d+)\/?$/i.exec(new URL(canonical).pathname);
    const headings = [...document.querySelectorAll("h1")].filter(el =>
        el.getClientRects().length && !el.closest('nav,footer,aside,form,[class*="similar" i],'
            + '[class*="nearby" i],[class*="related" i],[class*="recommend" i]'))
        .map(el => el.innerText.trim()).filter(Boolean);
    return {body: document.body?.innerText || "", loading: document.readyState === "loading",
            headings, identity_conflict: !!(listed && (!current || listed[1] !== current[1]))};
}
"""


_PHOTO_JS = r"""
() => {
    const norm = s => s.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
    const street = norm(document.title.split(",")[0]);
    const city = location.pathname.toLowerCase().startsWith('/cont/listing/');
    const photos = [], others = [];
    // 同一美国挂牌在不同网络出口可能返回 LoopNet 的英国图片域。
    const imageId = src => /^https:\/\/(?:(?:[\w-]+\.)*(?:loopnet|cityfeet|costar)\.com|images\d*\.loopnet\.co\.uk)\/i[123]\/([^/]+)\//i.exec(src)?.[1];
    const bestSource = img => {
        const fallback = [img.currentSrc, img.src].find(imageId);
        const id = imageId(fallback);
        let best = fallback, score = 0;
        for (const part of (img.srcset || "").split(",")) {
            const match = part.trim().match(/^(\S+)\s+([\d.]+)(w|x)$/i);
            if (!match) continue;
            let url;
            try { url = new URL(match[1], document.baseURI).href; } catch { continue; }
            const key = imageId(url);
            if (!key || (id && key !== id)) continue;
            const size = Number(match[2]) * (match[3] === "x" ? img.naturalWidth || 400 : 1);
            if (size > score) { best = url; score = size; }
        }
        return best;
    };
    // CityFeet 的非首图尚未解码（宽度 0）；LoopNet 同一主图组的其他照片可能只有 359px。
    // 只有当前挂牌主轮播中的图片可以不依赖 naturalWidth。
    const selector = city ? '.space-carousel .item.photo img' :
        '.primary-carousel-container img, img.primary-carousel-slide-img';
    const gallery = document.querySelectorAll(selector);
    for (const img of gallery) {
        if (img.closest('nav,footer,aside,[class*="similar" i],[class*="related" i],[class*="broker" i],'
            + '[class*="nearby" i],[class*="recommend" i],[class*="lister" i]')) continue;
        const link = img.closest('a[href*="/listing/" i]');
        if (link && link.pathname.replace(/\/$/, "") !== location.pathname.replace(/\/$/, "")) continue;
        const caption = norm(img.alt.replace(/^(?:primary photo|more photos) of\s+/i, ""));
        if (/^\d/.test(street) && /^\d/.test(caption) &&
            !(caption + " ").startsWith(street + " ")) continue;
        if (/floor plan|site plan|logo|headshot|map view/i.test(img.alt)) continue;
        const src = bestSource(img);
        if (!src || (img.naturalWidth && img.naturalWidth < 240 && !img.srcset)) continue;
        const primary = /building photo|exterior|frontage|primary photo/i.test(img.alt);
        (primary ? photos : others).push(src);
    }
    const og = document.querySelector('meta[property="og:image"]')?.content;
    // 页级分享图只在当前页没有主轮播，或它确属主轮播时采用。
    if (og && !gallery.length) photos.push(og);
    return [...new Set([...photos, ...others])];
}
"""


def _photo_urls(page):
    """复用当前详情页的房源大图链接，不加载第二个页面。"""
    try:
        candidates = page.evaluate(_PHOTO_JS)
    except Exception:
        return []
    urls = []
    for url in candidates if isinstance(candidates, list) else []:
        if not isinstance(url, str) or not re.match(
                r"^https://(?:(?:[\w-]+\.)*(?:loopnet|cityfeet|costar)\.com|images\d*\.loopnet\.co\.uk)/i[123]/", url, re.I):
            continue
        if not re.search(r"logo|avatar|placeholder|headshot|icon|sprite", url, re.I) and url not in urls:
            urls.append(url)
        if len(urls) == 8:
            break
    return urls


def fetch_broker_info(listing_url: str, *, screenshot=False, _scheduled=False) -> dict:
    """单次受限导航。被拒后立即停止，不展开表格、不点击询盘。"""
    page = None
    empty = dict(address="", spaces=[], price="", phone="", agent="", email="", area="")
    try:
        target = urlsplit(listing_url or "")
        if (target.scheme != "https" or target.netloc.lower() not in {"www.loopnet.com", "loopnet.com"}
                or not re.fullmatch(r"/listing/(?:[^/]+/)?\d+/?", target.path, re.I)):
            return {**empty, "unverified_address": True}
        if _scheduled:
            _claim_scheduled()
        else:
            _throttle()
        if browser.stop_requested():
            return {**empty, "status": "fail"}
        page = browser.new_listing_page()
        info, text = listing_access.detail_page(
            page, "LoopNet", listing_url, _DETAIL_JS,
            lambda d: parse_detail_text(d["body"], headings=d.get("headings") or (), title=d["title"]),
            client=browser, stable_key=_detail_key)
        if not text:
            if info.get("blocked"):
                _record_block()
                if screenshot:
                    info["screenshot"] = browser.shot(page, "manual_loopnet_denied", pending_fonts=True)
            return {**empty, **info}
        info["photo_urls"] = _photo_urls(page)
        try:
            # 两站的具名卡片格式相同，复用相同的公开联系方式筛选规则。
            contacts = page.evaluate(_CONTACT_JS)
            if isinstance(contacts, list):
                info.update(_broker_contact(contacts, info))
                info["brokerage"] = extract_brokerage(text, info["agent"], "loopnet")
        except Exception:
            pass  # 缺少可见名片时保留已确认的具名直线。
        supplement_phone(page, listing_url, info)
        if info["agent"]:
            info["profile_url"] = extract_profile_url(page, info["agent"], listing_url)
            info["broker_url"] = extract_broker_url(page, info["agent"], listing_url)
        if screenshot:
            info["screenshot"] = browser.shot(page, "manual_loopnet", pending_fonts=True)
        if not listing_access.same_detail(page.url, listing_url):
            return {**empty, "unverified_address": True}
        loaded_photos.expect(page, info)
        return info
    except ReadDeferred:
        raise
    except Exception as exc:
        return {**empty, **listing_access.navigation_error("LoopNet", exc)}
    finally:
        browser.safe_close(page)


# 注：房间号挖掘已统一由 Smarty 承担（smarty.api_mine_suites / web_mine_suites），
# LoopNet 只负责房源采集，不再参与房间号挖掘（用户明确要求：在 Smarty 里挖）。
