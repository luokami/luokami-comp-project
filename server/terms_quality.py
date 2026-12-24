"""挂牌或单个套间的租金证据。费用只作明细，不猜测未披露的总成本。"""
import math
import re
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP

from .lease_policy import lease_fields


NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
AREA_UNIT = r"(?:rentable\s+)?(?:sq\.?\s*ft\.?|sf|square\s*(?:feet|foot))"
_AREA = re.compile(rf"\s*({NUMBER})\s*(?:{AREA_UNIT})?\s*", re.I)
_QUOTE = re.compile(
    rf"\$\s*({NUMBER})\s*(?:USD\s*)?"
    rf"(?:(?:/|per\s+)?\s*({AREA_UNIT})\s*)?"
    r"(?:/|per\s+)\s*(mo(?:nth(?:ly)?)?|yr|year(?:ly)?|月)", re.I)
_FEE = re.compile(
    r"(?:\b(?P<NNN>NNN|triple net)|\b(?P<CAM>CAM|common area maintenance)|"
    r"\b(?P<tax>(?:property |real estate )?tax(?:es)?)|"
    r"\b(?P<insurance>insurance)|\b(?P<utilities>utilities|electricity)|"
    r"\b(?P<parking>parking)|\b(?P<deposit>(?:security )?deposit)|"
    r"\b(?P<operating>operating (?:costs?|expenses?)|additional rent|maintenance|"
    r"(?:management|service) fees?))\b", re.I)
_SPLIT = re.compile(r"\s*(?:\+|\bplus\b|;|\|)\s*(?=[a-z$])", re.I)
_QUALIFIED = re.compile(
    r"(?:from|starting(?: at)?|up to|as low as|minimum|maximum|and up|per (?:desk|seat|person)|[-–—+])\s*:?", re.I)


def _money(value):
    # 按美元美分四舍五入，避免 11,443.625 被舍为 11,443.62。
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _size_sf(area):
    match = _AREA.fullmatch(str(area or ""))
    if match and len(match[1]) < 20:
        size = float(match[1].replace(",", ""))
        if size > 0:
            return int(size) if size.is_integer() else size
    return None


def _quote_match(price_text):
    price = re.sub(r"（[^（）]*\d+ SF）$", "", str(price_text or "").strip())
    return _QUOTE.fullmatch(price)


def monthly_price(price_text: str, area: str = "") -> float | None:
    """只换算完整单一报价。按平方英尺报价还需唯一面积，不能推测周期或取区间端点。"""
    quote = _quote_match(price_text)
    if not quote:
        return None
    amount = float(quote[1].replace(",", ""))
    if quote[2]:
        size = _size_sf(area)
        if not size:
            return None
        amount *= size
    if quote[3].lower().startswith("y"):
        amount /= 12
    return amount if math.isfinite(amount) and amount > 0 else None


_FEE_UNIT = re.compile(
    rf"^\s*\(\s*Per\s+{AREA_UNIT}\s*/\s*(MO|YR)\s*\)\s*", re.I)


def is_fee_label(text: str) -> bool:
    text = text.strip(" :|\t")
    label = _FEE.match(text)
    if not label:
        return False
    rest = text[label.end():]
    return not rest or bool(_FEE_UNIT.fullmatch(rest))


def rent_part(line: str) -> str:
    """只拆有明确费用名称的后缀。单独的金额、区间或起租限定仍需完整保留。"""
    parts = _SPLIT.split(line)
    if "$" in parts[0] and len(parts) > 1 and all(
            _FEE.match(p) and p.count("$") <= 1 and not re.search(
                r"\b(?:per\s+(?:desk|person|seat)|rent(?:al)? rate|base rent|starting at|from)\b", p, re.I)
            for p in parts[1:]):
        return parts[0]
    return line


