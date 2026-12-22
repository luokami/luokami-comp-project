"""解释待核查的挂牌报价，不推断计价周期或用区间端点判预算。"""
import re

from .terms_quality import AREA_UNIT, NUMBER, is_fee_label, rent_part


_UNIT = rf"(?:/|per\s+)?\s*{AREA_UNIT}"
_PERIOD = r"(?:/|per\s+)?\s*(?:mo(?:nth(?:ly)?)?|yr|year(?:ly)?|annually|月)"
_RATE = re.compile(
    r"(?:(?:lease rate|base rent|asking rent|rental rate|rent)\s*:?\s*)?"
    r"(?P<limit>from|starting at|up to)?\s*"
    rf"\$\s*{NUMBER}(?:\s*USD)?\s*"
    rf"(?P<interval>(?:{_UNIT})?(?:{_PERIOD})?\s*(?:[-–—]|to)\s*\$?\s*{NUMBER})?"
    rf"\s*(?P<unit>{_UNIT})?\s*(?P<period>{_PERIOD})?"
    r"(?:\s+(?:NNN|full service|gross|modified gross))?", re.I)
_NON_RENT = re.compile(r"\b(?:sale price|for sale|parking|deposit|equipment|purchase price)\b", re.I)


def quote_review_reason(cand: dict, info: dict, undisclosed: bool) -> str:
    """仅检查独立报价行。卡片的 undisclosed 也可能只是缺少可换算的标准价。"""
    rows = [(row, str(row.get("raw_price") or row.get("price") or "")) for row in (info, cand)]
    # 卡片可能只显示裸金额，而详情明确说明它是售价。
    other_amounts = any(_NON_RENT.search(raw) for _, raw in rows)
    for row, raw in rows:
        lines = [s.strip() for s in raw.splitlines() if s.strip()]
        for i, line in enumerate(lines):
            if i and line.startswith("$") and (is_fee_label(lines[i - 1])
                    or _NON_RENT.fullmatch(lines[i - 1].strip(" :"))):
                continue
            value = rent_part(line).strip()
            rate = _RATE.fullmatch(value)
            if not rate:
                continue
            if rate["interval"]:
                reason = "仅有报价区间，无法确定单一月租"
            elif rate["limit"]:
                reason = "仅有报价上限或下限，无法确定单一月租"
            elif not rate["period"]:
                if not rate["unit"] and other_amounts and value.startswith("$"):
                    continue
                reason = "报价缺少计价周期" if rate["unit"] else "报价缺少计价单位或周期"
            elif rate["unit"] and not row.get("area"):
                reason = "单价缺少可确认的对应面积"
            else:
                reason = "报价与适用条件尚未核实"
            return f"价格无法换算成月租，{reason}，待核查"
    if cand.get("price") or (cand.get("price_uncertain") and not undisclosed):
        return "报价单位、范围或对应面积无法确认，无法判定月租，待核查"
    if undisclosed:
        return "价格面议/未披露，无任何可换算的报价，待核查"
    return "未抓到有效价格，无法判定月租，待核查"
