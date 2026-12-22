"""自动补证。只认同楼同套间，报价与面积须出自原挂牌的同一条证据。"""
from collections import Counter
import re
from urllib.parse import urlsplit

from . import addrutil, store
from .lease_policy import lease_fields
from .listing_quality import confirmed_building, positive, space_unit, provenance
from .terms_quality import assess_terms


def _official_listing(source, url):
    try:
        u = urlsplit(url)
        return (source in {"crexi", "commercialcafe", "commercialsearch", "loopnet",
                           "cityfeet", "officespace", "cbre"}
                and u.scheme == "https" and u.netloc.lower().removeprefix("www.") == source + ".com"
                and bool(u.path.strip("/")))
    except (TypeError, ValueError):
        return False


def _unsafe(row):
    return any(row.get(k) for k in (
        "blocked", "gone", "not_found", "unverified_address", "term_conflicts",
        "price_uncertain", "suspected_total", "is_campus", "building_unverified",
        "spaces_incomplete")) or row.get("status") == "fail"


def _generic_use(terms):
    # 绝不把混合用途、医疗、商铺等明确标注覆盖为纯办公。
    return bool(re.fullmatch(r"(?:commercial(?: property)?|other|unknown|unspecified|n/a)?",
                             str(terms.get("use_type") or "").strip(), re.I))


def _use_conflict(linked, qualified, unit):
    """同一套间的用途、可租性独立于报价。禁止用完整的办公报价盖掉无价的反证。"""
    address = linked.get("address") or ""
    if (not addrutil.same_building(address, qualified)
            or (addrutil.without_unit(address) != address.strip(" ,") and addrutil.unit_key(address) != unit)):
        return False
    rows = [s for s in linked.get("spaces") or [] if isinstance(s, dict)
            and space_unit(s) == unit and confirmed_building(s, qualified, linked.get("is_campus"))]
    if addrutil.same_listing(address, qualified):
        rows.append(None)
    for row in rows:
        use = lease_fields(linked, row)
        if use["availability"] in ("unavailable", "future") or use["pending_delivery"]:
            return True
        # Medical Office 等也会被普通用途分类判为办公，不能作为纯办公补证。
        if not _generic_use(use) and not (
                use["office_status"] == "office" and re.fullmatch(
                    r"(?:(?:general|professional|private|executive|traditional|standard) )?"
                    r"offices?(?: space| building| suite)?|行政办公室|办公用途",
                    use["use_type"].strip(), re.I)):
            return True
    return False


def _complete(terms):
    return (positive(terms.get("area_sf")) and positive(terms.get("base_monthly"))
            and not terms.get("conflicts") and terms.get("availability") != "unavailable")


def _quote(linked, qualified, unit):
    """返回独立核算后的整条报价。楼栋详情必须包含且仅包含一行目标套间。"""
    address = linked.get("address") or ""
    if (_unsafe(linked) or not addrutil.same_building(address, qualified)
            or (addrutil.without_unit(address) != address.strip(" ,") and addrutil.unit_key(address) != unit)):
        return None
    rows = linked.get("spaces") or []
    if rows:
        match = [s for s in rows if isinstance(s, dict) and space_unit(s) == unit]
        if len(match) != 1 or _unsafe(match[0]) or not confirmed_building(match[0], qualified):
            return None
        row = match[0]
        terms = assess_terms(linked, row)
        if not positive(row.get("monthly")):
            return None
    elif addrutil.same_listing(address, qualified):
        row, terms = linked, assess_terms(linked)
    else:
        return None
    if _complete(terms) and not terms.get("introductory") and not terms.get("pending_delivery"):
        return row, terms


def _matches(own, fresh):
    return ((not own.get("area_sf") or own["area_sf"] == fresh["area_sf"])
            and (not own.get("base_monthly") or abs(own["base_monthly"] - fresh["base_monthly"]) <= .01))


def _apply_detail(card, row, own, quote, is_space):
    """不跨报价乘算；不能用补证消除明确的租约限制、区间、费用或矛盾。"""
    incoming, fresh = quote
    if (not _matches(own, fresh) or fresh["office_status"] != "office"
            or fresh["conditions"] or fresh["availability"] == "future"):
        return None
    if not _generic_use(own) and own["office_status"] != "office":
        return None
    updated = dict(row)
    if not _complete(own) or (is_space and not positive(row.get("monthly"))):
        price, area = ("rate", "size") if is_space else ("price", "area")
        if ((row.get(area) and not own["area_sf"]) or own["fees"] or own["conditions"]
                or (row.get(price) and not own["base_monthly"] and
                    row[price] != (incoming.get("rate") or incoming.get("price")))):
            return None
        rate = incoming.get("rate") or incoming.get("price")
        if not rate:
            return None
        updated.update({price: rate, area: str(fresh["area_sf"]), "raw_price": fresh["raw_price"]})
        if is_space:
            updated["monthly"] = fresh["base_monthly"]
        for field in ("service_type", "quoted_total_monthly", "total_rate"):
            if incoming.get(field):
                updated[field] = incoming[field]
    if _generic_use(own):
        updated["use_type"] = fresh["use_type"]
    checked = assess_terms(card, updated) if is_space else assess_terms(updated)
    if _complete(checked) and _matches(checked, fresh) and checked["office_status"] == "office":
        return updated