def raw_quote(text: str) -> str:
    """只留与原始报价相关的行，禁止把其它套间、联系人或整页正文当报价。"""
    lines = [s.strip() for s in text.splitlines() if s.strip()]
    keep = []
    for i, line in enumerate(lines):
        if is_fee_label(line):
            value = lines[i + 1] if i + 1 < len(lines) else ""
            if value.startswith("$") or re.fullmatch(r"included|not included", value, re.I):
                keep.append(line + " " + value[:240])
            else:
                # 保留未知费用与后续租金之间的边界，重复清洗时不能借用后续金额。
                keep.append(line + " [未披露金额]")
        elif i and is_fee_label(lines[i - 1]) and line.startswith("$"):
            continue
        elif ("$" in line or _QUALIFIED.fullmatch(line) or _FEE.match(line)
                or re.fullmatch(r"(?:total (?:monthly|annual) rent|base rent|lease rate|"
                                r"undisclosed(?: rate)?|contact for pricing|rate upon request):?", line, re.I)):
            keep.append(line[:240])
    return "\n".join(keep[:24])


def _fees(raw: str, size: float | None) -> list:
    rows = []
    for line in raw.splitlines():
        for part in _SPLIT.split(line):
            label = _FEE.search(part)
            if not label:
                continue
            kind = label.lastgroup
            # 未标金额的 NNN 租约不代表另收了与基础租金相同的费用。
            value = (part[:label.start()] + " " + part[label.end():]).strip(" :|\t")
            unit = _FEE_UNIT.match(value) if label.start() == 0 else None
            if unit:
                value = value[unit.end():].strip()
            included = bool(re.search(r"\bincluded\b", value, re.I)
                            and not re.search(r"\bnot included\b", value, re.I))
            amount = None
            if label.start() == 0 and kind not in ("parking", "deposit"):
                quote = _QUOTE.fullmatch(value)
                if unit and re.fullmatch(rf"\$\s*{NUMBER}", value):
                    amount = monthly_price(value + "/SF/" + unit[1], size)
                elif not unit or (quote and quote[2] and
                        quote[3].lower().startswith("mo" if unit[1].lower() == "mo" else "y")):
                    amount = monthly_price(value, size)
            entry = {"kind": kind, "raw": part, "monthly": _money(amount) if amount else None,
                     "included": included}
            if entry not in rows:
                rows.append(entry)
    return rows


_MONTHLY_OFFER = re.compile(
    rf"\$\s*({NUMBER})\s*(?:USD\s*)?(?:(?:/|per\s+|a\s+)\s*mo(?:nth)?|monthly)\b|"
    rf"\bmonthly (?:base )?rent(?: is)?\s*[:=]?\s*\$\s*({NUMBER})(?!\d|[.,]\d)", re.I)
_INTRO = re.compile(
    r"\b(?:(?:year[ -](?:one|1)|(?:first|1st)[ -]year)\s+(?:special|promotion|discount|rate|rent)|"
    r"(?:first|1st)[ -]year only|introductory (?:rate|rent)|"
    r"for (?:the )?(?:first|1st) (?:year|12 months))\b", re.I)
_INTRO_UNIT = re.compile(rf"\$\s*({NUMBER})\s*(?:/|per\s+)\s*{AREA_UNIT}\b", re.I)
_EQUIPMENT = re.compile(
    rf"(?:\$\s*({NUMBER})\s*k?\s+(?:up[- ]?front\s+)?equipment (?:payment|purchase)|"
    rf"(?:up[- ]?front equipment (?:payment|purchase)|equipment (?:payment|purchase) (?:due |required )?up[- ]?front)"
    rf"\s*(?:of|:|=)?\s*\$\s*({NUMBER})k?)\b", re.I)


