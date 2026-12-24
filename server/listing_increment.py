"""列表增量只决定是否值得重新核价。绝不以变化本身判定通过。"""
import math

from . import addrutil
from .terms_quality import assess_terms


def offers(card):
    """明确套间按房号比较；无套间的挂牌只比较整条明确月租。"""
    from .listing_quality import confirmed_building, space_unit

    if not isinstance(card, dict) or any(card.get(k) for k in (
            "identity_conflict", "is_campus", "shared_gallery", "spaces_incomplete",
            "building_unverified", "term_conflicts", "blocked", "excluded", "gone")):
        return {}
    address = card.get("address")
    if not isinstance(address, str) or not addrutil.listing_parts(address):
        return {}
    spaces = card.get("spaces") or []
    if not isinstance(spaces, list) or len(spaces) > 500:
        return {}
    unit = addrutil.unit_key(address)
    result = {}
    for space in spaces or [None]:
        if spaces and (not isinstance(space, dict) or not confirmed_building(space, address)):
            continue
        name = space_unit(space) if space else unit
        if spaces and (not name or (unit and unit != name)):
            continue
        try:
            terms = assess_terms(card, space)
        except (ValueError, TypeError, AttributeError, ArithmeticError):
            continue
        if (terms["availability"] == "unavailable" or terms["office_status"] == "exclude"
                or terms["conflicts"] or terms["introductory"]):
            continue
        monthly = terms["base_monthly"]
        if not name and not monthly:
            continue
        if name in result and result[name] != monthly:
            return {}  # 同房号出现不同报价，不能凭其中一个重开记录。
        result[name] = monthly
    return result


def changed(quality, check, current):
    """缺少新格式快照的旧记录，使用已核实的历史套间和月租作保守比对。"""
    context = quality.get("retry_context")
    saved = context.get("listing_offers") if isinstance(context, dict) else None
    if isinstance(saved, dict):
        return any(unit not in saved or (rent and saved[unit] != rent)
                   for unit, rent in current.items())

    from .listing_quality import space_unit

    existing = {}
    spaces = quality.get("spaces") or []
    if not isinstance(spaces, list):
        return False
    for space in spaces:
        if isinstance(space, dict) and (unit := space_unit(space)):
            rent = space.get("monthly")
            existing.setdefault(unit, set()).add(rent if type(rent) in (int, float) else None)
    if quality.get("unit"):
        existing.setdefault(str(quality["unit"]).casefold(), set())
    old_prices = check.get("monthly") or []
    if not isinstance(old_prices, list) or not all(
            type(v) in (int, float) and v > 0 and math.isfinite(v) for v in old_prices):
        return False
    for unit, rent in current.items():
        if unit and existing and unit not in existing:
            return True
        if rent and rent not in old_prices and rent not in existing.get(unit, ()):
            return True
    return False