def supplement_terms(cand, spaces, evidence, observations, record_id, *, detail=None,
                     fetch_detail=None, stopped=lambda: False, emit=None, round_ready=None):
    """进入正常核价前补证一次，补证结果仍须经过后续核价、核址、冲突检查。"""
    address, source = cand.get("address") or "", cand.get("source")
    unit = addrutil.unit_key(address)
    if (stopped() or _unsafe(cand) or evidence.conflicts or evidence.quote_warnings
            or not _official_listing(source, cand.get("listing_url"))
            or not addrutil.listing_parts(address)
            or (not unit and addrutil.without_unit(address) != address.strip(" ,"))):
        return spaces
    counts = Counter(space_unit(s) for s in spaces) if spaces else {unit: 1}
    result = list(spaces)
    for index, row in enumerate(spaces or [cand]):
        number = space_unit(row) if spaces else unit
        if (not number or counts[number] != 1 or unit and number != unit or _unsafe(row)
                or not confirmed_building(row, address) or stopped()):
            continue
        own = assess_terms(cand, row) if spaces else assess_terms(cand)
        if (own["conflicts"] or own["availability"] == "unavailable" or own["introductory"]
                or own["pending_delivery"] or own["office_status"] == "exclude"
                or not (_generic_use(own) or own["office_status"] == "office")
                or (_complete(own) and own["office_status"] != "review"
                    and (not spaces or positive(row.get("monthly"))))):
            continue
        qualified = address if unit else f"{address}, Suite {number}"
        if fetch_detail and not detail:
            try:
                detail = fetch_detail()
            except Exception:
                evidence.attempts.append("原挂牌补证未完成，保留已有证据")
            fetch_detail = None
        if stopped():
            break
        replacement, origin = None, None
        disputed = False
        if detail:
            if (not isinstance(detail, dict) or _unsafe(detail)
                    or detail.get("source") not in (None, "", source)
                    or detail.get("listing_url") not in (None, "", cand["listing_url"])
                    or (detail.get("address") and not addrutil.same_building(detail["address"], address))
                    or addrutil.unit_key(detail.get("address")) not in ("", number)):
                continue
            disputed = _use_conflict(detail, qualified, number)
            quote = None if disputed else _quote(detail, qualified, number)
            if quote:
                fresh = quote[1]
                disputed = (not _matches(own, fresh) or fresh["office_status"] == "exclude"
                            or (fresh["office_status"] == "review" and not _generic_use(fresh)))
                replacement = _apply_detail(cand, row, own, quote, bool(spaces))
                if replacement:
                    origin = cand
        if round_ready is not None:
            while not round_ready.wait(0.2):
                if stopped():
                    return spaces
            round_ready = None
            if stopped():
                return spaces
        peers = observations.matches(qualified, source)
        saved = store.matching_listing_records(qualified, source, exclude_id=record_id)
        direct = []
        proof = {"unit": number, "historical_ids": [r.get("id") for r in saved],
                 "peers": [], "original_price": own["raw_price"], "original_area": own["area_sf"]}
        for peer in peers:
            peer_source = peer.get("source")
            if peer_source == source or not _official_listing(peer_source, peer.get("listing_url")):
                continue
            if _use_conflict(peer, qualified, number):
                disputed = True
                proof["peers"].append(provenance(peer, "同套间用途或可租性冲突"))
                continue
            quote = _quote(peer, qualified, number)
            if quote:
                other = quote[1]
                proof["peers"].append(dict(provenance(peer, "同套间"),
                    monthly=other["base_monthly"], area=other["area_sf"], use_type=other["use_type"]))
                if not _matches(own, other) or other["office_status"] in ("review", "exclude"):
                    disputed = True
                if (other["office_status"] == "office" and other["availability"] != "future"
                        and not other["conditions"]):
                    direct.append((peer, other["use_type"]))
        # 旧记录只用于追溯，不用过期挂牌给新记录补报价、面积或改变用途。
        if not disputed and not replacement and direct and _complete(own) and _generic_use(own):
            origin, label = direct[0]
            replacement = dict(row, use_type=label)
        if stopped():
            break
        if not disputed and replacement and replacement != row:
            if spaces:
                result[index] = replacement
            else:
                cand.update(replacement)
            proof["accepted"] = provenance(origin, "原挂牌详情" if origin is cand else "同套间用途")
            note = f"Suite {number} 自动补证：{origin['source']} 同套间" + (
                "原挂牌详情" if origin is cand else "用途已核对，月租与面积均一致")
        else:
            note = (f"Suite {number} 自动补证：同轮 {len(peers)} 条，历史 {len(saved)} 条，"
                    + ("证据存在冲突" if disputed else "未补齐可核实证据"))
        proof["disputed"] = disputed
        evidence.supplements.append(proof)
        evidence.attempts.append(note)
        if emit:
            emit(note)
    return result