def _equipment_condition(text):
    for match in _EQUIPMENT.finditer(text):
        amount = float((match[1] or match[2]).replace(",", ""))
        before = text[max(0, match.start() - 30):match.start()]
        after = text[match.end():match.end() + 40]
        if (not amount or re.search(r"\b(?:no|optional|without)\s*$", before, re.I)
                or re.match(r"\s+(?:is )?(?:not required|optional|waived)\b", after, re.I)):
            continue
        if not re.search(r"up[- ]?front", match[0], re.I) and not re.match(
                r"(?i)\s+(?:(?:is )?(?:required|due)|up[- ]?front)\b", after):
            continue
        options = re.findall(r"(?i)\boption [a-z0-9]\s*:[^\n!?]{1,200}?(?:\.(?=\s|$)|(?=\n|$))", text)
        return options or [match[0]], [f"租金附带设备前付款条件（{match[0]}），需确认适用方案"]
    return [], []


def _description_rents(line):
    for match in _MONTHLY_OFFER.finditer(line):
        prefix, suffix = line[:match.start()].strip(), line[match.end():].strip()
        # 不把停车、工位、另收费用、节省额或区间端点当作整套空间月租。
        if re.search(r"(?i)\b(?:parking|cam|deposit|fees?|taxes|discount|save|savings|"
                     r"utilities|supplement|additional rent|per (?:desk|person|seat))\b", prefix[-40:]):
            continue
        if re.match(r"(?i)^(?:[+\-–—/]|to\s+\$|per\b|(?:for )?(?:parking|utilities|"
                    r"cam|deposit|insurance|savings|discount|per person)\b)", suffix):
            continue
        if prefix and not match[2] and not re.search(r"(?i)\b(?:only|rent|rent is|lease for|available for|asking|"
                                    r"priced at|rate of|rate is|rents? for|rent of|rent at)\s*[:=-]?$", prefix):
            continue
        yield match


def offer_conditions(row, rate, monthly):
    """只核对同一单元的租赁说明。正文不替代正式报价，也不提供补算依据。"""
    text = str(row.get("description") or "")
    # 兼容只留存原报价的旧套间证据，不从父挂牌或其它套间借用描述。
    evidence = text if _EQUIPMENT.search(text) else str(row.get("raw_price") or "")
    conditions, conflicts = _equipment_condition(evidence)
    introductory = False
    for line in re.split(r"(?<=[.!?;])\s+|\n+", text):
        line = line.strip()
        if _INTRO.search(line) and not _FEE.search(line):
            introductory = True
            conditions.append(f"首年优惠，不代表全租期租金：{line[:180]}")
            special = _INTRO_UNIT.search(line)
            listed = _QUOTE.fullmatch(rate)
            if (special and listed and listed[2] and listed[3].lower().startswith("y")
                    and not re.match(r"(?i)\s*/\s*mo", line[special.end():])
                    and abs(float(special[1].replace(",", "")) - float(listed[1].replace(",", ""))) > 0.005):
                conflicts.append(f"首年报价 {special[0]} 与表格 {rate} 不一致，需确认各期租金")
        for match in _description_rents(line):
            value = match[1] or match[2]
            amount = float(value.replace(",", ""))
            # 整美元文案与精确到美分的表格可相差半美元。
            tolerance = 0.01 if "." in value else 0.50
            if monthly and abs(monthly - amount) > tolerance + 1e-8:
                total = row.get("quoted_total_monthly")
                if type(total) in (int, float) and abs(total - amount) <= tolerance:
                    continue
                conditions.append(match[0])
                conflicts.append(f"套间说明月租 {match[0]} 与表格折算 {monthly:,.2f} 美元/月不一致")
    return list(dict.fromkeys(conditions)), introductory, list(dict.fromkeys(conflicts))


def assess_terms(cand: dict, space: dict | None = None) -> dict:
    """唯一套间内核算；传入套间时绝不从父挂牌借用面积、价格或附加费。"""
    row = cand if space is None else space
    rate = str(row.get("price" if space is None else "rate") or "").strip()
    raw = str(row.get("raw_price") or rate)
    size = _size_sf(row.get("area" if space is None else "size"))
    building = _size_sf(row.get("building_sf")) or _size_sf(cand.get("building_sf"))
    conflicts = list(dict.fromkeys(row.get("term_conflicts") or []))
    if size and building and size > building:
        message = f"套间面积 {size:,} SF 超过整栋面积 {building:,} SF"
        if message not in conflicts:
            conflicts.append(message)
    issues = []
    if not size:
        issues.append("缺少可确认的套间面积")
    monthly = monthly_price(rent_part(rate), size)
    declared = row.get("monthly") if space is not None else None
    if type(declared) in (int, float) and math.isfinite(declared) and declared > 0:
        if not rate:
            monthly = declared
        elif monthly and abs(monthly - declared) > 0.01:
            monthly = None
            conflicts.append("套间标注月租与报价换算不一致")
    # CBRE 有时仅保留周期而丢失面积单位，不能把疑似单价当成整套月租或自行乘面积。
    if (cand.get("source") == "cbre" and size and size >= 1000 and monthly and monthly < 100
            and (quote := _quote_match(rent_part(rate))) and not quote[2]):
        conflicts.append("CBRE 大面积房源整套月租不足 $100，需核实是否遗漏每平方英尺单位")
    lease = lease_fields(cand, space)
    conditions, introductory, offer_conflicts = offer_conditions(row, rate, monthly)
    conflicts.extend(c for c in offer_conflicts if c not in conflicts)
    if conflicts or row.get("price_uncertain") or row.get("suspected_total"):
        monthly = None
    monthly = _money(monthly) if monthly else None
    if not monthly and not conflicts:
        issues.append("报价、计价周期或对应面积待核实" if raw else "未披露租金")
    fees = _fees(raw_quote(raw), size)
    extras = [f for f in fees if not f["included"]]
    kinds = Counter(f["kind"] for f in extras)
    # NNN 和运营费可能已包含 CAM、税费或保险。重复字段和套餐不要重复计入。
    overlap = {k for k, count in kinds.items() if count > 1}
    if len(kinds) > 1 and kinds.keys() & {"NNN", "operating"}:
        overlap.update(kinds)
    if overlap:
        issues.append("附加费用可能重复，未计入小计")
    if any(not f["monthly"] for f in extras):
        issues.append("部分费用金额或计费方式待核实")
    extra = sum(f["monthly"] for f in extras if f["monthly"] and f["kind"] not in overlap)
    # 同套间的租约类型能证明存在费用条件，不能用它估算费用或冲掉已披露的 CAM。
    service = str(row.get("service_type") or "").strip()
    if (re.fullmatch(r"(?:triple[ -]net(?:\s*\(NNN\))?|NNN)(?: lease)?", service, re.I)
            and not any(f["kind"] == "NNN" for f in fees)):
        fees.append({"kind": "NNN", "raw": service, "monthly": None, "included": False})
        warning = f"{service} 租约，附加费用金额待核实，已知月费不代表全部成本"
        conditions.append(warning)
        issues.append(warning)
    issues = conflicts + issues
    if introductory:
        issues.append("仅有首年优惠信息，后续租金待核实")
    if lease["pending_delivery"]:
        warning = f"施工或交付尚未完成，需确认可入住日期：{lease['pending_delivery']}"
        conditions.append(warning)
        issues.append(warning)
    return {**lease, "building_sf": building, "conflicts": conflicts,
            "conditions": conditions, "introductory": introductory,
            "quoted_total_monthly": row.get("quoted_total_monthly"), "total_rate": row.get("total_rate"),
            "raw_price": raw, "area_sf": size, "capacity": row.get("capacity") or "",
            "base_monthly": monthly, "fees": fees,
            "known_monthly": _money(monthly + extra) if monthly else None,
            "confidence": "unknown" if not raw and not monthly and not conflicts else "review" if issues else "high",
            "issues": issues}
