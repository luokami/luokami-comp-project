"""核查流水线：查重前置 → 步骤1-4 → 结论归档。"""
import math
import queue
import random
import re
import threading
import time
import traceback
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import closing, ExitStack
from datetime import datetime

from . import card_capture, card_photo, card_rescue, card_screen, loaded_photos, local_gallery, record_retry, recovery, smarty_retry, street_retry
from .deepseek_client import _multi_building, _number_conflict
from .supplement import supplement_terms
from . import browser, campus, config, deepseek_client, email_enrich, proxy_runtime, state_cities, store, task_evidence
from .addrutil import (CITY_STATE_ZIP, clean_address, listing_parts, matches_location,
                       same_building, same_listing, unit_key, without_unit)
from .candidate_dispatch import admit_cards, page_batches, parallel_batches, serial_batches
from .source_recovery import Cooling, SourceRecovery
from .source_reads import NETWORK_PAUSE_SECONDS, SourceReads, detail_key
from .source_queue import SourceQueue
from .source_progress import SourceProgress, detail_issue
from .collection_monitor import CollectionMonitor
from .source_sync import SourceSync
from .photo_policy import MIN_APPROVAL_PHOTOS, HIGH_CONFIDENCE, approval_photos, high_confidence_photo
from . import request_log
from .browser import read_with_recovery, NetworkRecoveryFailed, ReadDeadlineExceeded, MAX_READ_ATTEMPTS
from .listing_quality import Evidence, Observations, confirmed_building, space_unit, standard_matches
from .lease_policy import office_use
from .detail_lane import DetailLane
from .quote_review import quote_review_reason
from .terms_quality import assess_terms
from .feed_sites import source_of_url
from .steps import (cbre, commercialcafe, commercialsearch, crexi, cityfeet, loopnet,
                    officespace, cimls, nai, smarty, streetview, opencorporates)
from .steps import broker_directory, business_check, cross_lookup

# 步骤1 数据源注册表：source key → (模块, 展示名, 详情页域名)
# 新数据源只要实现 search_candidates / fetch_broker_info（+ candidates_from_urls）
# 就能挂进来，pipeline 其余部分与数据源无关。
FEEDS = {
    "loopnet": (loopnet, "LoopNet", "loopnet.com"),
    "crexi": (crexi, "Crexi", "crexi.com"),
    "cityfeet": (cityfeet, "CityFeet", "cityfeet.com"),
    "commercialcafe": (commercialcafe, "CommercialCafe", "commercialcafe.com"),
    "commercialsearch": (commercialsearch, "CommercialSearch", "commercialsearch.com"),
    "officespace": (officespace, "OfficeSpace", "officespace.com"),
    "cbre": (cbre, "CBRE", "cbre.com"),
    "cimls": (cimls, "CIMLS", "cimls.com"),
    "nai": (nai, "NAI NorCal", "nainorcal.com"),
}

# 这些源按挂牌核价，禁止从同楼另一条挂牌借用租金和套间。
BACKUP_LISTINGS = {"officespace", "cbre", "commercialsearch"}
STRICT_LISTINGS = {"crexi", "commercialcafe", "cimls", "nai"} | BACKUP_LISTINGS


def feed_of(source: str):
    return FEEDS.get((source or "loopnet").strip().lower()) or FEEDS["loopnet"]


def _selected_sources(params):
    selected = (s.strip().lower() for s in (params.get("source") or "loopnet").split(","))
    return list(dict.fromkeys(s for s in selected if s in FEEDS)) or ["loopnet"]


def _approval_photo_count(record):
    return len(approval_photos(record))


def _street_office_verified(details, photos):
    """明确挂牌或已核实的独立办公照片，可触发街景门牌补证。"""
    if business_check.office_listing_verified(details):
        return True
    terms = details.get("terms") or {}
    return bool(photos and terms.get("office_visual_verified") is True
                and terms.get("office_status") != "exclude"
                and not details.get("conflicts") and not terms.get("conflicts")
                and not details.get("shared_gallery") and not details.get("building_source"))


def _valid_monthly(value) -> bool:
    return type(value) in (float, int) and math.isfinite(value) and value > 0


def _check_response(result, step):
    if (not isinstance(result, dict) or result.get("status") not in ("pass", "fail", "suspect")
            or not isinstance(result.get("message"), str)):
        return {"status": "suspect", "message": f"{step}步骤无有效返回"}
    return result


def _street_unavailable(result: dict) -> bool:
    """AI 完成后的证据不足与技术故障分开处理。"""
    if result.get("status") in ("pass", "fail"):
        return False
    msg = str(result.get("message") or "")
    return not msg or any(word in msg.lower() for word in (
        "访问失败", "截图全黑", "调用失败", "无有效返回", "未完成", "异常", "超时", "timeout", "未配置",
        "连接失败", "请求失败", "未取得可用室外街景", "跳过识图", "未取得街景", "http 403", "http 429"))


def _street_conflict(address, result):
    """模型可能将其他楼号降级为 suspect，仍须拦截已识别的门牌和用途冲突。"""
    detail = result.get("detail") or {}
    if detail.get("listing_use") == "non_office":
        return "明确为非独立办公用途"
    if _number_conflict(address, detail):
        return "街景门牌与目标地址不一致"
    number = re.match(r"^\s*(\d+)\s+(?![-–])", address or "")
    raw = detail.get("source_numbers") or []
    numbers = {str(x).strip() for x in (raw if isinstance(raw, list) else [raw])
               if re.fullmatch(r"[0-9]{1,10}", str(x).strip())}
    if number and numbers and number[1] not in numbers:
        return "挂牌原图门牌与目标地址不一致"
    if (detail.get("conclusion") == "reject"
            or str(detail.get("reason") or "").startswith("外观有差异，但街景未读到目标门牌")):
        return "街景与房源外观有冲突"
    return ""


def _visual_uncertainty(result):
    """区分已完成但无法确认同楼的结果与技术故障，两者均不自动通过。"""
    return (result.get("status") == "suspect" and not _street_unavailable(result)
            and ((result.get("detail") or {}).get("conclusion") == "suspect"
                 or str(result.get("message") or "").startswith("AI 判定=suspect")))


def _business_clear(result, office_verified):
    business = result.get("business") or {}
    return not business or business.get("status") == "pass"


def _company_excess(result):
    return result["status"] == "fail" or (record_retry.company_count(result["message"]) or 0) > 5


class _MapsJobs:
    """只取消本轮城市中尚未完成的采图，达标与提交竞态也不会漏掉。"""
    def __init__(self):
        self._lock = threading.Lock()
        self._jobs = set()
        self._closed = False

    def add(self, job):
        with self._lock:
            if not self._closed:
                self._jobs.add(job)
                return
        job.cancel()

    def discard(self, job):
        with self._lock:
            self._jobs.discard(job)

    def cancel(self):
        with self._lock:
            self._closed = True
            jobs, self._jobs = self._jobs, set()
        for job in jobs:
            job.cancel()


def _visual_decision(address, r3, r4, *, office_verified=False):
    """仅判断街景与查重。通过此关仍要核对用途、套间和报价。"""
    business = r3.get("business") or {}
    if _company_excess(r4):
        return "不通过", "查重公司数超标"
    if business.get("status") == "fail":
        return "不通过", "经营核查：" + business.get("reason", "明确经营冲突")
    if r3["status"] == "fail":
        return "不通过", "AI 判定外观不符"
    conflict = _street_conflict(address, r3)
    if conflict:
        return "不通过", conflict
    if r4["status"] != "pass":
        return "待重试", f"查重本轮未完成：{r4['message'][:160]}"
    if _street_unavailable(r3):
        return "待重试", f"步骤3技术问题，本轮跳过：{r3['message'][:180]}"
    if r3["status"] != "pass":
        if _visual_uncertainty(r3):
            return "不通过", "街景证据不足，无法确认同楼：" + r3["message"][:180]
        return "待重试", "未取得有效街景 AI 对比结果"
    if not _business_clear(r3, office_verified):
        return "不通过", "经营核查：" + business.get("reason", "缺少可核实的经营依据")
    return "通过", ""


def _merge_crexi_spaces(listed: list, details: list, conflicts=None) -> list:
    """搜索结果已有套间时，补抓联系方式不能清掉它，也不能跨套间拼接单价与面积。"""
    if not listed or not details:
        return listed or details

    def key(row):
        name = re.sub(r"\s+", " ", (row.get("name") or "").strip().casefold())
        return unit_key(name) or name

    merged = list(listed)
    by_name = {key(s): i for i, s in enumerate(listed)}
    # 搜索接口的“套间 1”仅是序号。仅在两边各一行且面积相同的情况下关联具体房号。
    if len(listed) == len(details) == 1 and re.fullmatch(r"套间 \d+", key(listed[0])):
        area = assess_terms({}, listed[0])["area_sf"]
        if area and area == assess_terms({}, details[0])["area_sf"] and key(details[0]):
            merged[0] = dict(listed[0], name=details[0]["name"])
            by_name = {key(details[0]): 0}
        elif conflicts is not None:
            note = "列表唯一匿名套间与详情面积无法相互核实"
            conflicts.append(note)
            return [dict(s, price_uncertain=True, term_conflicts=[note, *(s.get("term_conflicts") or [])])
                    for s in listed + details]
    elif len(listed) > 1 or len(details) > 1:
        # 多行匿名序号不能与详情的房号对应。完整报价由具名详情独立提供。
        for i, row in enumerate(listed):
            if re.fullmatch(r"套间 \d+", key(row)) and any(key(d) != key(row) for d in details):
                reason = "列表套间序号无法与详情房号一一对应"
                merged[i] = dict(row, price_uncertain=True,
                                 term_conflicts=[*(row.get("term_conflicts") or []), reason])
    for row in details:
        name = key(row)
        if name in by_name:
            idx = by_name[name]
            previous = merged[idx]
            meta = {k: row[k] for k in ("use_type", "available_date", "lease_status", "building_sf", "term_conflicts", "description", "build_out")
                    if row.get(k)}
            merged[idx] = dict(previous, **meta)
            if row.get("term_conflicts") or previous.get("term_conflicts"):
                issues = [*(previous.get("term_conflicts") or []), *(row.get("term_conflicts") or [])]
                merged[idx].update(price_uncertain=True, term_conflicts=list(dict.fromkeys(issues)),
                                   raw_price=row.get("raw_price") or previous.get("raw_price") or row.get("rate"))
                continue
            total = row.get("quoted_total_monthly")
            if _valid_monthly(total) and _valid_monthly(previous.get("monthly")) and (
                    abs(total - previous["monthly"]) <= 0.01 and row.get("size")
                    and assess_terms({}, row)["area_sf"] == assess_terms({}, previous)["area_sf"]):
                # 网站另列含费总租金。它可印证列表总价，不能充当基础租金。
                merged[idx] = dict(row)
                if not _valid_monthly(row.get("monthly")):
                    merged[idx]["price_uncertain"] = True
                continue
            if not _valid_monthly(merged[idx].get("monthly")) and _valid_monthly(row.get("monthly")):
                merged[idx] = row
            elif name and _valid_monthly(merged[idx].get("monthly")) and _valid_monthly(row.get("monthly")):
                old, new = assess_terms({}, previous), assess_terms({}, row)
                tolerance = 0.01
                whole_total = re.fullmatch(r"\$[\d,]+/MO", row.get("rate") or "", re.I)
                old_whole_total = re.fullmatch(r"\$[\d,]+/MO", previous.get("rate") or "", re.I)
                if whole_total or old_whole_total:
                    tolerance = 0.50
                if (re.fullmatch(r"\$[\d,]+\.\d{4}/SF/MO", previous.get("rate") or "", re.I)
                        and re.fullmatch(r"\$[\d,.]+/SF/YR", row.get("rate") or "", re.I)):
                    tolerance += (old["area_sf"] or 0) * 0.00005
                if (old["area_sf"] and old["area_sf"] == new["area_sf"] and old["base_monthly"]
                        and new["base_monthly"] and abs(old["base_monthly"] - new["base_monthly"]) <= tolerance):
                    if tolerance > 0.01 and not whole_total:
                        merged[idx].update(rate=row["rate"], monthly=row["monthly"])
                    for field in ("quoted_total_monthly", "total_rate"):
                        if row.get(field):
                            merged[idx][field] = row[field]
                    if new["raw_price"]:
                        raw = dict.fromkeys(x for x in (old["raw_price"], new["raw_price"]) if x)
                        merged[idx] = dict(merged[idx], raw_price="\n".join(raw))
                elif conflicts is not None and (
                        (old["base_monthly"] and new["base_monthly"] and old["base_monthly"] != new["base_monthly"]) or
                        (old["area_sf"] and new["area_sf"] and old["area_sf"] != new["area_sf"])):
                    conflicts.append(f"{row['name']} 的列表与详情报价或面积冲突"
                                     f"（{merged[idx]['monthly']} / {row['monthly']} 美元每月，"
                                     f"{old['area_sf'] or '未知'} / {new['area_sf'] or '未知'} SF）")
                    merged[idx] = dict(merged[idx], price_uncertain=True, term_conflicts=[conflicts[-1]])
        elif name and (_valid_monthly(row.get("monthly")) or row.get("term_conflicts")):
            by_name[name] = len(merged)
            merged.append(row)
    return merged


def _loopnet_detail_needed(card, price_state):
    if card.get("detail_loaded") or office_use(card.get("use_type")) == "exclude":
        return False
    return (price_state != "pass" or not card.get("area") or not card.get("use_type")
            or not all(card.get(k) for k in ("agent", "phone", "email")))


def _loopnet_photos(card, address, record_id, photos, shared_gallery, emit):
    """同一挂牌的列表主图先参与比对。保留详情图，近似重复只留清晰版本。"""
    if not card.get("_loopnet_card") or shared_gallery or len(photos) >= 3:
        return photos
    try:
        from .photo_quality import dedupe_photos
        path = loopnet.save_card_photo(card, address, record_id)
        if path:
            selected = dedupe_photos([path, *photos])
            if path in selected:
                emit(f"LoopNet #{record_id} 已核对列表主图与挂牌，优先用于同楼比对")
            else:
                emit(f"LoopNet #{record_id} 列表主图与详情图重复，保留清晰的详情图")
            return selected
    except Exception as exc:
        emit(f"LoopNet #{record_id} 列表图未采用（{type(exc).__name__}），保留详情图", "warn")
    return photos


def _saved_card_photos(cand, source, address, rid, emit):
    """只在原挂牌及套间核对后保存主图。卡片文本截图始终不作为照片。"""
    if not (cand.get("_listing_card_photo") or cand.get("_loopnet_card")):
        return []
    try:
        if any(cand.get(k) for k in ("shared_gallery", "is_campus", "building_source", "identity_conflict")):
            return []
        if source == "loopnet":
            return _loopnet_photos(cand, address, rid, [], False, emit)
        path = card_photo.save(cand, address, rid)
        if path:
            emit(f"{feed_of(source)[1]} #{rid} 已保存同一挂牌列表主图")
            return [path]
    except Exception as exc:
        emit(f"#{rid} 列表主图未采用（{type(exc).__name__}），继续读取详情图", "warn")
    finally:
        cand.pop("_listing_card_photo", None)
        cand.pop("_loopnet_card", None)
    return []


def _card_excluded_use(cand) -> bool:
    """列表卡片已明确标为非办公用途，且不含任何非排除套间时，直接跳过详情页请求。"""
    if office_use(cand.get("use_type")) != "exclude":
        return False
    spaces = cand.get("spaces") or []
    return not any(isinstance(s, dict) and s.get("use_type") and office_use(s.get("use_type")) != "exclude"
                   for s in spaces)


def _detail_needed(cand, source, feed, price_state):
    if cand.get("detail_loaded"):
        return False
    if "_preloaded_detail" in cand:
        return True
    if _card_excluded_use(cand):
        return False
    if source == "loopnet":
        return _loopnet_detail_needed(cand, price_state)
    has_api_price = any(_valid_monthly(s.get("monthly")) for s in cand.get("spaces") or [])
    if (has_api_price and str(cand.get("phone") or "").strip()
            and (source not in STRICT_LISTINGS or (cand.get("agent") and cand.get("email")))
            and source != "crexi"):
        return False
    return bool(cand.get("undisclosed") or getattr(feed, "DETAIL_IS_PRICE_SOURCE", False)
                or not cand.get("price") or not cand.get("area") or price_state != "pass"
                or not cand.get("agent") or not cand.get("phone"))


def _main_listing_price(cand: dict) -> float | None:
    """没有套间明细时，仅接受单位明确、非区间的单一报价。"""
    if cand.get("price_uncertain"):
        return None
    price = str(cand.get("price") or "").strip().replace("/月", "/MO")
    quote = crexi._QUOTE.fullmatch(price)
    if not quote:
        return None
    if quote[2] and not crexi._plausible_rate(price):
        return None
    period = "MO" if quote[3].lower().startswith("mo") else "YR"
    price = "$" + quote[1] + ("/SF/" if quote[2] else "/") + period
    result = loopnet.monthly_price(price, cand.get("area", ""))
    return round(result, 2) if _valid_monthly(result) and round(result, 2) > 0 else None


def _merge_listing_terms(cand: dict, info: dict) -> None:
    """同一报价的价格和面积一起取，避免拿详情单价乘列表整栋面积。"""
    if cand.get("source") in BACKUP_LISTINGS and info.get("price_uncertain"):
        # 可能只有询价或起租价。保留可靠的详情面积，不能留下卡片上的推测租金。
        cand.update(price="", price_uncertain=True)
        if info.get("area"):
            cand["area"] = info["area"]
            cand["area_ppl"] = info.get("area_ppl") or 0
    elif _main_listing_price(info) is not None:
        cand.update(price=info["price"], area=info.get("area") or "",
                    price_uncertain=False, undisclosed=False)
    elif _main_listing_price(cand) is None or (
            cand.get("source") != "crexi" and info.get("price_uncertain")
    ):
        if info.get("price"):
            cand.update(price=info["price"], area=info.get("area") or "")
        elif info.get("area") and not cand.get("price"):
            cand["area"] = info["area"]
        cand["price_uncertain"] = True


def _different_building(address: str, detail: str) -> bool:
    """两边都给出地址时先核对街道。完整地址另核对城市、州和邮编。"""
    if not detail or not address or same_building(address, detail):
        return False
    left, right = listing_parts(address), listing_parts(detail)
    if left and right and (left[1:3] != right[1:3] or (left[3] and right[3] and left[3] != right[3])):
        return True
    if crexi._building_parts(address) and crexi._building_parts(detail):
        return not crexi.same_building(address, detail)
    return crexi.store_norm(address.split(",")[0]) != crexi.store_norm(detail.split(",")[0])


def _candidate_score(card, state, budget):
    """仅排序，不将列表估算作为通过或淘汰依据。"""
    spaces = [s for s in card.get("spaces") or () if isinstance(s, dict)]
    priced = any(_valid_monthly(s.get("monthly")) and budget[0] <= s["monthly"] <= budget[1]
                 for s in spaces)
    office = card.get("office_status") == "office" or office_use(card.get("use_type") or card.get("property_type")) == "office"
    score = 40 if priced or state == "pass" else -10 if state == "over" else 0
    score += 25 * office + 12 * bool(card.get("area") or any(s.get("size") for s in spaces))
    score += 8 * bool(card.get("photo_urls") and not card.get("shared_gallery"))
    score += 5 * bool(card.get("agent")) + 5 * bool(card.get("phone") or card.get("email"))
    if card.get("price_uncertain") or card.get("spaces_incomplete") or card.get("identity_conflict"):
        score -= 20
    return score


def _dispatch_address(card):
    """仅将明确完整的单套间表与跨站带房号的地址关联。"""
    address = card["address"]
    if (not card.get("listing_url") or not listing_parts(address) or card.get("is_campus") or card.get("spaces_incomplete")
            or card.get("identity_conflict") or card.get("spaces_total") not in (None, "", 1, "1")
            or store.listing_key(address).startswith("ambiguous:")):
        return address
    spaces = card.get("spaces") or []
    if (unit_key(address) or not isinstance(spaces, list) or len(spaces) != 1 or not isinstance(spaces[0], dict)
            or not confirmed_building(spaces[0], address)):
        return address
    unit = space_unit(spaces[0])
    if not unit:
        return address
    street, sep, rest = address.partition(",")
    return f"{street} Suite {unit}{sep}{rest}"


def _dispatch_key(card):
    address = _dispatch_address(card)
    parts = listing_parts(address)
    return store.listing_key(address), parts[3] if parts and unit_key(address) else ""


def _prefer_complete_cards(batches):
    """同轮同址重复时，优先有完整套间表或单列附加费的平台，保留原队列位置。"""
    preferred = {"loopnet": "cityfeet", "commercialcafe": "commercialsearch"}
    cards = {}
    for batch in batches:
        for card in batch:
            key = _dispatch_key(card)
            first = cards.get(key)
            if first is None and unit_key(_dispatch_address(card)):
                # 有些免费来源省略邮编；仅在唯一同址同套间、且邮编无冲突时合并。
                compatible = [prior for prior, value in cards.items()
                              if prior[0] == key[0] and (not prior[1] or not key[1] or prior[1] == key[1])
                              and same_listing(_dispatch_address(value), _dispatch_address(card))]
                if len(compatible) == 1:
                    key = compatible[0]
                    first = cards[key]
            richer = (first and first["source"] != card["source"]
                      and same_listing(_dispatch_address(first), _dispatch_address(card))
                      and not card.get("spaces_incomplete") and not card.get("identity_conflict")
                      and (not first.get("spaces") or card.get("spaces"))
                      and card.get("_priority", 0) > first.get("_priority", 0))
            if first is None or richer or (preferred.get(first["source"]) == card["source"]
                                 and not first.get("spaces") and not card.get("spaces_incomplete")
                                 and not _different_building(first["address"], card["address"])):
                cards[key] = card
            if first and {first["source"], card["source"]} == {"cityfeet", "loopnet"}:
                chosen = cards[key]
                url = campus.peer_url(chosen, card if chosen is first else first)
                if url:
                    cards[key] = dict(chosen, _campus_url=url)
    # 保留整张原卡及原渠道，另一来源的证据已进入 observations。绝不拼接报价。
    return sorted(cards.values(), key=lambda c: c.get("_priority", 0), reverse=True)


def _filter_search_duplicates(candidates, city: str, default_source: str, budget=None):
    """CommercialSearch 可能多写一个街区。按街道、城市、州和可用邮编与其他来源核对。"""
    seen = {}
    loaded = set()
    for cand in candidates:
        origin = cand.get("_origin_city", city)
        if origin not in loaded:
            for addr, source, *retry in store.city_listing_addresses(origin, budget):
                parts = crexi._building_parts(addr)
                if parts:
                    seen.setdefault((*parts[:3], unit_key(addr)), set()).add((parts[3], source, addr, bool(retry and retry[0])))
            loaded.add(origin)
        source = cand.get("source") or default_source
        parts = crexi._building_parts(cand.get("address"))
        if parts:
            matches = seen.setdefault((*parts[:3], unit_key(_dispatch_address(cand))), set())
            previous = [(addr, other, retry) for zipcode, other, addr, retry in matches
                        if (source == "commercialsearch" or other == "commercialsearch")
                        and (not zipcode or not parts[3] or parts[3] == zipcode)]
            if previous:
                if len(previous) != 1:
                    continue
                old, other, retry = previous[0]
                if not retry and (not old or other != source or "_priority" not in cand or
                        store.has_record_for_address(_dispatch_address(cand), cand.get("listing_url", ""),
                                                     budget=budget, previous_address=old, increment=cand)):
                    continue
                # 有街区名时 normalize 可能不同，复用已经核对过的同楼记录。
                cand["_previous_address"] = old
            matches.add((parts[3], source, "", False))
        yield cand


def _detail_addr_better(cur: str, det: str) -> bool:
    """详情页地址是否比卡片地址更完整可用。

    为什么需要：OfficeSpace 的列表卡片**不显示城市/州**（只有 "501 Union Street"），
    Smarty 拿这种残缺地址必然查不到，会把好房源误淘汰。详情页有完整地址
    （"810 Dominican Drive, Nashville, TN 37228"），只要门牌号一致就采用它。
    """
    if not det or not re.match(r"^\d{1,6}", det):
        return False
    if not CITY_STATE_ZIP.search(det):
        return False
    current_location = CITY_STATE_ZIP.search(cur or "")
    if current_location and current_location[3]:  # 门牌号中的五位数字不是邮编。
        return False
    m1, m2 = re.match(r"^\d{1,6}", cur or ""), re.match(r"^\d{1,6}", det)
    return bool(m1 and m2 and m1.group(0) == m2.group(0)
                and not _different_building(cur, det))


def _manual_candidates(urls: list, source: str = "loopnet", *, fetch_detail=None) -> dict:
    """手动链接：只解析与当前步骤1 数据源同站的链接。

    各数据源互不替代——选了 Crexi 就只认 crexi.com 的链接，贴了别家链接
    不会"顺手帮你跑"，而是明确报错并忽略，避免把多个数据源的数据混进同一次任务。
    """
    mod, label, expect = feed_of(source)
    ok = [u for u in urls if source_of_url(u) == source]
    skipped = [u for u in urls if u not in ok]
    if not ok:
        return {"status": "fail", "candidates": [], "screenshot": "",
                "message": f"当前步骤1 数据源是 {label}，但手动链接里没有 {expect} 的链接；"
                           f"两条线不互相替代，请改贴 {label} 详情页链接，"
                           f"或把数据源切换为另一家后重跑"}
    unique = list(dict.fromkeys(u.strip() for u in ok))
    r = mod.candidates_from_urls(unique, **({"fetch_detail": fetch_detail} if fetch_detail else {}))
    msg = r.get("message") or ""
    if skipped:
        msg += f"（已忽略 {len(skipped)} 条非 {label} 链接）"
    return {**r, "status": "fail" if r.get("status") == "fail" or r.get("blocked") else
            ("pass" if r.get("candidates") else "warn"),
            "message": msg or "手动链接未解析出候选",
            "candidates": r.get("candidates") or [],
            "screenshot": r.get("screenshot") or ""}


# 本地服务一次只接受一个主采集任务。自动排班休息时只保留上一班的冷却信息。
_shift_recovery = {}


class TaskRunner:
    """一个核查任务；进度通过队列推给 SSE。"""

    def __init__(self, task_id: str, params: dict):
        self.task_id = task_id
        self.params = params
        # 显式重试共用同一个工人池，单条接口也按一条独立的重试计划处理。
        self._retry_items = params.get("_retry_items", [params] if "_retry_ticket" in params else None)
        self._legacy_owners = {item["_retry_ticket"].row["id"]: store.recovery_owner(item["_retry_ticket"])
                               for item in self._retry_items or [] if store.recovery_owner(item.get("_retry_ticket"))}
        self.events: queue.Queue = queue.Queue()
        self.history: list = []  # 全量日志（刷新页面后 SSE 从这里回放）
        self.done = False
        self.stopped = False
        self._broker_cache = broker_directory.BrokerCache()
        self._loopnet_denied = False
        from pathlib import Path
        diagnostic_dir = (Path(config.DATA_DIR) if str(config.DB_PATH) != ":memory:"
                          and Path(config.DB_PATH).resolve().parent == Path(config.DATA_DIR).resolve() else None)
        self._sync_cache = SourceSync(diagnostic_dir / "source_sync.sqlite3") if diagnostic_dir else None
        from .candidate_cache import CandidateCache
        self._candidate_cache = CandidateCache(diagnostic_dir) if diagnostic_dir else None
        self._screen_paused = {}
        self._photo_counts = {}
        self._health_stop = threading.Event()
        self.collection_monitor = CollectionMonitor(
            task_id, path=diagnostic_dir / "collection_health.json" if diagnostic_dir else None,
            notify=self._collection_alert)
        self._source_reads = SourceReads(jitter=0.35, persistent_cache=self._sync_cache, observer=self._observe_read)
        self._source_recovery = SourceRecovery(
            delays=(120, 360),
            background=self._retry_items is None and not params.get("listing_urls"),
            scheduler=self._source_reads,
        )
        self._recovery_group = params.get("recovery_group")
        if self._recovery_group:
            self._source_recovery.restore(_shift_recovery.pop(self._recovery_group, {}))
        for key in params.get("verification_holds", ()):
            self._source_recovery.hold_manual(key)
        self._check_notices = {}
        self._detail_pools: dict = {}
        self._detail_pools_enabled = False
        self._detail_pool_lock = threading.Lock()
        self.current_record = 0  # 正在核查的记录 id（中止时用它兜底改判）
        self.current_step = ""  # 正在执行的步骤名（终止进度提示用）
        self._stop_at = 0.0
        self._wid_tls = threading.local()  # 工人编号（emit 前缀用，线程本地）
        self._incomplete_cities = []
        self.remaining_cities = []
        self.pause_reason = ""
        # ---- 进度快照（前端进度条 / 工人面板读取，只写不参与判定）----
        self.started_at = 0.0  # 任务开始时间戳（前端算已用时）
        self.approved = 0  # 已通过数（approved 的镜像）
        self.processed = 0  # 已开始处理的候选数
        self.worker_stats: dict = {}  # wid → {addr, last, level, ts, pass}
        self._stats_lock = threading.Lock()
        self._wait_notices = {}
        self._attempted_ids: set[int] = set()
        self._evidence_entries = {}
        self._save_evidence = False
        self._searching = set()
        self._busy = set()
        self._dispatch_queue = None
        self._dispatched = 0
        self.source_progress = SourceProgress()
        # ---- 全州模式（超级轮次）----
        # 一次任务遍历整州多个城市：当前城市在清单里的位置 / 总数 / 名字，
        # 已完成城市的累计通过数（每个城市内部计数从 0 开始，对外显示累计值）。
        self.city_index = 0
        self.city_total = 0
        self.city_name = ""
        self._base_approved = 0

    def dispatch_status(self):
        with self._stats_lock:
            active = self._dispatch_queue
            status = dict(searching=sorted(self._searching), busy=sorted(self._busy),
                          dispatched=self._dispatched)
        status["queued"] = active.qsize() if active is not None else 0
        status["wait_summary"] = active.wait_summary() if active is not None else ""
        status["cooldowns"] = active.cooldown_status() if active is not None else []
        if active is not None and not status["queued"] and status["searching"]:
            status["wait_summary"] = "等待列表返回：" + "、".join(status["searching"])
        return status

    def _record_evidence(self, record_id, *, final=False):
        try:
            row = store.get_record(record_id)
            if not row:
                return
            if final and row.get("conclusion") == "待重试":
                self.source_progress.update(row["source"], add={"retry": 1})
            view = task_evidence.record_view(row)
            if final:
                self.collection_monitor.record_final(
                    row, source_photos=len(view["photos"]), display_photos=self._photo_counts.get(record_id))
            with self._stats_lock:
                self._evidence_entries[record_id] = {
                    k: row[k] for k in ("id", "created_at", "listing_url")}
            self._push({"__evidence__": view})
        except Exception as exc:
            self.emit(f"记录 {record_id} 的图片状态未更新（{type(exc).__name__}）", "warn")

    def _wstat(self, wid: int) -> dict:
        """取（必要时创建）某个工人的状态字典，供前端分栏展示。"""
        with self._stats_lock:
            return self.worker_stats.setdefault(
                wid, {"addr": "", "last": "", "level": "", "ts": 0.0,
                      "pass": 0, "started_at": 0.0})

    def _push(self, ev: dict) -> None:
        """日志双写：队列供旧 SSE 消费，history 供刷新后回放。"""
        wid = getattr(self._wid_tls, "wid", None)
        if wid and "message" in ev:
            ev = dict(ev)
            ev["message"] = f"[工人{wid}] {ev.get('message', '')}"
            ev["worker"] = wid  # 结构化字段：前端据此把日志分到各工人的独立面板
        self.history.append(ev)
        self.events.put(ev)

    def stop(self) -> None:
        """协作式终止：当前操作完成后立即停止，不再处理后续候选。

        终止不是瞬时的（当前步骤要安全收尾），期间每 3 秒推送一次进度，
        让用户清楚看到"终止中"而不是以为页面卡死。"""
        if self.stopped:
            return
        self.stopped = True
        self._stop_at = time.time()
        # 立即置全局终止信号：让 loopnet 反爬冷却等长 sleep 立刻返回、
        # goto_retry 立刻抛异常，而不是等 30s 才 force_kill 浏览器（
        # 纯 time.sleep 根本不吃 force_kill，得靠这个信号打断）
        try:
            browser.request_stop()
        except Exception:
            pass
        step = self.current_step or "收尾"
        self._push({"time": datetime.now().strftime("%H:%M:%S"), "level": "warn",
                    "message": f"⏹ 已收到终止指令，当前步骤【{step}】正在安全收尾..."})

        def _watch():
            forced = False
            for _ in range(80):  # 最多播报 ~4 分钟，防止异常悬挂时刷屏
                if self.done:
                    return
                time.sleep(3)
                if self.done:
                    return
                wait = int(time.time() - self._stop_at)
                cur = self.current_step or "收尾"
                if wait >= 30 and not forced:
                    # 协作终止 30s 还没收尾 = 有 Playwright 调用僵死（页面挂起，
                    # 同步调用没有超时）。强制杀掉所有工人浏览器：卡死的调用
                    # 立即抛 TargetClosedError，工人几秒内退出，任务得以收尾。
                    forced = True
                    self._push({"time": datetime.now().strftime("%H:%M:%S"),
                                "level": "warn",
                                "message": f"⏹ 已等待 30s 仍未收尾（【{cur}】疑似卡死），"
                                           f"强制关闭全部工人浏览器强制终止..."})
                    try:
                        browser.force_kill_all()
                    except Exception:
                        pass
                    continue
                self._push({"time": datetime.now().strftime("%H:%M:%S"), "level": "warn",
                            "message": f"⏹ 终止中（已等待 {wait}s）：当前在【{cur}】，"
                                       f"完成后立即停止，不再处理后续候选..."})

        threading.Thread(target=_watch, daemon=True).start()

    def emit(self, msg: str, level: str = "info") -> None:
        wid = getattr(self._wid_tls, "wid", None)
        if wid:
            # 顺手记下该工人"最后一条日志"，前端工人面板显示当前在干什么
            st = self._wstat(wid)
            st["last"], st["level"], st["ts"] = msg, level, time.time()
        self._push(
            {"time": datetime.now().strftime("%H:%M:%S"), "level": level, "message": msg}
        )

    def _collection_alert(self, alert):
        labels = {
            "no_source_photos": "本次未取得有效房源原图，请核对图片下载日志",
            "approved_below_three_images": "记录已通过，但有效展示图片不足3张",
            "repeated_access_denial": "同一来源连续访问受限，已记录错误分类并按原调度冷却",
            "no_completed_activity": "5分钟未完成来源读取或候选核查，请检查当前等待及联网状态",
            "all_sources_limited": "全部来源受限，停止切换城市并保留未完成城市",
        }
        suffix = f" #{alert['record_id']}" if alert.get("record_id") else ""
        self.emit(f"采集告警 {alert.get('source') or ''}{suffix}："
                  + labels.get(alert["kind"], alert["kind"]), "warn")

    def _observe_read(self, source, cache_key, result, duration_ms, from_cache):
        result = result if isinstance(result, dict) else {"status": "fail"}
        failed = bool(request_log.classify_error(result=result))
        url = cache_key[1] if cache_key and cache_key[0] == "detail" else ""
        event = request_log.record_event(
            stage="source_read", source=source, task_id=self.task_id, url=url,
            record_id=getattr(self._wid_tls, "record_id", None), result=result,
            http_status=result.get("http_status"), duration_ms=duration_ms,
            outcome="failure" if failed else "success", cache_hit=bool(from_cache),
            candidate_count=len(result.get("candidates") or []))
        event["from_cache"] = bool(from_cache)
        self.collection_monitor.observe_request(event)

    def collection_health(self):
        result = self.collection_monitor.snapshot()
        result["sync_cache"] = self._sync_cache.snapshot() if self._sync_cache else {}
        return result

    def _retry_photo_evidence(self, original, photos, *, budget=None):
        """图片缺口只补同一挂牌；不重新支付已核实的地址、街景和查重。"""
        shots = list(original.get("screenshots") or [])
        if self.stopped:
            return photos, shots
        rid, source, url = original["id"], original["source"], original["listing_url"]
        # 固定领取后的版本，空结果和异常也必须校验，避免覆盖并发修改。
        initial = store.get_record(rid)
        if (not initial or initial.get("conclusion") != "核查中"
                or any(initial.get(key) != original.get(key)
                       for key in ("id", "address", "source", "listing_url"))):
            raise store.ManualReviewPreserved("补图前记录归属已变化")
        shots = list(dict.fromkeys([*shots, *initial["screenshots"]]))
        self.emit(f"补齐房源图片（{MIN_APPROVAL_PHOTOS} 张不同合格图或单张高置信同楼街景），复用已核实步骤")
        photo_summary_seen = False
        failure_kind = ""
        added = []
        conflict = ""
        price_budget = budget or record_retry.plan(original).get("budget")

        def check_info(info):
            nonlocal conflict
            address = original["address"]
            # 只用同楼同套间的新证据推翻旧结论，不把别的套间价格带进来。
            if (info.get("address") and same_building(address, info["address"])
                    and not (unit_key(address) and unit_key(info["address"])
                             and unit_key(address) != unit_key(info["address"]))):
                target = unit_key(address)
                spaces = [s for s in info.get("spaces") or [] if isinstance(s, dict)
                          and space_unit(s) == target and (not s.get("building_address")
                          or same_building(address, s["building_address"]))
                          and not s.get("building_unverified")]
                rows = spaces or ([None] if unit_key(info["address"]) == target else [])
                from .lease_policy import lease_fields
                lease = lease_fields(info)
                if lease["office_status"] == "exclude":
                    conflict = "补图时原挂牌明确为非办公用途"
                elif lease["availability"] == "unavailable":
                    conflict = "补图时原挂牌明确已出租或不可租"
                for space in rows:
                    terms = assess_terms(info, space)
                    monthly = max((v for v in (terms.get("base_monthly"), terms.get("known_monthly"),
                                  terms.get("quoted_total_monthly")) if _valid_monthly(v)), default=0)
                    if terms["office_status"] == "exclude" or terms["availability"] == "unavailable":
                        conflict = "补图时目标套间明确非办公或已不可租"
                    elif (monthly and price_budget and not terms.get("conflicts")
                          and not price_budget[0] <= monthly <= price_budget[1]):
                        conflict = "补图时目标套间明确月租已超出预算"
            return not conflict

        def checked_detail(link):
            info = self._source_detail(source, link) or {}
            return info if check_info(info) else dict(info, status="fail")

        def observe_photo(event):
            nonlocal photo_summary_seen
            if event.get("stage", "").startswith("photo_"):
                photo_summary_seen |= event.get("stage") == "photo_summary"
                self.collection_monitor.observe_request(event)

        try:
            with request_log.context(task_id=self.task_id, source=source, record_id=rid,
                                     observer=observe_photo):
                prior = dict(original, screenshots=shots)
                missing = max(0, MIN_APPROVAL_PHOTOS - len(approval_photos(prior)))
                if missing:
                    try:
                        added = local_gallery.cached_photos(prior, limit=missing, check_info=check_info)
                    except Exception as exc:
                        self.emit(f"本地来源图未能读取（{type(exc).__name__}），保留原图", "warn")
                if added:
                    self.emit(f"从本地缓存补齐 {len(added)} 张同挂牌来源图")
                if missing and not conflict and not self.stopped and (not added or len(approval_photos(
                        dict(prior, screenshots=[*shots, *added]))) < MIN_APPROVAL_PHOTOS):
                    added.extend(read_with_recovery(lambda: streetview.grab_listing_photos(
                        url, tag=f"r{rid}", address=original["address"],
                        fetch_detail=checked_detail)) or [])
                elif not conflict and not self.stopped:
                    count = len(approval_photos(dict(prior, screenshots=[*shots, *added])))
                    request_log.record_event(stage="photo_summary", task_id=self.task_id, source=source,
                                             record_id=rid, url=url, outcome="success", request_count=0,
                                             local_count=len(photos), saved_count=len(added), valid_count=count,
                                             missing_count=max(0, MIN_APPROVAL_PHOTOS-count))
        except Exception as exc:
            failure_kind = request_log.classify_error(exception=exc)
            self.emit(f"补图未完成（{type(exc).__name__}），保留已完成核查和图片", "warn")
        finally:
            if not photo_summary_seen:
                event = request_log.record_event(
                    stage="photo_summary", task_id=self.task_id, source=source, record_id=rid, url=url,
                    outcome="cancelled" if self.stopped else "failure" if failure_kind or not added else "success",
                    error_kind=failure_kind or ("cancelled" if self.stopped else "no_photos" if not added else ""),
                    request_count=0, saved_count=len(added), valid_count=len(added))
                self.collection_monitor.observe_request(event)
        current = store.get_record(rid)
        if current != initial:
            # 只收尾仍属于本次领取的未完成记录，保留并发备注和证据。
            if (current and current.get("conclusion") == "核查中"
                    and all(current.get(k) == initial.get(k) for k in
                            ("created_at", "address", "source", "listing_url"))):
                store.update_record(rid, expected_record=current, conclusion="待重试")
            raise store.ManualReviewPreserved("补图过程中记录已变化")
        if conflict:
            quality = dict(current.get("quality") or {})
            quality["conflicts"] = [*quality.get("conflicts", []), conflict]
            quality["verification"] = {}
            store.update_record(rid, expected_record=current, conclusion="不通过", notes=conflict, quality=quality)
            raise store.ManualReviewPreserved(conflict)
        if self.stopped or not added:
            return photos, shots
        shots = list(dict.fromkeys([*shots, *added]))
        if store.update_record(rid, expected_record=current, screenshots=shots) is False:
            raise store.ManualReviewPreserved("补图写回时记录已变化")
        return streetview.dedupe_photos([*photos, *added]), shots

    def _watch_collection(self):
        while not self._health_stop.wait(15):
            self.collection_monitor.check_idle(running=not self.done and not self.stopped)

    def _loopnet_detail(self, url):
        return self._source_detail("loopnet", url)

    def _cooling(self, key, phase, cooling):
        seconds = max(0, math.ceil(cooling.resume_at - time.monotonic()))
        self.source_progress.cooling(key, phase, cooling.reason, seconds)
        self.emit(f"{feed_of(key)[1]} {phase}：{cooling.reason}，冷却约 {seconds} 秒后"
                  f"尝试恢复（第 {cooling.attempt}/2 次）；其他来源继续", "warn")

    def _source_restored(self, key):
        self.source_progress.source_recovered(key)
        self.emit(f"{feed_of(key)[1]} 已恢复，继续读取")

    def _maps_progress(self, wid, message):
        previous = getattr(self._wid_tls, "wid", None)
        self._wid_tls.wid = wid
        try:
            self.emit(message)
        finally:
            self._wid_tls.wid = previous

    def _scheduled_wait(self, key, phase, pause):
        seconds = max(0, math.ceil(pause.resume_at - time.monotonic()))
        if seconds < 5:
            return
        now = time.monotonic()
        with self._stats_lock:
            notice = (key, phase, pause.reason)
            if now - self._wait_notices.get(notice, -math.inf) < 30:
                return
            self._wait_notices[notice] = now
        self.source_progress.cooling(key, phase, pause.reason, seconds)
        reason = "程序请求配额" if pause.reason == "窗口限流" else "站点限速"
        self.emit(f"{feed_of(key)[1]} {phase}：{reason}等待约 {seconds} 秒，"
                  "候选已挂起，其他工作继续")

    def _run_in_detail_lane(self, key: str, fn):
        """多工人模式下，每个站点固定由唯一专属线程和独立浏览器 Profile 读取详情，保持稳定会话。"""
        if not self._detail_pools_enabled:
            return fn()
        if self.stopped or browser.stop_requested():
            raise ReadDeadlineExceeded("详情读取已停止")
        with self._detail_pool_lock:
            pool = self._detail_pools.get(key)
            if pool is not None and pool.closed and not pool.thread.is_alive():
                self._detail_pools.pop(key)
                pool = None
            if pool is None:
                namespace = "" if key == "crexi" else f"_d_{key}"
                resource = str(config.CHROME_PROFILE_DIR) + namespace
                try:
                    pool = DetailLane(f"detail-{key}", lambda: browser.close_current(), resource=resource)
                except RuntimeError:
                    raise ReadDeadlineExceeded("该来源旧详情线程尚未退出，本轮隔离该会话") from None
                self._detail_pools[key] = pool
        wid = getattr(self._wid_tls, "wid", None)
        rid = getattr(self._wid_tls, "record_id", None)

        budget = {}

        def task():
            prev_wid = getattr(self._wid_tls, "wid", None)
            prev_rid = getattr(self._wid_tls, "record_id", None)
            # Crexi 沿用已登录主配置；其它工人使用 _w1/_w2，避免同目录冲突。
            browser.set_worker_ns("" if key == "crexi" else f"_d_{key}")
            self._wid_tls.wid = wid
            self._wid_tls.record_id = rid
            try:
                with browser.read_scope(lambda phase: None if pool.closed else
                                        self.emit(f"详情补抓：{phase}")) as scope:
                    budget["scope"] = scope if isinstance(scope, dict) else {
                        "deadline": time.monotonic() + browser.DETAIL_READ_SECONDS}
                    if self.stopped or browser.stop_requested():
                        raise ReadDeadlineExceeded("详情读取已停止")
                    return fn()
            finally:
                self._wid_tls.wid = prev_wid
                self._wid_tls.record_id = prev_rid

        try:
            future = pool.submit(task)
        except RuntimeError:
            raise ReadDeadlineExceeded("该来源详情会话已停止，本轮不再重用") from None
        queued_until = time.monotonic() + browser.DETAIL_READ_SECONDS
        hard_until = time.monotonic() + 900
        while True:
            now = time.monotonic()
            scope = budget.get("scope")
            expired = (now >= hard_until or
                       (scope is None and now >= queued_until) or
                       (scope is not None and not scope.get("paused")
                        and scope.get("clock", time.monotonic)() >= scope["deadline"]))
            if self.stopped or browser.stop_requested() or expired:
                pool.close(timeout=.1 if future.done() else 0)
                future.cancel()
                raise ReadDeadlineExceeded("详情读取已停止" if self.stopped or browser.stop_requested()
                                           else "详情补抓超过时间预算，保留为待重试")
            try:
                value = future.result(timeout=.1)
                now = time.monotonic()
                scope = budget.get("scope")
                if (self.stopped or browser.stop_requested() or now >= hard_until
                        or (scope is not None and not scope.get("paused")
                            and scope.get("clock", time.monotonic)() >= scope["deadline"])):
                    pool.close(timeout=.1)
                    raise ReadDeadlineExceeded("详情读取结束时已取消或超过预算，未采用迟到结果")
                return value
            except FutureTimeout:
                if future.done():
                    # 若是任务自身抛 TimeoutError，让异常向上传递；若恰好完成，
                    # 下一轮仍必须经过公共预算复查，不能从这里直接采用结果。
                    error = future.exception()
                    if error is not None:
                        raise error

    def _close_detail_pools(self) -> None:
        with self._detail_pool_lock:
            pools = list(self._detail_pools.items())
            self._detail_pools.clear()
        # 所有来源共用一个收尾预算，不能逐个无上限等待。
        deadline = time.monotonic() + 2.0
        for _, pool in pools:
            pool.close()
        for _, pool in pools:
            pool.close(timeout=max(0, deadline - time.monotonic()))

    def _flush_record(self, rid, note="任务结束，该地址未完成核查"):
        return store.flush_running_records(rid, note, expected_owner=self._legacy_owners.get(rid))

    def _source_detail(self, key, url, *, defer_busy=False, on_start=None, _read_state=None,
                       _revision=None, **kwargs):
        read_state = _read_state if _read_state is not None else {}

        def fetch_loopnet():
            # 交回队列不重置网络重放预算，防止恢复代理后反复创建新一轮重试。
            if read_state.get("attempts", 0) >= MAX_READ_ATTEMPTS:
                return {"status": "fail", "retryable": False,
                        "message": "读取重试预算已用尽，当前页面待重试"}
            try:
                result = loopnet.fetch_broker_info(url, _scheduled=True, **kwargs)
            except loopnet.ReadDeferred:
                raise
            except BaseException:
                read_state["attempts"] = read_state.get("attempts", 0) + 1
                raise
            read_state["attempts"] = read_state.get("attempts", 0) + 1
            return result

        def read_detail():
            with loaded_photos.collect(url) as collector:
                info = fetch_loopnet() if key == "loopnet" else feed_of(key)[0].fetch_broker_info(url, **kwargs)
                if not self.stopped:
                    collector.save(info)
                return info

        def _do_fetch():
            # 多工人预算由专属线程向等待方公开；单工人仍使用原同步预算。
            with (ExitStack() if self._detail_pools_enabled else
                  browser.read_scope(lambda phase: self.emit(f"详情补抓：{phase}"))):
                if key != "loopnet":
                    return read_with_recovery(read_detail)
                if self._loopnet_denied or self.stopped:
                    return {"blocked": True}
                before = read_state.get("attempts", 0)
                try:
                    result = read_with_recovery(read_detail)
                except loopnet.ReadDeferred as pending:
                    pending.started = pending.started or read_state.get("attempts", 0) > before
                    raise
                return result

        def attempt():
            if on_start is not None:
                on_start()
            result = self._run_in_detail_lane(key, _do_fetch)
            self.source_progress.note_verification(key, "详情", result)
            if key == "loopnet" and result.get("blocked") and (
                    result.get("http_status") not in (403, 429)
                    or result.get("requires_verification") or result.get("auth_required")):
                self._loopnet_denied = True
                self.emit("LoopNet 需要验证，停止自动打开后续详情页", "warn")
            return result

        reader = self._source_recovery.scheduled(
            key, attempt, lambda: self.stopped,
            cache_key=None if kwargs.get("screenshot") or self._retry_items is not None else detail_key(url, _revision),
            on_cooling=lambda pause: self._cooling(key, "详情", pause),
            on_recovered=lambda: self._source_restored(key),
            prepare_read=loopnet.read_delay if key == "loopnet" else None,
            on_wait=lambda pause: self._scheduled_wait(key, "详情", pause))
        try:
            return self._finish_read(reader, defer_busy=defer_busy)
        except NetworkRecoveryFailed as exc:
            code = f"（{exc.network_code}）" if exc.network_code else ""
            self.emit(f"{feed_of(key)[1]} 详情页网络连接失败{code}，本站暂停 {NETWORK_PAUSE_SECONDS} 秒，"
                      "当前房源待重试，其他来源继续", "warn")
            return {"status": "fail", "network_failed": True, "retryable": False,
                    "message": "详情页网络连接失败，待重试"}

    def _finish_read(self, reader, *, defer_busy=False):
        with closing(reader):
            while not self.stopped:
                try:
                    pause = next(reader)
                except StopIteration as done:
                    return done.value if done.value is not None else {"blocked": True}
                if defer_busy or pause.attempt or pause.reason == "共享冷却":
                    return {"status": "fail", "blocked": True, "cooldown_pending": True,
                            "read_after": pause.resume_at if not pause.attempt else 0, "message": pause.reason}
                # 已经建档的补充读取不能重跑价格、地址或付费步骤，仅等待当前站点空闲。
                wait = min(0.2, max(0, pause.resume_at - time.monotonic()))
                with browser.read_wait("同站请求排队", wait, announce=False):
                    time.sleep(wait)
        return {"status": "fail", "blocked": True, "message": "任务已停止"}

    def _optional_source_read(self, key, read, *, cache_key=None):
        # 可选照片/跨源补联系人不能抢到期探测，也不能绕过来源冷却。
        if self.stopped or not self._source_recovery.available(key):
            return {"status": "fail", "blocked": True, "message": "来源受限，跳过可选补证"}
        reader = self._source_recovery.scheduled(
            key, lambda: read_with_recovery(read), lambda: self.stopped,
            cache_key=None if self._retry_items is not None else cache_key, optional=True,
            on_cooling=lambda pause: self._cooling(key, "详情", pause))
        return self._finish_read(reader)

    def run(self, *, check_network=False) -> None:
        if check_network:
            threading.Thread(target=self._watch_collection, daemon=True,
                             name=f"collection-health-{self.task_id}").start()
        try:
            if check_network:
                self.current_step = "识别并验证代理网络"
                self.emit(self.current_step)
                target = int(self.params.get("target") or 3)
                with proxy_runtime.task(lambda: self.stopped or self.approved >= target, self.emit) as ready:
                    if ready and not self.stopped:
                        self._run()
                    elif not self.stopped:
                        self.emit("网络恢复超时，本轮未开始采集，保留进度供重试", "warn")
            else:
                self._run()
        except Exception as e:
            tb = traceback.format_exc()
            self.emit(f"任务异常终止: {e}", "error")
            self.emit(tb[-1500:], "error")
        finally:
            # 只收尾仍在核查的记录，不能覆盖已完成的判定。
            if self.current_record:
                try:
                    self._flush_record(self.current_record, "任务中止/异常，未完成验证")
                except Exception:
                    pass
            if self._save_evidence:
                try:
                    task_evidence.save(self.task_id, list(self._evidence_entries.values()),
                                       [e["__screenshot__"] for e in self.history if "__screenshot__" in e])
                except OSError:
                    self.emit("本次房源图片索引未保存", "warn")
            self._health_stop.set()
            if self._recovery_group:
                _shift_recovery.clear()
                _shift_recovery[self._recovery_group] = self._source_recovery.snapshot()
            self.collection_monitor.flush(force=True)
            self.done = True
            if self.stopped:
                self._push({"time": datetime.now().strftime("%H:%M:%S"),
                            "level": "warn", "message": "—— 任务已手动终止 ——"})
            self._push({"__done__": True})

    def _run(self) -> None:
        """任务入口：普通模式跑单个城市；全州模式（scope=state）先发现州内城市，
        再逐个调用 _run_city，通过数在全州范围内累计。"""
        p = self.params
        if self._retry_items is not None or str(p.get("scope") or "").strip().lower() != "state":
            self._run_city(p["city"], p["state"], int(p.get("target") or 3))
            return
        self._run_state()

    def _run_state(self) -> None:
        """多城市轮次：逐个跑用户勾选的城市，累计通过数达到 target 即结束。

        城市清单来自前端多选（params["cities"]）；留空时兼容旧行为，
        自动发现州内全部城市（state_cities）。max_hours 只作兜底保险。
        """
        p = self.params
        state = p["state"]
        target = int(p.get("target") or 3)
        max_hours = float(p.get("max_hours") or 240)
        picked = []
        seen = set()
        for c in (p.get("cities") or []):
            c = str(c).strip()
            if c and c.lower() not in seen:
                seen.add(c.lower())
                picked.append(c)
        if picked:
            self.emit(f"多城市轮次启动：{state}，共 {len(picked)} 个城市"
                      f"（{'、'.join(picked)}），累计目标 {target} 个通过地址")
            cities = picked
        else:
            self.emit("未指定城市清单，回退为自动发现全州城市（首次约 10~40 秒，之后走缓存）...")
            cities = state_cities.discover(state)
            if not cities:
                self.emit(f"未能发现 {state} 的城市清单（站点结构变更或被拦截），任务结束", "error")
                return
            self.emit(f"城市清单：共 {len(cities)} 个："
                      + "、".join(cities[:12]) + ("…" if len(cities) > 12 else ""))
        self.city_total = len(cities)
        # 只在本次多城市任务内移交候选，来源许可和等待时间沿用同一份状态。
        self._parked_details = []
        self._awaiting_probe = {}
        self._prefetched = set()
        self._city_order = tuple(cities)
        self._rolling_observations = Observations()
        sources = _selected_sources(p)
        deadline = time.time() + max_hours * 3600
        approved_total = 0
        for i, city in enumerate(cities, 1):
            if self.stopped or approved_total >= target:
                break
            if time.time() > deadline:
                self.emit(f"已达最长运行时限 {max_hours:g} 小时，停止继续切换城市", "warn")
                break
            if "commercialcafe" in sources and self._source_recovery.resume_for_city("commercialcafe"):
                self.emit("CommercialCafe 普通限流已冷却至少 30 分钟，在新城市重新检查可用性")
            # 普通冷却由调度器等候，明确要求人工验证的来源不自动恢复。
            if all(self._source_recovery.failure(key) is not None for key in sources) and not any(
                    self._source_recovery.check_at(key) is not None for key in sources):
                self.remaining_cities = list(dict.fromkeys(self._incomplete_cities + cities[i - 1:]))
                self.pause_reason = "所选数据源均受限，本轮无法继续读取"
                self.current_step = self.pause_reason
                self.collection_monitor.alert("all_sources_limited")
                break
            self.city_index, self.city_name = i, city
            self._next_city = cities[i] if i < len(cities) else None
            # 限制全州模式下每次向前补充的范围，后续正式轮次沿用原城市顺序。
            self._upcoming_cities = tuple(cities[i:i + 3])
            self._city_deadline = deadline
            self.emit(f"===== 轮次 {i}/{len(cities)}：{city}, {state}"
                      f"（累计已通过 {approved_total}/{target}）=====")
            try:
                got = self._run_city(city, state, max(1, target - approved_total))
            except Exception as e:
                self._incomplete_cities.append(city)
                self.emit(f"{city} 执行异常，跳过该城市继续下一个：{e}", "error")
                got = 0
            pending = [card.get("address", "") for card, _ in self._parked_details]
            pending.extend(card.get("address", "") for batch in self._awaiting_probe.values() for card in batch)
            self._rolling_observations.retain_buildings(pending)
            approved_total += int(got or 0)
            self._base_approved = approved_total
            with self._stats_lock:
                self.approved = approved_total
            # 城市之间彻底释放浏览器，避免下一个城市撞上配置目录锁
            try:
                browser.close_current()
            except Exception:
                pass
        self._report_state_result(approved_total, target)

    def _report_state_result(self, approved_total: int, target: int) -> None:
        done = self.city_index
        if self.stopped:
            self.emit(f"轮次任务已终止：跑了 {done}/{self.city_total} 个城市，"
                      f"累计通过 {approved_total}/{target}", "warn")
        elif approved_total >= target:
            self.emit(f"轮次目标达成：跑了 {done}/{self.city_total} 个城市，"
                      f"累计通过 {approved_total}/{target}", "pass")
        elif self.pause_reason:
            self.emit(f"轮次采集未完成，已暂停切换城市。{self.pause_reason}。"
                      f"已运行 {done}/{self.city_total} 个城市，累计通过 {approved_total}/{target}。"
                      f"待续跑 {len(self.remaining_cities)} 个城市（含未开始 {self.city_total - done} 个），"
                      f"包括 {'、'.join(self.remaining_cities[:8])}。请在访问恢复后重新启动任务。", "warn")
        elif self._incomplete_cities or done < self.city_total:
            pending = "、".join(self._incomplete_cities[:8])
            self.emit(f"轮次采集未完成，已运行 {done}/{self.city_total} 个城市，累计通过 {approved_total}/{target}"
                      + (f"，需重试的城市共 {len(self._incomplete_cities)} 个，包括 {pending}" if pending else ""), "warn")
        else:
            self.emit(f"轮次任务完成：{done}/{self.city_total} 个城市已遍历，"
                      f"累计通过 {approved_total}/{target}。"
                      f"可过几天再跑（已翻过的页会被跳过，接着上次的进度继续）", "warn")

    def _run_city(self, city: str, state: str, target: int) -> int:
        """单城市流水线：步骤1 采集 → 步骤2/3/4 核查；返回本城市通过数。

        全州模式对每个城市各调一次，target 传「剩余配额」。
        """
        try:
            browser.reset_stop()  # 新任务启动：清掉上次任务的终止标记
        except Exception:
            pass
        if not self.started_at:
            self.started_at = time.time()  # 前端"已用时"的起点（全州模式只记首次）
        p = self.params
        retry_items = self._retry_items
        price_min, price_max = int(p.get("price_min") or 0), int(p.get("price_max") or 2000)
        budget = (price_min, price_max)
        default_context = (city, state, budget)
        # 步骤1 数据源：支持单源（"loopnet"）或多源（"loopnet,crexi,commercialsearch"，
        # 前端多选）。多源按页轮询汇入同一条流水线，候选按归一化地址去重。
        sources = _selected_sources(p)
        n_workers = max(1, min(int(p.get("workers") or 1), 6))
        batch_size = n_workers
        with self._stats_lock:
            self._dispatched = 0
            self._dispatch_queue = None
            self._busy.clear()
            self._searching.clear()
        source = sources[0]
        feed, src_label, _domain = feed_of(source)
        manual_urls = [u for u in (p.get("listing_urls") or "").replace("\r", "").split("\n") if u.strip()]
        if retry_items is not None:
            if not retry_items or len(retry_items) != target or manual_urls:
                raise ValueError("重试任务缺少有效的记录清单")
            for item in retry_items:
                ticket = item.get("_retry_ticket")
                if (not isinstance(ticket, recovery.Ticket) or not ticket.explicit
                        or ticket.row["source"] != item["source"] or item["source"] not in sources
                        or item.get("_retry_phase") not in ("listing", "smarty", "verify34")):
                    raise ValueError("重试缺少有效的来源或断点")
                if ticket.mode not in ("retry", record_retry.LEGACY_FULL_REVIEW):
                    raise ValueError("未知的复核模式")
                if ticket.mode == record_retry.LEGACY_FULL_REVIEW:
                    location = record_retry.location_context(ticket.row)
                    if (ticket.resume is not None or item.get("_retry_phase") != "listing"
                            or not ticket.attempt_id or location != (item.get("city"), item.get("state"))):
                        raise ValueError("历史完整复核必须按原城市重新读取原挂牌")
        else:
            known_count = store.count_known()
            self.emit(f"开始核查：{city}, {state}，价格 ${price_min}-${price_max}/月，目标 {target} 个地址；"
                      f"步骤1 数据源：{' + '.join(feed_of(s)[1] for s in sources)}"
                      f"（列表并发上限 {min(n_workers, len(sources))}）；收录表共 {known_count} 条")
        progress = self.source_progress
        progress.begin_city(city, {key: feed_of(key)[1] for key in ([source] if manual_urls else sources)})
        approved = 0
        maps_jobs = _MapsJobs()
        seen_addrs: set = set()
        observations = getattr(self, "_rolling_observations", None) or Observations()
        page_sessions = ExitStack()
        seen_lock = threading.Lock()
        suite_ready = threading.Condition(seen_lock)
        pending_buildings = set()
        # 同一地址的补充证据可能分散在多个源。中断后必须能重新收齐这些页。
        pages_to_commit = set()

        def _activity(key, active):
            label = feed_of(key)[1]
            with self._stats_lock:
                if active:
                    self._searching.add(label)
                else:
                    self._searching.discard(label)

        dispatch_abort = threading.Event()

        def _cancelled():
            return self.stopped or approved >= target or dispatch_abort.is_set()
        incomplete = {}
        detail_failures = set()

        def _incomplete(key, reason, blocked=False):
            label = feed_of(key)[1] if key in FEEDS else key
            if key in FEEDS:
                progress.list_issue(key, reason, blocked)
            with self._stats_lock:
                value = f"{label} {reason}"
                if incomplete.get(key) == value:
                    return
                incomplete[key] = value
            self.emit(f"{label} 采集未完成，{reason}", "warn")

        next_city = getattr(self, "_next_city", None) if n_workers > 1 and not manual_urls and retry_items is None else None
        upcoming = getattr(self, "_upcoming_cities", (next_city,)) if next_city else ()
        active_lists = set(sources)
        held = getattr(self, "_awaiting_probe", {})
        advance_to = getattr(self, "_next_city", None) if not manual_urls and retry_items is None else None
        dry_pages = {key: set() for key in sources}
        open_batches = set()
        rolling = hasattr(self, "_parked_details") and not manual_urls and retry_items is None
        supplying = set(sources)

        def _park_for_next():
            if (not rolling or not advance_to or _cancelled() or open_batches or q.empty()
                    or self._parked_details or time.time() >= self._city_deadline):
                return False
            available = {key for key in sources if self._source_recovery.available(key)}
            # 另一个来源的列表也可能在等待 403 恢复，没有候选入队，不能阻止移交。
            parked = q.park_cooling(supplying & available, available)
            if not parked:
                return False
            for card, _ in parked:
                origin = card.setdefault("_origin_city", city)
                card.pop("_round_ready", None)
                detail_failures.add((origin, card.get("source") or source))
            self._parked_details = parked
            reason = f"挂起 {len(parked)} 条冷却候选，保留原城市及未查页，转到 {advance_to}"
            incomplete["冷却移交"] = reason
            self.emit(f"{city} {reason}")
            return True

        def _finish_idle():
            # 只在调度器已交付本轮全部结果后检查，不取消工人，也不吞掉挂起的分批候选。
            if _park_for_next():
                return True
            if not advance_to or _cancelled() or open_batches or (not rolling and any(held.values())):
                return False
            if (rolling and supplying and q.empty() and time.time() < self._city_deadline
                    and any(self._source_recovery.available(key) for key in set(sources) - supplying)
                    and all((wait := self._source_recovery.peek(key)) is not None
                            and wait.resume_at > time.monotonic() + 8 for key in supplying)
                    and not any(q.outstanding(key) for key in sources)):
                reason = f"剩余列表尚在冷却，保留未查页，转到 {advance_to}"
                incomplete["列表冷却"] = reason
                self.emit(f"{city} {reason}")
                return True
            dry = {key for key in active_lists if len(dry_pages[key]) >= 3}
            # 正常分页间隔、候选充足时的短暂停顿，都不能当成来源不可用。
            if not dry or any(not self._source_recovery.failure(key) for key in active_lists - dry):
                return False
            if not q.empty() or any(q.outstanding(key) for key in sources):
                return False
            names = "、".join(feed_of(k)[1] for k in sorted(dry))
            reason = f"{names} 连续至少 3 页无新候选，其他来源暂无可读列表，保留未查页，转到 {advance_to}"
            incomplete["换城"] = reason
            self.emit(f"{city} {reason}", "warn")
            return True

        def _source_stream(source_key, sessions):
            policy = self._source_recovery
            label = feed_of(source_key)[1]
            first = None
            while not _cancelled():
                if not policy.failure(source_key):
                    with seen_lock:
                        active_lists.add(source_key)
                        supplying.add(source_key)
                    try:
                        # 原城市详情先使用到期的读取许可，本站列表不提前发起新请求。
                        while rolling and not _cancelled() and source_key in carried and q.outstanding(source_key):
                            yield Cooling(source_key, time.monotonic() + 0.5, "候选充足", 0)
                        if _cancelled():
                            return
                        yield from _city_stream(source_key, first)
                    except Exception as exc:
                        if policy.check_at(source_key) is None:
                            raise
                        _incomplete(source_key, f"短重试异常（{type(exc).__name__}），转后台检测")
                    finally:
                        with seen_lock:
                            active_lists.discard(source_key)
                            supplying.discard(source_key)
                else:
                    with seen_lock:
                        active_lists.discard(source_key)
                        supplying.discard(source_key)
                if not policy.background:
                    return
                # 留在列表调度器内等候，候选耗尽时随城市迁移，绝不占用核验工人。
                while not _cancelled() and time.time() < getattr(self, "_city_deadline", math.inf):
                    failure = policy.failure(source_key)
                    due = policy.check_at(source_key)
                    if failure:
                        code = failure.get("http_status")
                        reason = f"HTTP {code}" if code else "访问受限"
                        with self._stats_lock:
                            incomplete.setdefault(source_key, f"{label} {reason}，未完成采集")
                        if due is None:
                            progress.list_issue(source_key, reason + "，需人工确认", True)
                            if source_key not in self._check_notices:
                                self.emit(f"{label} {reason}，需登录、验证或人工确认，不做后台试读", "warn")
                                self._check_notices[source_key] = None
                            return
                        left = max(0, due - time.monotonic())
                        if not math.isfinite(left):
                            self.emit(f"{label} 站点要求的等待时间过长，保留暂停", "warn")
                            return
                        progress.cooling(source_key, "列表", reason + "，后台检测", left)
                        if self._check_notices.get(source_key) != due:
                            self._check_notices[source_key] = due
                            when = datetime.fromtimestamp(time.time() + min(left, 315360000)).strftime("%m-%d %H:%M:%S")
                            self.emit(f"{label} {reason} 受限，下次后台检测 {when}" if left <= 315360000
                                      else f"{label} 站点指定长期暂停，当前排班不试读", "warn")
                        if not left:
                            break
                    with seen_lock:
                        collecting = bool(active_lists)
                    with self._stats_lock:
                        busy = bool(self._busy)
                    if not collecting and not busy and q.empty():
                        if not (due is not None and p.get("stop_at") and all(policy.failure(k) for k in sources)):
                            return
                    yield Cooling(source_key, time.monotonic() + 1, "后台检测等待", 0)
                else:
                    return
                if n_workers > 1 and len(sources) > 1:
                    browser.set_worker_ns(f"_p_{source_key}")
                self.emit(f"{label} 后台检测：试读 {city} 列表首页")
                def read_probe():
                    return feed_of(source_key)[0].search_candidates(
                        city, state, price_min, price_max, page=1, tag=f"task{self.task_id}",
                        limit={"crexi": 60, "cityfeet": 30, "commercialcafe": 30, "commercialsearch": 30,
                               "officespace": None, "cbre": None}.get(source_key, 40),
                        **({"_scheduled": True} if source_key == "loopnet" else {}))
                first = yield from policy.background_probe(
                    source_key, lambda: _capture_page(read_probe), _cancelled,
                    prepare_read=loopnet.read_delay if source_key == "loopnet" else None)
                self._check_notices.pop(source_key, None)
                if not _cancelled() and policy.available(source_key):
                    self._source_restored(source_key)
                    progress.list_recovered(source_key)
                    with self._stats_lock:
                        incomplete.pop(source_key, None)
                        waiting = held.pop(source_key, [])
                    for candidate in waiting:
                        q.defer(candidate)
                    if waiting:
                        self.emit(f"{label} 已将 {len(waiting)} 条挂起候选重新放回队列")
                        while not _cancelled() and q.outstanding(source_key):
                            yield Cooling(source_key, time.monotonic() + 0.5, "候选充足", 0)

        def _capture_page(read):
            with card_rescue.collecting() as evidence, card_capture.enabled() as captured:
                result = read()
                captured.attach(result)
                if evidence and result and result.get("skipped_listing_ids"):
                    result["_rescue_cards"] = evidence
                return result

        def _prefetch_cities(source_key):
            # 已完成的城市不占额度。额外补货只在有空闲工人时启用，限制空跑。
            if not upcoming:
                return
            order = getattr(self, "_city_order", ())
            options = order[self.city_index:] if order else upcoming
            skipped = 0
            slots = 0
            limit = 3 + (n_workers if source_key == "cimls" else 0)
            if rolling:
                limit += 2 * n_workers
            for origin in options:
                if _cancelled() or slots >= limit or time.time() >= self._city_deadline:
                    return
                if rolling and (source_key, origin) in self._prefetched:
                    continue
                key = store.page_key(origin, state, price_min, price_max, source=source_key)
                _, _, due = store.page_window(key)
                if due:
                    skipped += 1
                    continue
                if skipped:
                    self.emit(f"{feed_of(source_key)[1]} 跳过 {skipped} 个近期已查城市，下一站 {origin}")
                    skipped = 0
                yield slots, origin
                slots += 1

        def _city_stream(source_key, first):
            try:
                with ExitStack() as current:
                    yield from _city_pages(source_key, current, city, first=first)
            finally:
                with seen_lock:
                    active_lists.discard(source_key)
            # 同一来源始终只有一个列表读取者。跨城复用工人队列、详情许可和冷却期限。
            next_refill = 0.0
            for index, origin in _prefetch_cities(source_key):
                extra = rolling and index >= (3 + n_workers if source_key == "cimls" else 2)
                while not _cancelled() and time.time() < self._city_deadline:
                    if not self._source_recovery.available(source_key):
                        return
                    with self._stats_lock:
                        busy = len(self._busy)
                    with seen_lock:
                        collecting = bool(active_lists)
                    if not collecting and not busy and q.empty():
                        return
                    # 全员空闲且只剩冷却项时，交回原来的整队换城流程，避免预取拖住移交。
                    if extra and index >= 3 and not busy and q.only_cooling():
                        return
                    # 预留一个即将空出的窗口，图片下载和核查不拦住下一城的列表。
                    slots = q.available_slots()
                    # 由原列表线程响应空闲窗口，工人不另开浏览器或绕过共享许可。
                    shortage = n_workers - busy - slots
                    if (shortage >= (1 if extra else 0) and slots < n_workers
                            and time.monotonic() >= next_refill
                            and not q.pending_reads(source_key) and q.source_depth(source_key) < batch_size):
                        break
                    yield Cooling(source_key, time.monotonic() + 0.5, "等待跨城补充", 0)
                else:
                    return
                # 没有跨城进度记录时沿用旧上限，只有全队冷却才补第三城。
                cooling = q.only_cooling()
                if not extra and index >= 2 and not cooling and source_key != "cimls":
                    return
                if rolling:
                    self._prefetched.add((source_key, origin))
                reason = "仅剩冷却候选" if cooling else "可领取候选不足"
                if extra:
                    reason = f"缺 {shortage} 条可立即领取的候选，空闲补货"
                    next_refill = time.monotonic() + 2.0
                self.emit(f"跨城补充：{city} {reason}，{feed_of(source_key)[1]} 预取 {origin}（最多 3 页）")
                try:
                    with ExitStack() as ahead, closing(_city_pages(source_key, ahead, origin, ahead=True)) as pages:
                        wait_budget = 8.0
                        for batch in pages:
                            if isinstance(batch, Cooling) and batch.reason != "候选充足":
                                # 连续短退避也要累计；不把读页耗时或整页候选分批交付算作退避。
                                wait_budget -= max(0, batch.resume_at - time.monotonic())
                                if batch.attempt or wait_budget <= 0 or time.time() >= self._city_deadline:
                                    self.emit(f"{origin} {feed_of(source_key)[1]} 预取遇限速，留待正式轮次")
                                    return
                            yield batch
                except Exception as exc:
                    self.emit(f"{origin} 预取异常（{type(exc).__name__}），保留进度", "warn")
                    return
                finally:
                    if source_key in incomplete:
                        progress.list_issue(source_key, incomplete[source_key])

        def _city_pages(source_key, sessions, city, ahead=False, first=None):
            """单数据源的候选流：先探出真实总页数，然后把「所有未检查过的页」打乱
            顺序全部遍历，每页先把"已收录/失败档案"的地址剔除，产出 (源, 批) 元组。

            - 不再抽固定数量页：一次排队全部页，顺序随机（用户要求"全查但顺序随机"）
            - 跨任务记住查过的页，下次从没查过的页里随机排在前面（断点续跑的基础）
            - 本源被反爬拦截/地区无覆盖时只结束本源，不影响其他源继续跑
            """
            partial_sources = {}
            issues = {} if ahead else incomplete

            def _ahead_issue(key, reason, blocked=False):
                issues[key] = reason
                progress.list_issue(key, reason, blocked)
                self.emit(f"{city} {feed_of(key)[1]} 预取未完成，{reason}", "warn")

            report_issue = _ahead_issue if ahead else _incomplete
            if n_workers > 1 and len(sources) > 1:
                browser.set_worker_ns(f"_p_{source_key}")
            _feed, _label, _domain = feed_of(source_key)
            reader = None
            reader_version = None
            reader_page = 0

            def _next_page(number):
                # 连续滚动页绑定旧标签。换代理或上一轮读取失败后，重建并走回中断页。
                nonlocal reader, reader_version, reader_page
                version = proxy_runtime.generation()
                if reader is None or reader_version != version or reader_page != number - 1:
                    if reader is not None:
                        reader.close()
                    reader = sessions.enter_context(closing(_feed.search_pages(
                        city, state, price_min, price_max, tag=f"task{self.task_id}")))
                    reader_version, reader_page = version, 0
                while reader_page < number and not _cancelled():
                    reader_page += 1
                    try:
                        result = next(reader, None)
                    except Exception:
                        reader_version = None
                        raise
                    if result is None or result.get("status") == "fail" or result.get("blocked"):
                        reader_version = None
                        return result
                    if reader_page == number:
                        return result
                return None
            sequential = bool(getattr(_feed, "SEQUENTIAL_PAGES", False))
            page_ids = set()
            page_signatures = set()
            last_page = False
            no_new_streak = 0  # 连续多少页无全新候选（第 2 页起计）
            # OfficeSpace 为独立滚动区，同一页要滚到底，不能在第 40 个挂牌截断。
            per_page = {"crexi": 60, "cityfeet": 30, "commercialcafe": 30,
                        "commercialsearch": 30, "officespace": None, "cbre": None}.get(source_key, 40)
            skey = store.page_key(city, state, price_min, price_max, source=source_key)
            seen_pages, cached_total, due = store.page_window(skey)
            used: set = set()
            visits = 0
            total_pages = 0
            if due:
                reason = f"{city} 近期已完整检查全部{cached_total}页，保留翻页进度"
                self.emit(f"{_label} {reason}，{due:%m-%d %H:%M:%S} 后可再查")
                if not ahead:
                    progress.update(source_key, listing="近期已查", skip_reason=reason,
                                    next_check_at=due.timestamp())
                return
            plan: list = [1] if first and 1 not in seen_pages and not hasattr(_feed, "search_pages") else []

            def _recover_page(number, read):
                def read_cards():
                    return _capture_page(read)

                def restored():
                    self._source_restored(source_key)
                    progress.list_recovered(source_key)
                    self.emit(f"{_label} 已恢复，继续第 {number} 页")
                result = yield from self._source_recovery.scheduled(
                    source_key, read_cards, _cancelled,
                    cache_key=None if hasattr(_feed, "search_pages") else ("page", skey, number),
                    on_cooling=lambda pause: self._cooling(source_key, "列表", pause),
                    on_recovered=restored,
                    prepare_read=loopnet.read_delay if source_key == "loopnet" else None,
                    on_wait=lambda pause: self._scheduled_wait(source_key, "列表", pause))
                if (result is not None and result.get("status") != "fail" and not result.get("blocked")
                        and source_key not in partial_sources):
                    progress.list_recovered(source_key)
                return result

            def _read_page(number, *, probe=False):
                read_attempts = 0

                def fetch_page():
                    nonlocal read_attempts
                    if source_key == "loopnet" and read_attempts >= MAX_READ_ATTEMPTS:
                        return {"status": "fail", "retryable": False, "candidates": [],
                                "message": "读取重试预算已用尽，当前页面待重试"}
                    try:
                        result = _feed.search_candidates(
                            city, state, price_min, price_max, limit=per_page,
                            tag=f"task{self.task_id}", page=number,
                            **({"_scheduled": True} if source_key == "loopnet" else {}))
                    except loopnet.ReadDeferred:
                        raise
                    except BaseException:
                        read_attempts += 1
                        raise
                    read_attempts += 1
                    return result

                def read_page_with_recovery():
                    before = read_attempts
                    try:
                        return read_with_recovery(fetch_page)
                    except loopnet.ReadDeferred as pending:
                        pending.started = pending.started or read_attempts > before
                        raise

                for attempt in range(2):
                    result = yield from _recover_page(number, read_page_with_recovery)
                    if result is None:
                        return {"status": "fail", "message": "读取已取消", "candidates": []}
                    if not probe and result.get("_rescue_cards") and result.get("rescue_address_only"):
                        card_rescue.supplement(result, source_key, city, state, _cancelled, self.emit)
                    if (ahead or attempt or self.stopped or approved >= target or not result.get("retryable")
                            or result.get("blocked") or result.get("not_found")
                            or result.get("status") == "pass"):
                        return result
                    self.emit(f"{_label} 第 {number} 页未加载完成，重试同一页一次", "warn")

            def _probe_last_page(upper: int) -> int:
                """二分探测真实末页。列表页上的「共 N 条」估值靠不住：实测 Chicago 办公室
                ≤$2000/月 报 1323 条（≈44 页），实际只能翻到第 16 页——第 17 页起站点
                既不报错也不返回空，而是把第 1 页原样再发一遍。所以只能用「请求页码 vs
                页面当前页标记」当信号做二分，log2(44)≈6 次请求探出真值。
                只有「列表页条数估值不可信 + 能上报页码标记」的数据源才做二分；
                其他源（LoopNet/CityFeet/Crexi 的分页条就是真值）直接沿用估值。"""
                if not (getattr(_feed, "PAGE_OK_SIGNAL", False)
                        and getattr(_feed, "PAGES_ESTIMATE_UNRELIABLE", False)):
                    return max(int(upper), 1)
                lo, hi = 1, max(int(upper), 1)
                while lo < hi:
                    if _cancelled():
                        return 0
                    mid = (lo + hi + 1) // 2
                    r = yield from _read_page(mid, probe=True)
                    if _cancelled():
                        return 0
                    if r.get("blocked") or r["status"] == "fail":
                        report_issue(source_key, f"探测第 {mid} 页失败，未更新末页。{r['message']}")
                        return 0
                    if r.get("not_found") or r.get("empty"):
                        hi = mid - 1
                    elif r.get("page_ok") and (r.get("candidates") or r.get("filtered")):
                        lo = mid
                    else:
                        report_issue(source_key, f"无法确认第 {mid} 页，未更新末页")
                        return 0
                return lo

            def _confirm_pages(est):
                if est > 1 and getattr(_feed, "PAGES_ESTIMATE_UNRELIABLE", False) and getattr(_feed, "PAGE_OK_SIGNAL", False):
                    self.emit(f"  {_label} 列表页估值 {est} 页，正在探测真实末页...")
                total = (yield from _probe_last_page(est)) if est > 1 else est
                if total and not _cancelled():
                    self.emit(f"  {_label} 该搜索条件下共 {total} 页（约 {per_page} 条/页）")
                    store.page_limit_set(skey, total)
                return total

            parsed_cards = set()
            consecutive_overlaps = 0
            parse_misses = 0
            cafe_last = 0
            while not _cancelled():
                if sequential:
                    # 无可靠页码的站点必须从首页顺序核对，旧的估算页数不能证明某一页存在。
                    if last_page:
                        return
                    plan = [visits + 1]
                if not plan:
                    if not total_pages and cached_total:
                        total_pages = cached_total
                        self.emit(f"  {_label} 该搜索条件实测末页为第 {total_pages} 页"
                                  f"（沿用上次探测结果，过期自动重探）")
                    if not total_pages:
                        # 总页数未知（数据源没暴露分页条）：必须逐页往下探，
                        # 否则会永远只跑第 1 页——实测 CityFeet 卡在首页反复抓同一批，
                        # 已收录的全跳过、页面一直停在同一个列表页
                        nxt = (max(used) + 1) if used else 1
                        if ahead:
                            while nxt in seen_pages:
                                nxt += 1
                        plan = [nxt]
                        if nxt == 1:
                            self.emit(f"步骤1（{_label}）：先用第 1 页探测该搜索条件共有多少页...")
                        else:
                            self.emit(f"步骤1（{_label}）：总页数未知，顺序探测第 {nxt} 页"
                                      f"（仅在确认末页后结束遍历）...")
                    else:
                        remaining = [p for p in range(1, total_pages + 1)
                                     if p not in used and p not in seen_pages]
                        if not remaining:
                            self.emit(f"{_label} 共 {total_pages} 页近期已检查，未发现待查新页；"
                                      "保留翻页进度，不清空重扫", "warn")
                            return
                        plan = remaining
                        if ahead:
                            self.emit(f"{_label} 预取 {city}，按页码从第 {plan[0]} 页继续，最多读取 3 页")
                        else:
                            random.shuffle(plan)
                            self.emit(f"步骤1：{_label} 全部 {total_pages} 页按随机顺序遍历"
                                      f"（本轮 {len(plan)} 页，已跳过检查过的 {len(seen_pages)} 页）："
                                      + "、".join(f"第{p}页" for p in plan))
                produced = 0
                for page_no in list(plan):
                    if ahead and (visits >= 3 or time.time() >= self._city_deadline):
                        return
                    if _cancelled():
                        return
                    if total_pages and page_no > total_pages:
                        continue
                    if (not ahead and upcoming and len(dry_pages[source_key]) >= 3 and q.only_cooling()):
                        _incomplete(source_key, f"{city} 连续 3 页无新候选且队列仅有冷却项，"
                                               f"保留未查页，先补充 {upcoming[0]}")
                        return
                    # 只限制下一页的新读取，不能阻塞上一页提交、生成器收尾或其他来源。
                    if visits:
                        if ahead:
                            with self._stats_lock:
                                occupied = len(self._busy)
                            if occupied + q.available_slots() >= n_workers:
                                return
                        while not _cancelled() and (_batch_outstanding(source_key, paging=True)
                                                    or q.available_slots() >= n_workers):
                            yield Cooling(source_key, time.monotonic() + 0.5, "候选充足", 0)
                        if _cancelled():
                            return
                    used.add(page_no)
                    visits += 1
                    self.current_step = f"步骤1 {_label} 采集第{page_no}页"
                    progress.update(source_key, listing="读取中", listing_city=city, page=page_no,
                                    skip_reason="", next_check_at=0, list_retry_at=0, list_issue="")
                    self.emit(f"步骤1：{_label} {city} 采集候选（第 {page_no}/{total_pages or '?'} 页，"
                              f"已访问 {visits} 页）...")
                    # 只重放未提交的页，仍经过本轮地址去重、初筛和所有业务核查。
                    cache = self._candidate_cache
                    saved = (cache.get(skey, page_no) if cache and page_no not in seen_pages
                             and not first and not self._source_recovery.failure(source_key) else None)
                    if saved:
                        r1 = saved
                        self.emit(f"{_label} {city} 第 {page_no} 页从本地恢复 {len(r1['candidates'])} 条候选")
                        if r1.get("missing_cards"):
                            cache.discard(skey, page_no)
                    elif first and page_no == 1 and not hasattr(_feed, "search_pages"):
                        r1, first = first, None
                    elif hasattr(_feed, "search_pages"):
                        r1 = yield from _recover_page(page_no, lambda: read_with_recovery(lambda: _next_page(page_no)))
                        if r1 is None:
                            if source_key in partial_sources:
                                progress.list_issue(source_key, "已遍历可读挂牌，缺失页保留待补查")
                            else:
                                progress.update(source_key, listing="已读完")
                            return
                    else:
                        r1 = yield from _read_page(page_no)
                    if cache and not saved and r1 and r1.get("candidates") and not r1.get("_rescue_cards"):
                        if cache.put(skey, page_no, r1):
                            images = sum(bool(c.get("_screen_card") or c.get("_listing_card_photo")
                                              or c.get("_loopnet_card")) for c in r1["candidates"])
                            self.emit(f"{_label} {city} 第 {page_no} 页已缓存 {len(r1['candidates'])} 条候选，"
                                      f"其中 {images} 条带卡片图，页面截图{'有' if r1.get('screenshot') else '无'}")
                        elif r1.get("status") == "pass" and not r1.get("skipped_count"):
                            self.emit(f"{_label} 第 {page_no} 页未写入候选缓存，继续本轮处理", "warn")
                    if _cancelled():
                        return
                    # 离开来源读取锁再做补录，探测末页不额外调用 AI。
                    progress.note_verification(source_key, "列表", r1)
                    if r1.get("_rescue_cards"):
                        card_rescue.supplement(r1, source_key, city, state, _cancelled, self.emit)
                        if _cancelled():
                            return
                    self.emit(f"步骤1结果（第{page_no}页）：{r1['message']}",
                              "pass" if r1["status"] == "pass" else "warn")
                    if (visits == 1 or r1["status"] != "pass") and r1.get("screenshot"):
                        self._push({"__screenshot__": {"step": "step1", "path": r1["screenshot"]}})
                    # 真实空页、完整但全被地域过滤的页、未读到内容的页分别处理。
                    end = r1.get("not_found") or r1.get("empty")
                    filtered = r1.get("filtered") or (sequential and r1.get("page_ids"))
                    if (source_key == "loopnet" and r1.get("parse_failed") and not end
                            and not r1.get("blocked") and r1.get("http_status") in (None, 200)
                            and r1["status"] == "warn" and not r1.get("candidates")):
                        parse_misses += 1
                        partial_sources[source_key] = True
                        report_issue(source_key, f"第 {page_no} 页卡片地址未解析，保留该页待补查")
                        if parse_misses >= 3:
                            self.emit("LoopNet 连续 3 页未解析到地址，暂停该城市的 LoopNet 读取", "warn")
                            return
                        if not total_pages:
                            total_pages = int(r1.get("total_pages") or 0)
                        if total_pages > 1:
                            yield []
                            continue
                        return
                    parse_misses = 0
                    if source_key == "commercialcafe" and r1.get("http_status") in (403, 429):
                        reason = ("站点要求人工验证或登录，未自动重试" if
                                  r1.get("requires_verification") or r1.get("auth_required")
                                  else "已达到恢复次数或等待上限，保留本页待恢复")
                        self.emit(f"CommercialCafe 第 {page_no} 页 HTTP {r1['http_status']}，{reason}", "warn")
                    if (r1.get("blocked") or r1.get("bad_city") or r1["status"] == "fail"
                            or (not end and (r1.get("page_ok") is False
                                            or not (r1["candidates"] or filtered)))):
                        report_issue(source_key, f"第 {page_no} 页未记为已检查。{r1['message']}", r1.get("blocked"))
                        return
                    if r1.get("missing_cards"):
                        partial_sources[source_key] = True
                        report_issue(source_key, f"第 {page_no} 页有 {r1['missing_cards']} 条挂牌未渲染，"
                                     "其余已匹配挂牌继续采集，该页待补查")
                    if r1.get("skipped_count"):
                        partial_sources[source_key] = True
                        report_issue(source_key, f"第 {page_no} 页原解析缺地址 {r1['skipped_count']} 条，"
                                    "该页保留待补查，其余挂牌继续采集")
                    if end and (sequential or page_no == 1 or not total_pages):
                        if (source_key == "cimls" and r1.get("empty") and r1.get("page_ok")
                                and r1.get("last_page") and r1.get("total_pages") == page_no
                                and not r1.get("not_found") and not r1.get("index_miss")
                                and r1.get("http_status") in (None, 200)
                                and not r1.get("skipped_count") and not r1.get("missing_cards")):
                            store.page_limit_set(skey, page_no)
                            with seen_lock:
                                pages_to_commit.add((skey, page_no))
                        if r1.get("index_miss"):
                            progress.update(source_key, listing="索引未匹配", issue=r1["message"])
                        elif visits == 1 and re.search(r"HTTP\s*(404|410)", r1["message"]):
                            progress.list_issue(source_key, r1["message"])
                        elif source_key not in partial_sources:
                            progress.update(source_key, listing="已读完" if visits > 1 else "无结果")
                        else:
                            progress.list_issue(source_key, "已遍历可读挂牌，缺失页保留待补查")
                        return
                    # 原始 ID 在解析地址前就已收集，重叠页可能补出先前缺失的有效挂牌。
                    cards = {(store.canonical_listing_url(c.get("listing_url", "")), _dispatch_key(c))
                             for c in r1["candidates"]}
                    signature = frozenset(r1.get("page_ids") or (url or addr for url, addr in cards))
                    confirmed_next = (r1.get("page_ok") is True and page_no < int(r1.get("total_pages") or 0))
                    overlap = signature in page_signatures or (sequential and signature <= page_ids)
                    consecutive_overlaps = consecutive_overlaps + 1 if overlap and not cards - parsed_cards else 0
                    parsed_cards.update(cards)
                    if signature:
                        # 已确认页码且还有下一页时，允许一次完整重叠，避免挡住第三页的新挂牌。
                        if consecutive_overlaps and (not confirmed_next or consecutive_overlaps >= 2):
                            report_issue(source_key, f"第 {page_no} 页重复同一批挂牌，停止该来源并保留未完成进度")
                            return
                        page_signatures.add(signature)
                    if sequential:
                        # 按页面原始挂牌去重，不能把「全是历史地址」误判为首页回落。
                        if not signature:
                            report_issue(source_key, f"第 {page_no} 页缺少可核对的挂牌标识")
                            return
                        page_ids.update(signature)
                        last_page = bool(r1.get("last_page"))
                        if last_page and not r1.get("skipped_count") and not r1.get("missing_cards"):
                            store.page_limit_set(skey, page_no)
                    if end:
                        real = int(r1.get("total_pages") or 0) or max(page_no - 1, 0)
                        if real and (not total_pages or real < total_pages):
                            total_pages = real
                            why = ("页码越界（站点回落成第 1 页）" if r1.get("page_ok") is False
                                   else "空页/404")
                            self.emit(f"  实测第 {page_no} 页为{why}，真实总页数收窄为 "
                                      f"{total_pages} 页，后续只抽 1-{total_pages}", "warn")
                            if r1.get("page_ok") is False:  # 确定性信号才写缓存
                                store.page_limit_set(skey, total_pages)
                        continue
                    progress.list_recovered(source_key)
                    progress.update(source_key, listing="已读取" if r1["candidates"] else "无匹配",
                                    add={"candidates": len(r1["candidates"])})
                    if source_key in partial_sources:
                        progress.list_issue(source_key, "部分挂牌未渲染或缺地址，其余继续采集，缺失页保留待补查")
                    deferred = 0
                    if source_key == "commercialcafe" and r1.get("page_ok") is True:
                        confirmed = int(r1.get("page_confirmed_last") or 0)
                        visible = int(r1.get("page_visible_max") or 0)
                        if confirmed >= max(page_no, visible) and confirmed != cafe_last:
                            self.emit(f"CommercialCafe 同筛选末页控件确认 {confirmed} 页，之前为 {total_pages or '未知'}")
                            cafe_last = total_pages = confirmed
                            store.page_limit_set(skey, confirmed)
                        elif not cafe_last and total_pages and visible > total_pages:
                            self.emit(f"CommercialCafe 分页链接超出原 {total_pages} 页，继续到第 {visible} 页，末页待确认")
                            total_pages = visible
                    if not sequential and not total_pages and r1.get("total_pages"):
                        est = int(r1["total_pages"])
                        if (est > 1 and getattr(_feed, "PAGES_ESTIMATE_UNRELIABLE", False)
                                and getattr(_feed, "PAGE_OK_SIGNAL", False)):
                            deferred = est
                        else:
                            total_pages = yield from _confirm_pages(est)
                        if _cancelled():
                            return
                    if self._sync_cache:
                        changes = self._sync_cache.track(source_key, r1["candidates"])
                        self._source_reads.observe_cards(source_key, r1["candidates"])
                        if changes:
                            self.emit(f"{_label} 列表增量：首次见到 {changes['new']} 条，"
                                      f"有变化 {changes['changed']} 条，未变 {changes['unchanged']} 条")
                    fresh, skip_known, skip_failed, skip_use = [], 0, 0, 0
                    skip_seen = skip_history = skip_city = 0
                    ambiguous = False
                    for c in r1["candidates"]:
                        if ahead and not matches_location(c["address"], city, state):
                            skip_city += 1
                            ambiguous = True
                            continue
                        if (c.get("office_status") == "exclude"
                                or office_use(c.get("use_type") or c.get("property_type")) == "exclude"):
                            skip_use += 1
                            continue
                        observations.observe({k: v for k, v in c.items() if not k.startswith("_")}, source_key)
                        with seen_lock:
                            key = _dispatch_key(c)
                            if key in seen_addrs:
                                skip_seen += 1
                                continue
                        if store.is_known_address(c["address"]):
                            skip_known += 1
                            self.emit(f"{_label} 已收录，跳过重复地址 → {c['address']}")
                            continue
                        hit, _reason = store.is_failed_address(_dispatch_address(c))
                        if hit:
                            skip_failed += 1
                            continue
                        # 按新预算重查价格淘汰项，其他历史记录仍去重。
                        c["source"] = source_key
                        if store.has_record_for_address(_dispatch_address(c), c.get("listing_url", ""),
                                                        budget=budget, increment=c):
                            skip_history += 1
                            continue
                        fresh.append(dict(c, _origin_city=city) if ahead else c)
                    # 解析、去重或末页探测期间取消，不能消耗本页。
                    if _cancelled():
                        return
                    self.emit(f"{_label} 第{page_no}页候选 {len(r1['candidates'])} 条，"
                              f"去重后可派发 {len(fresh)} 条（本轮重复 {skip_seen}，历史记录 {skip_history}，"
                              f"已收录 {skip_known}，失败档案 {skip_failed}，非办公 {skip_use}，"
                              f"跨城不符 {skip_city}）", "info" if fresh else "warn")
                    if skip_use:
                        self.emit(f"搜索前置剔除 {skip_use} 条明确非办公挂牌，未进入详情或核查", "info")
                    if fresh:
                        fresh = _screen_page(fresh, _feed, source_key, _label)
                        for card in fresh:
                            try:
                                card["_priority"] = _candidate_score(card, _price_state(card, budget)[0], budget)
                            except (ValueError, TypeError, AttributeError, OverflowError):
                                card["_priority"] = 0  # 异常字段只影响本卡排序。
                    if advance_to and not ahead:
                        if fresh:
                            dry_pages[source_key].clear()
                        else:
                            dry_pages[source_key].add(page_no)
                    if fresh:
                        # 先派发首页，下一次取批时才探测末页。取消时保留未派完的页供重查。
                        produced += len(fresh)
                        open_batches.add(source_key)
                        try:
                            complete = yield from page_batches(
                                source_key, fresh, _batch_outstanding, _cancelled, size=batch_size,
                                failed=self._source_recovery.failure)
                        finally:
                            open_batches.discard(source_key)
                        if _cancelled():
                            return
                        if not complete:
                            report_issue(source_key, f"第 {page_no} 页详情受限，停止派发，保留本页待重查", True)
                            return
                    if deferred and not ahead:
                        while not _cancelled() and q.outstanding(source_key):
                            yield Cooling(source_key, time.monotonic() + 0.5, "候选充足", 0)
                        if _cancelled():
                            return
                        total_pages = yield from _confirm_pages(deferred)
                        if _cancelled():
                            return
                    if not r1.get("skipped_count") and not r1.get("missing_cards") and not ambiguous:
                        with seen_lock:
                            pages_to_commit.add((skey, page_no))
                    seen_pages.add(page_no)
                    if ahead and (fresh or (ambiguous and not q.only_cooling())):
                        # 已交付完整一页后让出来源；地址归属不明的页留待正式轮次复查。
                        return
                    if skip_known or skip_failed:
                        self.emit(f"  第{page_no}页剔除：已收录 {skip_known} 个 / 失败档案 {skip_failed} 个", "warn")
                    if not fresh:
                        if source_key in issues and source_key not in partial_sources:
                            return
                        if page_no > 1 and not sequential and not total_pages:
                            no_new_streak += 1
                            if no_new_streak >= 5:
                                report_issue(source_key, f"连续 {no_new_streak} 页无新候选，无法确认末页")
                                return
                        self.emit(f"{_label} 第 {page_no} 页无全新候选，继续检查其他可读页面", "warn")
                        if len(sources) > 1 or advance_to:
                            # 空批次也结束本轮，下一轮继续翻页，避免历史页扣住其他源的核查。
                            yield []
                        continue
                    no_new_streak = 0
                    # seen_addrs 的登记已移交给外层轮询生成器（yield 时登记）：
                    # 内层这里如果先登记，外层的跨源去重会把整批误判成"已见过"，
                    # 一条候选都出不去（实测 Tacoma 任务 0 记录的根因）
                    if source_key in issues and source_key not in partial_sources:
                        return
                plan = []
                if produced == 0 and not sequential and not self.stopped and approved < target:
                    self.emit("本轮随机页均无全新候选，重新抽下一批页...", "warn")

        def _screen_page(cards, feed, key, label):
            """只筛选仍需详情的可见卡片。在释放站点许可后调用，不将图片带入核查档案。"""
            original = cards
            try:
                if _cancelled() or not config.DEEPSEEK_API_KEY or self._source_recovery.failure(key):
                    return cards
                selected = [c for c in cards if c.get("_screen_card") and card_screen.eligible(c)
                            and _detail_needed(c, key, feed, _price_state(c, budget)[0])
                            and not (self._sync_cache and self._sync_cache.has_recent(key, c))][:card_screen.PAGE_LIMIT]
                if self._sync_cache and selected:
                    rejected = {id(c) for c in selected if self._sync_cache.was_rejected(key, c)}
                    if rejected:
                        self.emit(f"{label} 复用未变的非办公初筛结论 {len(rejected)} 条，跳过详情")
                        selected = [c for c in selected if id(c) not in rejected]
                        cards = [c for c in cards if id(c) not in rejected]
                if not selected or self._screen_paused.get(key, 0) > time.monotonic():
                    return cards
                self.emit(f"{label} 列表截图初筛 {len(selected)} 条，仅检查用途")
                decisions = card_screen.screen_batches(selected, _cancelled)
                if _cancelled() or len(decisions) != len(selected):
                    return cards
                excluded = {id(c) for c, d in zip(selected, decisions) if d == "exclude"}
                if self._sync_cache and excluded:
                    for c in selected:
                        if id(c) in excluded:
                            self._sync_cache.remember_rejection(key, c)
                office = {id(c) for c, d in zip(selected, decisions) if d == "office"}
                if not excluded and not office:
                    # 模型不可用、输出不完整或证据不清时，本站暂缓付费初筛。
                    self._screen_paused[key] = time.monotonic() + 300
                self.emit(f"{label} 列表初筛：明确非办公 {len(excluded)} 条，疑似办公 {len(office)} 条，"
                          f"未确认 {len(selected)-len(excluded)-len(office)} 条。未确认项继续核查")
                # 在同一来源内部保持原顺序，以免改变同楼不同套间的核对顺序。
                return [c for c in cards if id(c) not in excluded]
            except Exception as exc:
                self._screen_paused[key] = time.monotonic() + 300
                self.emit(f"{label} 列表截图初筛未完成（{type(exc).__name__}），保留候选继续核查", "warn")
                return cards
            finally:
                for card in original:
                    card.pop("_screen_card", None)

        def _serial_batches():
            yield from serial_batches(sources, _source_stream, page_sessions, _cancelled,
                                      _activity, _incomplete, recovery=self._source_recovery,
                                      finish_idle=_finish_idle if advance_to else None)

        def _auto_candidate_stream():
            # 队列、跨站去重和互补站点优选始终由唯一派发线程管理。
            batches = (_serial_batches() if n_workers == 1 or len(sources) == 1 else
                       parallel_batches(sources, n_workers, _source_stream, _cancelled, _activity,
                                        _incomplete, browser.close_current, lambda: None,
                                        recovery=self._source_recovery, finish_idle=_finish_idle if advance_to else None))
            with closing(batches):
                for group, ready in batches:
                    if _cancelled():
                        return
                    for key, batch in group.items():
                        label = feed_of(key)[1]
                        if batch is None:
                            if key not in incomplete:
                                progress.list_finished(key)
                                self.emit(f"{label} 搜索结束，退出轮询")
                        elif batch:
                            self.emit(f"{label} 本次待核对 {len(batch)} 条，同来源每批最多 {batch_size} 条")
                    preferred = _prefer_complete_cards(b for b in group.values() if b)
                    for c in admit_cards(group, preferred, batch_size):
                        if _cancelled():
                            return
                        norm = _dispatch_key(c)
                        with suite_ready:
                            # 同栋裸地址的详情可能刚好在核价。只等一次，超时保留候选。
                            bare = (store.listing_key(without_unit(c["address"])), "")
                            if unit_key(_dispatch_address(c)) and bare in pending_buildings:
                                suite_ready.wait_for(lambda: bare not in pending_buildings, timeout=0.4)
                                pending_buildings.discard(bare)
                            if norm in seen_addrs:
                                continue
                        if _cancelled():
                            return
                        if store.has_record_for_address(_dispatch_address(c), c.get("listing_url", ""),
                                                        budget=budget, increment=c):
                            continue
                        with seen_lock:
                            seen_addrs.add(norm)
                            if not unit_key(_dispatch_address(c)):
                                pending_buildings.add(norm)
                        if ready is not None:
                            c = dict(c, _round_ready=ready)
                        yield c

        _JUNK_PRICE = re.compile(r"\b(bill|billion|million|hour|considera|redevelop)\b", re.I)

        def _price_state(cand: dict, budget):
            """价格硬约束三态：('pass', 月租) / ('over', 月租) / ('unknown', None)。

            为什么必须自己算：LoopNet 出租房源的搜索价格过滤是 $/SF/YR 口径
            （pr=0-2000 表示每平方英尺每年 0-2000 美元），不是月租总价。
            一栋 14,000 SF、$6.54/SF/YR 的仓库能通过 LoopNet 过滤，
            实际月租 ≈ $7,631，远超 $2000/月（实测踩坑：4437 Supply Ct, Austin）。
            'unknown' = 价格没抓到 / 抓到的是描述里的金额（"...billion"/"per hour"）/
            $/SF/YR 但面积缺失 → 无法判断是否在预算内。"""
            if not isinstance(cand.get("price"), str):
                return "unknown", None
            price_txt = cand["price"].strip()
            if not price_txt or _JUNK_PRICE.search(price_txt):
                return "unknown", None
            if (cand.get("source") or source).strip().lower() in STRICT_LISTINGS:
                monthly = _main_listing_price(cand)
            else:
                monthly = loopnet.monthly_price(price_txt, cand.get("area", ""))
            if not _valid_monthly(monthly) or cand.get("price_uncertain"):
                return "unknown", None
            if budget[0] <= monthly <= budget[1]:
                return "pass", monthly
            return "over", monthly

        def _suite_no(name: str) -> str:
            """从 "3rd Floor, Ste 302A" 里取套间号 302A。"""
            return unit_key(name).upper()

        def _suite_hint_addr(address: str, suite_no: str) -> str:
            """把套间号拼进楼栋地址："1150 N State St, Chicago, IL" + 302A →
            "1150 N State St Ste 302A, Chicago, IL"（Smarty 可直接验证）。"""
            if not suite_no:
                return ""
            parts = [p.strip() for p in str(address).split(",")]
            head = f"{parts[0]} Ste {suite_no}"
            return head + (", " + ", ".join(parts[1:]) if len(parts) > 1 else "")

        def _unit_conflict(expected: str, standard_address: str) -> bool:
            actual = _suite_no(standard_address)
            return bool(expected and actual and expected.casefold() != actual.casefold())

        suite_unavailable = object()

        def _smarty_verifier(record_id):
            def verify(address, **kwargs):
                if record_id in self._legacy_owners:
                    kwargs["refresh_negative_cache"] = True
                return smarty.verify_address(address, **kwargs)
            return verify

        def _verify_suites(addrs, record_id, shots, evidence, resume, photo_listing, budget):
            """返回已验证地址、无匹配的 None，或通道未完成的独立标志。"""
            for s_addr in addrs or []:
                if self.stopped:
                    return None
                self.emit(f"  验证 {s_addr}")
                r = smarty_retry.verify_address(s_addr, tag=f"r{record_id}", verify=_smarty_verifier(record_id),
                                                stopped=lambda: self.stopped, emit=self.emit)
                evidence.smarty_checks.append(dict(r["smarty_retry"], unit=unit_key(s_addr)))
                shots.append(r.get("screenshot", ""))
                if r["status"] not in ("pass", "fail"):
                    note = f"Smarty 套间验证未完成：{r['message'][:120]}"
                    store.update_record(record_id, conclusion="待重试", notes=note,
                                        step2=f"warn：{note}", screenshots=[s for s in shots if s],
                                        quality=evidence.snapshot(), price_check=recovery.smarty_marker(
                                            r["smarty_retry"], budget, suite=True, resumed=bool(resume),
                                            photo_listing=bool(photo_listing)))
                    self.emit(note, "warn")
                    if r["status"] == "quota":
                        self.stopped = True
                    return suite_unavailable
                if r["status"] == "pass":
                    returned = r.get("standard_address") or ""
                    if returned and not standard_matches(s_addr, returned):
                        self.emit("  返回的标准房号与挂牌套间不一致，忽略该验证结果", "warn")
                        continue
                    self.emit(f"  ✓ Suite 地址双绿通过：{s_addr}", "pass")
                    return returned or s_addr
                self.emit(f"  ✗ {r['message'][:60]}")
            return None

        def _retry_candidates():
            for item in retry_items:
                ticket = item["_retry_ticket"]
                row = ticket.row
                context = (item["city"], item["state"], (item["price_min"], item["price_max"]))
                progress.update(row["source"], listing="批量重试" if p.get("_retry_items") else "单条重试",
                                add={"candidates": 1})
                # 续查已保存报价的断点无需读取详情，不因同站其他挂牌的 403 停滞。
                yield dict(address=row["address"], source=row["source"], listing_url=row["listing_url"],
                           _queued=ticket, _retry_context=context, detail_loaded=bool(ticket.resume))

        if retry_items is not None:
            if p.get("_retry_items"):
                self.emit(f"批量重试 {target} 条，按各自原挂牌、城市和预算核查")
            else:
                self.emit(f"重试记录 #{retry_items[0]['_retry_ticket'].row['id']}，仅核查所选挂牌")
            candidate_stream = _retry_candidates()
        elif manual_urls:
            self.emit(f"检测到 {len(manual_urls)} 条手动房源链接，跳过自动搜索（反爬兜底模式）...")
            progress.update(source, listing="手动读取中")
            r1 = _manual_candidates(manual_urls, source, fetch_detail=lambda url, **opts:
                                    self._source_detail(source, url, **opts))
            progress.update(source, listing="手动链接" if r1["candidates"] else "未解析",
                            add={"candidates": len(r1["candidates"])})
            self.emit(f"步骤1结果：{r1['message']}", "pass" if r1["status"] == "pass" else "warn")
            if r1.get("failed_count") or r1.get("blocked"):
                _incomplete(source, r1["message"], bool(r1.get("blocked")))
            if r1["screenshot"]:
                self._push({"__screenshot__": {"step": "step1", "path": r1["screenshot"]}})
            if not r1["candidates"]:
                self.emit("手动链接未解析出候选，任务结束", "warn")
                return
            for card in r1["candidates"]:
                observations.observe(card, card.get("source") or source)
            candidate_stream = iter(r1["candidates"])
        else:
            candidate_stream = _auto_candidate_stream()
        if retry_items is None and "commercialsearch" in sources:
            if not manual_urls:
                page_sessions.callback(candidate_stream.close)
            candidate_stream = _filter_search_duplicates(candidate_stream, city, source, budget)

        retry_decisions = {}

        def _process_one(cand, wid: int):
            """单个候选的全流程核查（工人池里每个工人独立调用）。

            原主循环体平移而来：loop 层的 continue → return（结束本条），
            break → return（结束工人循环）。所有局部变量都是每条候选独立的。
            """
            nonlocal approved
            _t0 = time.time()
            city, state, budget = cand.pop("_retry_context", default_context)
            city = cand.get("_origin_city", city)
            price_min, price_max = budget

            def _lap(label: str) -> None:
                """分段计时：只写日志、不改任何判定，用来定位真实瓶颈。"""
                self.emit(f"  ⏱ 累计 {time.time() - _t0:5.1f}s ｜ {label}")

            # 多源模式：每条候选带着自己的源标记，详情页补抓/记录归属/交叉查询
            # 都要用候选对应的源（而不是任务默认源）
            c_source = (cand.get("source") or source).strip().lower()
            cand["source"] = c_source
            c_feed, c_label, _d = feed_of(c_source)
            strict_listing = c_source in STRICT_LISTINGS
            # 清洗重复片段（"537 Long Point Road Road" / "413 & 415 415 E Remington st"）：
            # 脏地址会把 Google 地理编码带偏到别的城市（实测被编到洛杉矶）
            round_ready = cand.pop("_round_ready", None)
            raw_addr = cand["address"]
            addr = clean_address(raw_addr)
            if not addr or ((c_source in BACKUP_LISTINGS or (not manual_urls and CITY_STATE_ZIP.search(addr)))
                            and not matches_location(addr, city, state)):
                self.emit(f"{c_label} 挂牌不在指定城市或城市不明，跳过 {addr}", "warn")
                return
            if addr != raw_addr:
                self.emit(f"—— 候选地址：{addr}（原文 {raw_addr}，已去重复）")
                cand["address"] = addr
            else:
                self.emit(f"—— 候选地址：{addr}")

            # 前端工人面板：这个工人当前在核查哪条地址 + 已开工条数
            self._wstat(wid)["addr"] = addr
            self._wstat(wid)["started_at"] = time.time()
            if not cand.get("_processed_started"):
                with self._stats_lock:
                    self.processed += 1
                progress.update(c_source, add={"processed": 1})
                cand["_processed_started"] = True

            # 查重前置：与收录表比对
            ticket = cand.get("_queued")
            legacy_full = (isinstance(ticket, recovery.Ticket)
                           and ticket.mode == record_retry.LEGACY_FULL_REVIEW)
            if store.is_known_address(store.retry_address(ticket.row) if isinstance(ticket, recovery.Ticket) else addr):
                if not legacy_full and isinstance(ticket, recovery.Ticket) and store.archive_known_retries(
                        expected_record=ticket.row, cancelled=_cancelled):
                    self.emit(f"已收录，已从重试队列归档 → {addr}")
                    return
                self.emit(f"命中收录表（已收录过），跳过 → {addr}", "warn")
                return

            cross_lookup.sanitize_contact(cand)
            evidence = Evidence(cand)
            previous = cand.get("_previous_address", "")
            queued = cand.pop("_queued", None)
            if queued and not isinstance(queued, recovery.Ticket):
                return
            identity_address = _dispatch_address(cand) if "_priority" in cand else addr
            increment = cand if not manual_urls and not queued and "_priority" in cand else None
            if not queued and store.has_record_for_address(identity_address, cand.get("listing_url", ""),
                                            budget=budget, previous_address=previous, increment=increment):
                self.emit(f"库内已有该地址/该链接的核查记录（不重复核查）→ {addr}", "warn")
                return

            # 失败档案前置：此前失败过的地址快速跳过（不耗 Smarty 额度/流程时间）。
            # 精确级（含 Suite）命中任何候选都跳过；楼栋级只跳过"无房号"候选，
            # 带 Ste/Suite 的新候选不受楼栋失败牵连（区分楼和房，不杀错）
            failed_hit, f_reason = store.is_failed_address(identity_address)
            if failed_hit and not legacy_full:
                self.emit(f"命中失败档案（{f_reason[:60]}），快速跳过 → {addr}", "warn")
                return

            if queued:
                if round_ready is not None:
                    while not round_ready.wait(0.2):
                        if _cancelled():
                            return
                if _cancelled():
                    return
                old, resume = queued.row, queued.resume
                decision = {} if queued.explicit else None
                if not store.claim_recovery(old, self._attempted_ids, budget,
                                            explicit=queued.explicit, cancelled=_cancelled, resume=resume,
                                            decision=decision, mode=queued.mode, attempt_id=queued.attempt_id):
                    reason = (decision or {}).get("reason") or "记录已变化或暂不满足重试条件，本次未执行"
                    self.emit(f"#{old['id']} {reason} → {addr}", "warn")
                    return
                record_id = old["id"]
                if decision is not None:
                    retry_decisions[record_id] = decision
                    if decision["target"]:
                        self.emit(f"#{record_id} 与不通过记录 #{decision['target']['id']} 同套间，手动重试通过后再合并 → {addr}")
                self.current_record = inflight[wid] = self._wid_tls.record_id = record_id
                if resume:
                    self.emit("从核查断点续查，复用已核实的报价和房源原图")
                    card, saved, photos = recovery.restore(old)
                    saved_shots = old["screenshots"]
                    if resume.get("refresh_photos") and not high_confidence_photo(old):
                        photos, saved_shots = self._retry_photo_evidence(old, photos, budget=budget)
                        if self.stopped:
                            return
                    if resume.get("skip_smarty"):
                        # 即使续查过程中又被终止，后续仍能复用已完成的步骤。
                        resume = dict(resume, screenshots=saved_shots,
                                      image_settings={k: old["quality"][k] for k in ("street_export", "archived_shots")
                                                      if k in old["quality"]})
                    return _verify_remaining(wid, record_id, addr, card, saved, {}, photos,
                                             card["listing_url"] if resume["photo_listing"] else "",
                                             card["shared_gallery"], _lap, budget, resume)
                if "_preloaded_detail" not in cand:
                    self.emit("重新读取原挂牌详情")
                store.update_record(record_id, price="", area="", notes="", step1=f"warn：{c_label} 重新补证")

            # 价格粗判：卡片上的面积常是「整栋/整层可租面积」，直接按它折算会把
            # 预算内的小套间误杀（实测 1150 N State：整层 1,440 SF × $30 = $3,600，
            # 但 Ste 302A 336 SF × $28 ≈ $784 完全在预算内）。
            # 因此只要粗判不通过，就必须进详情页看「套间表」再定。
            pstate, pmonthly = _price_state(cand, budget)
            # 是否值得开详情页（每条 3-8s，是前半程最大耗时）：
            #   * 卡片写 Undisclosed/价格面议 → 也必须开页：详情页常有套间表
            #     （面积+单价）、经纪人电话，卡片那句话不代表详情页没数字
            #   * 卡片完全没显示价格 → 仍开页（有一部分能在详情页补到真实价格）
            #   * 严格核价的来源同时尝试从详情页补全公开的经纪人信息。
            undisclosed = bool(cand.get("undisclosed"))
            # 该数据源以详情页为唯一价格口径（Crexi）：卡片价不参与淘汰，一律进详情页看套间表
            detail_prices = bool(getattr(c_feed, "DETAIL_IS_PRICE_SOURCE", False))
            # Crexi 列表月租可能与详情的面积或单价矛盾。有完整联系方式也要核价。
            has_api_price = any(_valid_monthly(s.get("monthly"))
                                for s in (cand.get("spaces") or []))
            need_detail = _detail_needed(cand, c_source, c_feed, pstate)

            card_price = "" if c_source in BACKUP_LISTINGS and cand.get("price_uncertain") else cand.get("price", "")
            initial_quality = evidence.snapshot()
            if identity_address != addr:
                initial_quality["unit"] = unit_key(identity_address)
            initial_quality["retry_context"] = {"search_scope": dict(
                city=city, state=state, source=c_source,
                listing_url=cand.get("listing_url", ""), address=addr)}
            record_id = queued.row["id"] if queued else store.insert_record({
                "address": addr, "price": card_price, "quality": initial_quality,
                "agent": cand.get("agent", ""), "phone": cand.get("phone", ""),
                "email": cand.get("email", ""), "area": cand.get("area", ""),
                "listing_url": cand.get("listing_url", ""),
                "step1": (f"pass：{c_label} 采集（价格 {card_price or '未知'}"
                          + (f"，可容纳 {cand['area_ppl']} PPL" if cand.get("area_ppl") else "")
                          + "）"),
                "source": c_source,  # 记录归属哪条线（多源时按候选实际来源）
                "screenshots": [],  # SOP：搜索页截图不入档
            }, budget=budget, previous_address=previous, attempted_ids=self._attempted_ids, increment=increment)
            if not record_id:
                # 并发兜底：另一个工人刚好在同一地址/同一 URL 上完成插入。
                # insert_record 在锁内复查过，返回 0 表示已有记录，本条直接退出。
                self.emit(f"库内已有该地址/该链接的核查记录（并发去重）→ {addr}", "warn")
                return
            self.current_record = record_id
            inflight[wid] = record_id
            self._wid_tls.record_id = record_id
            self._record_evidence(record_id)
            shots = []
            spaces: list = list(cand.get("spaces") or [])
            info: dict = {}
            rejected_detail = False

            # SOP：价格/中介姓名/联系方式/面积都是硬性字段——搜索卡片缺哪个就去详情页补抓
            if self.stopped:
                return
            if cand.get("listing_url") and need_detail:
                self.current_step = "补抓详情页"
                if "_preloaded_detail" in cand:
                    elapsed = cand.pop("_detail_elapsed", None)
                    timing = f"（本次预读耗时 {elapsed:.1f} 秒）" if elapsed is not None else ""
                    self.emit(f"核对已预读的挂牌详情{timing}")
                else:
                    self.emit("补抓详情页（价格/经纪人/面积/套间表）...")
                progress.update(c_source, add={"reading": 1})
                try:
                    info = cand.pop("_preloaded_detail", None)
                    if info is None:
                        info = self._source_detail(c_source, cand["listing_url"], _revision=cand.get("_revision"))
                except ReadDeadlineExceeded as exc:
                    info = {"status": "fail", "unverified_address": True, "retryable": False,
                            "message": str(exc)}
                    self.emit(f"详情补抓未完成：{exc}", "warn")
                except Exception:
                    progress.update(c_source, detail="读取异常", issue="详情页读取异常", add={"reading": -1})
                    raise
                if (queued and queued.mode == "technical" and not (info.get("address") or "").strip()
                        and not any(info.get(k) for k in ("blocked", "gone", "not_found", "unverified_address",
                                                         "detail_error", "message"))
                        and info.get("status") != "fail" and info.get("http_status") in (None, 200)):
                    info = dict(info, unverified_address=True, retryable=True, detail_error="地址解析失败")
                progress.detail_result(c_source, info)
                # 详情失效不能靠卡片放行。临时故障下仅保留独立的 Crexi API 套间证据。
                unavailable = (info.get("blocked") or info.get("status") == "fail"
                               or (queued and queued.mode == "technical" and not (info.get("address") or "").strip())
                               or info.get("unverified_address") or (
                                       c_source in BACKUP_LISTINGS and not info.get("address")
                                       and not info.get("gone") and not info.get("price")
                                       and not info.get("spaces") and not info.get("price_uncertain")))
                missing = info.get("not_found") or info.get("gone")
                if missing or unavailable:
                    if missing or not (c_source == "crexi" and has_api_price):
                        note = "详情页已失效，本轮跳过" if missing else f"{detail_issue(info)}，待重试"
                        status = "不通过" if missing else "待重试"
                        if not missing:
                            with self._stats_lock:
                                detail_failures.add((city, c_source))
                                incomplete[f"detail:{c_source}"] = f"{c_label} 有详情页访问或地址核验未完成，待重试"
                        store.update_record(record_id, conclusion=status, step1=f"warn：{c_label} {note}",
                                            price="", notes=note)
                        self.emit(f"  {note}", "warn")
                        return
                    rejected_detail = True
                    info = {}
                det_addr = (info.get("address") or "").strip()
                card_unit, det_unit = _suite_no(identity_address) or _suite_no(addr), _suite_no(det_addr)
                retry_same_building = same_building(addr, det_addr)
                if queued and not CITY_STATE_ZIP.search(addr):
                    # 搜索范围仅用于重读原链接；实际城市州必须来自详情页且与范围相符。
                    location = CITY_STATE_ZIP.search(det_addr)
                    retry_same_building = bool(
                        record_retry.location_context(queued.row) and location
                        and matches_location(det_addr, city, state)
                        and same_building(f"{addr}, {location[1]}, {location[2]}", det_addr))
                if queued and (not det_addr or not retry_same_building):
                    note = "重试未能确认同楼挂牌"
                    store.update_record(record_id, conclusion="不通过", notes=note,
                                        quality=evidence.snapshot(), price_check={"budget": budget, "monthly": []})
                    return
                if (cand.get("_ai_rescued") and not same_building(addr, det_addr)
                        or not manual_urls and CITY_STATE_ZIP.search(det_addr) and not matches_location(det_addr, city, state)
                        or _different_building(addr, det_addr) or (
                        card_unit and det_unit and card_unit.casefold() != det_unit.casefold()
                )):
                    self.emit("  详情页地址缺失或与列表不一致，忽略该页数据", "warn")
                    progress.update(c_source, detail="未核实", issue="详情页地址与挂牌不一致")
                    rejected_detail = True
                    info = {}
                if rejected_detail and not strict_listing:
                    note = "详情页与挂牌地址或套间冲突，本轮不通过"
                    evidence.conflicts.append(note)
                    store.update_record(record_id, conclusion="不通过", notes=note, price="",
                                        quality=evidence.snapshot(), price_check={"budget": budget, "monthly": []})
                    return
                if rejected_detail and c_source in BACKUP_LISTINGS:
                    note = "详情页已失效或地址无法核对，本轮跳过"
                    store.update_record(record_id, conclusion="不通过", step1=f"warn：{c_label} {note}",
                                        price="", notes=note)
                    return
                detail_spaces = info.get("spaces") or []
                for field in ("building_sf", "use_type", "available_date", "contact_form", "contact_hidden", "shared_gallery",
                              "inquiry_button", "contact_action", "spaces_total", "spaces_incomplete"):
                    if info.get(field) or (field in info and field not in cand):
                        cand[field] = info[field]
                evidence.quote_warnings.extend(info.get("terms_warnings") or [])
                if info.get("term_conflicts") and not detail_spaces:
                    cand["term_conflicts"] = info["term_conflicts"]
                    spaces = [dict(s, term_conflicts=info["term_conflicts"]) for s in spaces]
                if c_source == "crexi":
                    spaces = _merge_crexi_spaces(spaces, detail_spaces, evidence.quote_warnings)
                else:
                    spaces = detail_spaces or spaces
                cross_lookup.sanitize_contact(info)
                evidence.merge_detail(info)
                evidence.detail_price = info.get("raw_price") or info.get("price") or ""
                if strict_listing:
                    if not has_api_price:
                        _merge_listing_terms(cand, info)
                else:
                    # 详情页的单价只能使用同页面积。若卡片已给出区间，
                    # 只有明确的套间明细能消除歧义，不能用页面摘出的单价替换。
                    same_rate = info.get("price") == cand.get("price") and not cand.get("price_uncertain")
                    if info.get("price") and (same_rate or not cand.get("price") or pstate != "unknown"):
                        if info["price"] != cand.get("price") or info.get("area"):
                            cand.update(price=info["price"], area=info.get("area") or "",
                                        price_uncertain=bool(info.get("price_uncertain")))
                    elif not cand.get("price") and info.get("area"):
                        cand["area"] = info["area"]
                if info.get("price") and cand.get("price") == info["price"] and info.get("raw_price"):
                    cand["raw_price"] = info["raw_price"]
                elif cand.get("price") != evidence.card_price:
                    cand.pop("raw_price", None)
                # 卡片地址缺城市/州/邮编时（OfficeSpace 卡片一律没有），用详情页完整地址
                det_addr = (info.get("address") or "").strip()
                if _detail_addr_better(addr, det_addr) and not (card_unit and not det_unit):
                    addr = clean_address(det_addr)
                    cand["address"] = addr
                    store.update_record(record_id, address=addr)
                    self.emit(f"  采用详情页完整地址：{addr}")
                if any(info.get(k) for k in ("agent", "phone", "email", "price", "area")):
                    store.update_record(record_id, agent=cand.get("agent", ""),
                                        phone=cand.get("phone", ""),
                                        email=cand.get("email", ""),
                                        price=cand.get("price", ""),
                                        area=cand.get("area", ""))
                    area_txt = str(cand.get("area") or "未知")
                    if area_txt.isdigit():
                        area_txt += " SF"  # 人数写法（"20 PPL"）后面不再加 SF
                    self.emit(f"  价格：{cand.get('price') or '未知'} | 中介：{cand.get('agent') or '未知'}"
                              f" | 电话：{cand.get('phone') or '未知'} | 邮箱：{cand.get('email') or '未知'}"
                              f" | 面积：{area_txt}")
                else:
                    self.emit("  详情页未解析到价格/经纪人信息，字段留空（自动流程继续）", "warn")
                if spaces:
                    self.emit("  解析到可租套间：" + "、".join(
                        f"{s['name']} {s['size'] + ' SF' if str(s['size']).isdigit() else s['size']}".strip()
                        for s in spaces[:6])
                              + f"（共 {len(spaces)} 个）")

            with browser.read_scope(lambda phase: self.emit(f"套间详情补抓：{phase}")):
                spaces = campus.resolve_spaces(cand, info, spaces, self._loopnet_detail)
            evidence.unit = evidence.unit or unit_key(addr)
            fetch_detail = None
            if (not (need_detail or rejected_detail or cand.get("detail_loaded"))
                    and not _card_excluded_use(cand)
                    and c_source != "loopnet" and cand.get("listing_url")):
                def fetch_detail():
                    return self._source_detail(c_source, cand["listing_url"], _revision=cand.get("_revision"))
            spaces = supplement_terms(cand, spaces, evidence, observations, record_id, detail=info,
                                      fetch_detail=fetch_detail, stopped=_cancelled, emit=self.emit,
                                      round_ready=round_ready)
            if self.stopped:
                return
            if not spaces:
                evidence.assess()

            def reject_price(note, monthly=(), **fields):
                # 未核实价格和确认超预算同属不通过，仍保留各自原因及报价。
                check = {"budget": budget, "monthly": list(monthly)}
                if not monthly:
                    fields.setdefault("step1", f"warn：{c_label} {note}")
                store.update_record(record_id, conclusion="不通过", notes=note,
                                    quality=evidence.snapshot(), price_check=check, **fields)

            def review_use(excluded, unavailable=False):
                note = "办公用途或可租套间范围未核实"
                if excluded:
                    note = "已租或不再可租，已排除" if unavailable else "明确为非独立办公用途，已排除"
                store.update_record(record_id, conclusion="不通过",
                                    step1=f"warn：{c_label} {note}", notes=note, quality=evidence.snapshot(),
                                    price_check=None if excluded else {"budget": budget, "monthly": []})
                self.emit(f"  {note}", "warn")

            alternatives = []
            if cand.get("is_campus") and not spaces:
                reject_price("多楼栋挂牌未取得分栋套间表，本轮不通过", price="")
                return
            # 有套间时按套间月租判断，选择预算内面积最大的套间。
            # 严格核价的来源只采用当前挂牌报价，同楼的另一条挂牌可能属于其他套间。
            # 其他网站的同栋挂牌不能替代本次租约。只在确定房号后比对报价。
            if spaces:
                # 带明确房号的挂牌只能采用该房号的报价，不能按面积选中同楼另一间。
                listed_unit = _suite_no(identity_address) or _suite_no(addr) or _suite_no(info.get("address"))
                if listed_unit:
                    spaces = [s for s in spaces if
                              (space_unit(s) or str(s.get("name") or "").strip()).casefold()
                              == listed_unit.casefold()]
                    if not spaces:
                        note = f"未能核对挂牌房号 {listed_unit} 与套间报价，本轮跳过"
                        if cand.get("spaces_incomplete"):
                            reject_price(note, price="")
                        else:
                            store.update_record(record_id, conclusion="不通过", notes=note,
                                                step1=f"warn：{c_label} {note}", price="", quality=evidence.snapshot())
                        self.emit(f"  {note}", "warn")
                        return
                if len(spaces) == 1 and not spaces[0].get("building_unverified"):
                    evidence.assess(spaces[0])
                priced = []
                excluded = pending_use = unavailable_count = 0
                contradictions = []
                unresolved = 0
                for space in spaces:
                    if listed_unit and space.get("building_address") and not same_building(addr, space["building_address"]):
                        space = dict(space, building_unverified=True)
                    terms = assess_terms(cand, space)
                    evidence.record_space(space, terms)
                    if space.get("building_unverified"):
                        unresolved += 1
                        continue
                    if terms["availability"] == "unavailable":
                        unavailable_count += 1
                        excluded += 1
                        continue
                    if terms["office_status"] == "exclude":
                        excluded += 1
                        continue
                    if terms["office_status"] == "review":
                        pending_use += 1
                    contradictions.extend(terms["conflicts"])
                    if _valid_monthly(space.get("monthly")) and terms["base_monthly"]:
                        payable = max(terms.get("known_monthly") or 0,
                                      terms.get("quoted_total_monthly") or 0, terms["base_monthly"])
                        priced.append(dict(space, monthly=terms["base_monthly"], payable_monthly=payable,
                                           _office_label_clear=terms["office_status"] == "office"))
                if excluded == len(spaces):
                    review_use(not cand.get("spaces_incomplete"), bool(unavailable_count))
                    return
                in_budget = [s for s in priced if price_min <= s["payable_monthly"] <= price_max]
                fitted = []
                for s in in_budget:
                    size = str(s.get("size") or "").strip()
                    if re.fullmatch(r"(?:\d{1,3}(?:,\d{3})+|\d+)", size):
                        size = size.replace(",", "")
                        if int(size) > 0:
                            fitted.append((s["monthly"], dict(s, size=size)))
                if not fitted and in_budget:
                    note = "预算内套间缺少有效面积，无法选择套间，本轮不通过"
                    reject_price(note)
                    self.emit(f"  {note}", "warn")
                    return
                if not fitted:
                    if unresolved:
                        evidence.conflicts.extend(dict.fromkeys(contradictions))
                        reject_price(f"{unresolved} 个套间无法确认所属楼栋，本轮不通过", price="")
                        return
                    if contradictions:
                        evidence.conflicts.extend(dict.fromkeys(contradictions))
                        reject_price("；".join(evidence.conflicts) + "，本轮不通过", price="")
                        return
                    if pending_use or cand.get("spaces_incomplete"):
                        review_use(False)
                        return
                    suspect = next((s for s in spaces if s.get("suspected_total")
                                    and not _valid_monthly(s.get("monthly"))), None)
                    if suspect or (not priced and any(s.get("price_uncertain") for s in spaces)):
                        note = (f"套间单价异常（{suspect.get('rate') or '计价单位不明'}），无可靠总月租，本轮跳过"
                                if suspect else "套间报价单位、范围或面积无法核实，本轮跳过")
                        if not suspect and c_source == "cbre":
                            note = cbre.suite_quote_issue(spaces, info.get("raw_price")) + "，本轮跳过"
                        reject_price(note, step1=f"warn：{c_label} {note}", price="")
                        self.emit(f"  {note}", "warn")
                        return
                    if not priced:
                        # 区分「数据缺失」和「换算失败」：全部套间都没单价 = 数据源不报价，
                        # 文案要直接说"需询价"，别写成"无法换算"让人以为解析出问题
                        sizes = sorted(int(s["size"]) for s in spaces
                                       if str(s.get("size") or "").isdigit())
                        if not any(s.get("rate") for s in spaces) and sizes:
                            note = (f"全部 {len(spaces)} 个套间均未报价"
                                    f"（{sizes[0]:,}–{sizes[-1]:,} SF），本轮不通过")
                            reject_price(note)
                            self.emit(f"  {note}", "warn")
                            return
                        note = "套间无有效报价或无法换算成月租，本轮不通过"
                        reject_price(note)
                        self.emit(f"  {note}", "warn")
                        return
                    cheapest = min(priced, key=lambda s: s["payable_monthly"])
                    note = (f"已报价套间均不在预算内：最低月租为 {cheapest['name']} "
                            f"约 ${cheapest['payable_monthly']:,.2f}/月（要求 ${price_min}–${price_max}/月，含已披露费用）")
                    complete = len(priced) + excluded == len(spaces)
                    if not complete:
                        note += "，其余套间报价不完整，本轮不通过"
                    reject_price(note, [s["payable_monthly"] for s in priced] if complete else [])
                    self.emit(f"  {note}", "warn")
                    return
                # 预算内取「面积最大」的那间（同样合规，空间更实用）
                fitted.sort(key=lambda x: (x[1].get("_office_label_clear", False),
                                            int(x[1]["size"])), reverse=True)
                monthly, sp = fitted[0]
                from .listing_quality import selected_range_building
                selected_street = selected_range_building(addr, sp)
                if (c_source == "cbre" and not listed_unit and not selected_street
                        and not cand.get("is_campus") and not cand.get("suite_no")
                        and not cand.get("spaces_incomplete") and not evidence.unit
                        and space_unit(sp) and confirmed_building(sp, addr)
                        and listing_parts(addr) and not re.match(r"^\d+[-–]\d+", addr)):
                    # 保存选房号前的同一挂牌。每个备选从独立证据起步，不能沿用首选的报价或联系人补录。
                    from copy import deepcopy
                    baseline = deepcopy(evidence) if len(fitted) > 1 else None
                    alternatives = [(baseline, other) for _, other in fitted[1:]
                                    if space_unit(other) and confirmed_building(other, addr)
                                    and sum(space_unit(s) == space_unit(other) for s in spaces) == 1]
                if selected_street:
                    if (store.is_known_address(selected_street)
                            or (not legacy_full and store.is_failed_address(selected_street)[0])
                            or store.has_record_for_address(selected_street, exclude_id=record_id)):
                        reject_price("所选具体门牌已有记录或已收录，需核对重复挂牌", price="")
                        return
                    addr = cand["address"] = selected_street
                    cand["shared_gallery"] = True
                    store.update_record(record_id, address=addr)
                    self.emit(f"  套间原文确认区间内门牌：{addr}")
                street = sp.get("building_address")
                if cand.get("is_campus") and street:
                    cand["building_source"] = sp.get("building_source") or cand.get("listing_url")
                    if not same_building(addr, street):
                        if (not manual_urls and not matches_location(street, city, state)
                                or store.is_known_address(street)
                                or (not legacy_full and store.is_failed_address(street)[0])
                                or store.has_record_for_address(street, exclude_id=record_id)):
                            reject_price("分栋地址不在目标地区或已存在核查记录，本轮不通过", price="")
                            return
                        addr = cand["address"] = clean_address(street)
                        store.update_record(record_id, address=addr)
                        self.emit(f"  分栋表确认套间 {sp['name']} 位于 {addr}")
                evidence.assess(sp)
                if not evidence.terms.get("base_monthly"):
                    reject_price("套间月租与原始报价无法相互核实，本轮不通过")
                    return
                # 单价可能未披露（套间只有 Total Monthly Rent）→ 价格字段写总价，避免留空
                total = f"${monthly:,.2f}".removesuffix(".00")
                rate_txt = sp.get("rate") or f"{total}/月（总价）"
                calc = f"{sp['size']} SF，月租 {total}"
                cand["price"], cand["area"] = rate_txt, sp["size"]
                cand["suite_name"] = sp["name"]
                cand["suite_no"] = listed_unit or evidence.unit.upper()
                store.update_record(
                    record_id, price=f"{rate_txt}（{sp['name']} {sp['size']} SF）",
                    area=sp["size"],
                    step1=f"pass：{c_label} {sp['name']}，{calc}",
                    notes=f"采用套间 {sp['name']}：{calc}")
                self.emit(f"  套间 {sp['name']}：{calc}"
                          f" → 在 ${price_min}-${price_max}/月 内", "pass")
            else:
                if evidence.terms["availability"] == "unavailable":
                    review_use(True, unavailable=True)
                    return
                use = evidence.terms["office_status"]
                if use == "exclude":
                    review_use(True)
                    return
                if evidence.terms["conflicts"]:
                    evidence.conflicts.extend(evidence.terms["conflicts"])
                    reject_price("；".join(evidence.conflicts) + "，本轮不通过", price="")
                    return
                if cand.get("spaces_incomplete"):
                    review_use(False)
                    return
                pstate, pmonthly = _price_state(cand, budget)
                if pstate == "over" and not evidence.terms.get("base_monthly"):
                    reject_price("报价存在歧义，不能确认超预算，本轮不通过")
                    return
                if pstate == "over":
                    src_note = "未取得可用套间明细，按挂牌报价计算"
                    note = (f"价格超区间：{cand.get('price') or '未知'} ≈ ${pmonthly:,.0f}/月，"
                            f"要求 ${price_min}-${price_max}/月（{src_note}）")
                    reject_price(note, [pmonthly])
                    self.emit(f"  {note} → 淘汰该房源", "warn")
                    return
                if pstate == "unknown":
                    # 详情合并可能清掉无法直接核价的卡片价。仅用原始证据解释原因，不据此放行。
                    card = dict(cand, raw_price=evidence.raw_card or cand.get("raw_price"))
                    note = quote_review_reason(card, info, undisclosed)
                    reject_price(note, price="" if strict_listing else cand.get("price", ""))
                    self.emit(f"  {note}", "warn")
                    return

            if not evidence.terms.get("base_monthly") or not evidence.terms.get("area_sf"):
                reject_price("月租或对应面积缺少可核实依据，本轮不通过")
                return
            payable = max(evidence.terms.get("known_monthly") or 0,
                          evidence.terms.get("quoted_total_monthly") or 0,
                          evidence.terms.get("base_monthly") or 0)
            if payable > price_max:
                known = payable
                reject_price(f"计入已披露附加费用后月费 {known:,.2f} 美元超过预算 {price_max:,.2f} 美元", [known])
                return
            if evidence.unit:
                if "_priority" in cand and not unit_key(identity_address):
                    resolved = _suite_hint_addr(addr, evidence.unit)
                    if same_building(resolved, identity_address) and unit_key(resolved):
                        with suite_ready:
                            seen_addrs.add(_dispatch_key({"address": resolved}))
                            pending_buildings.discard((store.listing_key(identity_address), ""))
                            suite_ready.notify_all()
                # 提前并行抓详情，同轮卡片尚未收齐时不能跳过跨站冲突检查。
                if round_ready is not None and not round_ready.is_set():
                    self.emit("已取得套间报价，等待同轮其他来源核价")
                    while not round_ready.wait(0.2):
                        if _cancelled():
                            return
                    if _cancelled():
                        return
                qualified = addr if _suite_no(addr) else _suite_hint_addr(addr, evidence.unit)
                evidence.compare(observations.matches(qualified, c_source))
                evidence.compare(store.matching_listing_records(qualified, c_source, exclude_id=record_id))
                if evidence.conflicts:
                    reject_price("；".join(evidence.conflicts) + "，本轮不通过")
                    return
            evidence.prepare_contact(info)
            store.update_record(record_id, quality=evidence.snapshot(), agent=cand.get("agent", ""),
                                phone=cand.get("phone", ""), email=cand.get("email", ""))

            # 步骤1.5 办公房源预筛（SOP 补充：明显非办公房源直接不用，360 全景图优先）
            if self.stopped:
                return
            photos = []
            photo_summary_seen = False

            def observe_photo(event):
                nonlocal photo_summary_seen
                if event.get("stage", "").startswith("photo_"):
                    photo_summary_seen |= event.get("stage") == "photo_summary"
                    self.collection_monitor.observe_request(event)

            photo_listing = "" if rejected_detail else cand.get("listing_url", "")
            shared_gallery = bool(cand.get("shared_gallery") or cand.get("is_campus")
                                  or info.get("shared_gallery") or info.get("is_campus"))
            cand["shared_gallery"] = shared_gallery
            if photo_listing:
                # 先将核对后的单图绑定到记录，后续请求超时、取消也可保留证据。
                photos = _saved_card_photos(cand, c_source, addr, record_id, self.emit)
                card_paths = tuple(photos)
                if photos:
                    store.update_record(record_id, screenshots=photos)
                    self._record_evidence(record_id)
                # 详情页已经拿到图片 URL → 直接下，不再开一次同样的详情页（省 ~10s/条）
                photo_urls = info.get("photo_urls") or cand.get("photo_urls") or []
                if photo_urls:
                    self.emit(f"下载房源照片（复用详情页图片 {len(photo_urls)} 张，免二次开页）...")
                    with request_log.context(task_id=self.task_id, source=c_source, record_id=record_id,
                                             observer=observe_photo):
                        photos = streetview.download_photo_urls(
                            photo_urls, tag=f"r{record_id}", referer=cand["listing_url"],
                            allow_rendered=not shared_gallery,
                            **({"existing": card_paths} if card_paths else {})) or list(card_paths)
                if (not self.stopped and not photos and not photo_urls and "photo_urls" not in info
                        and not cand.get("detail_loaded") and c_source not in ("loopnet", "cbre")):
                    self.current_step = "下载房源照片 + AI 预筛"
                    self.emit("下载房源照片并做办公适用性 AI 预筛...")
                    with request_log.context(task_id=self.task_id, source=c_source, record_id=record_id,
                                             observer=observe_photo):
                        photos = read_with_recovery(
                            lambda: streetview.grab_listing_photos(
                                photo_listing, tag=f"r{record_id}", address=addr,
                                fetch_detail=lambda url: self._optional_source_read(
                                    c_source, lambda: c_feed.fetch_broker_info(url),
                                    cache_key=detail_key(url, cand.get("_revision")))))
                if not photo_summary_seen:
                    event = request_log.record_event(
                        stage="photo_summary", source=c_source, task_id=self.task_id,
                        record_id=record_id, url=photo_listing,
                        outcome="success" if photos else "failure",
                        error_kind="" if photos else "no_urls" if not photo_urls else "download_failed",
                        extracted_count=len(photo_urls), request_count=0,
                        card_count=len(card_paths), missing_count=max(0, MIN_APPROVAL_PHOTOS-len(photos)),
                        saved_count=len(photos), valid_count=len(photos))
                    self.collection_monitor.observe_request(event)
                if photos:
                    # 获取后立刻保存，终止、预筛失败和地址核查失败均保留原图。
                    store.update_record(record_id, screenshots=photos[:3])
                    self._record_evidence(record_id)
                    if self.stopped:
                        return
                    self.emit(f"  已保存 {len(photos)} 张房源照片，其中列表主图 {sum(p in card_paths for p in photos)} 张")
                    shots.extend(photos[:3])  # 房源图入档（记录页展示用）
                    try:
                        self.current_step = f"工人{wid} 办公用途预筛"
                        office = deepseek_client.check_office_photos(photos)
                        if self.stopped:
                            return
                        oc = office.get("conclusion", "uncertain")
                        if oc == "office" and not shared_gallery:
                            evidence.terms["office_visual_verified"] = True
                        if shared_gallery and oc == "not_office":
                            self.emit("  共用图库无法确认商户所属楼栋，保留候选并用目标门牌街景核实", "warn")
                            oc = "uncertain"
                        if oc == "not_office":
                            note = f"AI 预筛：非办公房源（{office.get('reason', '')}），直接淘汰"
                            store.update_record(record_id, conclusion="不通过", notes=note)
                            store.add_failed_address(addr, "预筛", note, building=False)
                            self.emit(f"  {note}", "warn")
                            return
                        self.emit(f"  AI 预筛：{oc}（置信度 {office.get('confidence', '?')}）"
                                  f" {office.get('reason', '')}",
                                  "pass" if oc == "office" else "warn")
                    except Exception as e:
                        self.emit(f"  AI 预筛调用失败（不阻断流程，稍后街景对比兜底）：{e}", "warn")
                else:
                    self.emit("  未抓到房源照片，跳过预筛（街景步骤将跳过外观比对）", "warn")
            _lap("步骤1 详情页 + 照片下载 + AI 预筛")

            _verify_remaining(wid, record_id, addr, cand, evidence, info, photos,
                              photo_listing, shared_gallery, _lap, budget, alternatives=alternatives)

        def _verify_remaining(wid, record_id, addr, cand, evidence, info, photos,
                              photo_listing, shared_gallery, _lap, budget, resume=None, alternatives=()):
            c_source = cand["source"]
            shots = list(photos[:3])
            qualified = addr if _suite_no(addr) else _suite_hint_addr(addr, evidence.unit)
            if resume and evidence.unit:
                # 重新核对本轮同套间，包括原站点是否已改价。
                evidence.compare(observations.matches(qualified, ""))
                evidence.compare(store.matching_listing_records(qualified, c_source, exclude_id=record_id))
                if evidence.conflicts:
                    store.update_record(record_id, conclusion="不通过", notes="；".join(evidence.conflicts),
                                        quality=evidence.snapshot())
                    return

            if resume and resume.get("skip_smarty"):
                self.emit("复用已通过的 Smarty 核查，仅补跑未完成的街景或查重")
                return _verify_visual(wid, record_id, addr, cand, evidence, photos, photo_listing,
                                      shared_gallery, _lap, list(resume["screenshots"]), qualified, info, resume)

            # 步骤2 Smarty
            if self.stopped:
                return
            self.current_step = "步骤2 Smarty 验证"
            self.emit("步骤2：Smarty 验证地址有效性...")
            if resume and resume["suite"]:
                # 已核对过楼栋，只需重试原挂牌对应的房号。
                r2 = dict(status="fail", message="Missing suite", screenshot="")
            else:
                r2 = smarty_retry.verify_address(addr, tag=f"r{record_id}", verify=_smarty_verifier(record_id),
                                                 stopped=lambda: self.stopped, emit=self.emit)
                evidence.smarty_checks.append(r2["smarty_retry"])
            shots.append(r2.get("screenshot", ""))
            self.emit(f"步骤2结果：{r2['message']}",
                      "pass" if r2["status"] == "pass" else ("error" if r2["status"] == "fail" else "warn"))
            store.update_record(record_id, step2=f"{r2['status']}：{r2['message']}", screenshots=[s for s in shots if s])

            # 列表/Excel 一律显示 Smarty 绿卡里的 USPS 标准地址；
            # address_norm 保持原始挂牌地址的楼栋归一键，避免重复查 Smarty / 破坏去重。
            std_addr = r2.get("standard_address") or ""
            expected_unit = cand.get("suite_no") or _suite_no(addr)
            if (r2["status"] == "pass" and expected_unit and std_addr and not _suite_no(addr)
                    and not _suite_no(std_addr) and standard_matches(addr, std_addr)):
                # 楼栋有效也不能证明该房号存在。直接核验已选房号，不尝试其他套间。
                r2 = dict(r2, status="fail", message="Missing suite")
            if r2["status"] in ("pass", "fail") and _unit_conflict(expected_unit, std_addr):
                note = "标准地址房号与挂牌套间不一致，保留原地址，本轮不通过"
                evidence.conflicts.append(note)
                evidence.address_status = "套间冲突"
                store.update_record(record_id, conclusion="不通过", notes=note, step2=f"warn：{note}",
                                    quality=evidence.snapshot())
                self.emit(f"  {note}", "warn")
                return
            if std_addr and r2["status"] == "pass" and not standard_matches(addr, std_addr, expected_unit):
                note = "标准地址与挂牌街址、城市、邮编或套间无法对应，本轮不通过"
                evidence.address_status = "标准地址未匹配"
                evidence.conflicts.append(note)
                store.update_record(record_id, conclusion="不通过", notes=note, step2=f"warn：{note}",
                                    quality=evidence.snapshot())
                self.emit(f"步骤2最终结果：{note}", "warn")
                return
            if std_addr and std_addr != addr and r2["status"] == "pass":
                addr = std_addr
                store.set_record_display_address(record_id, addr)
                self.emit(f"采用 Smarty 标准化地址：{addr}")

            # 额度耗尽：停止任务而不是逐个淘汰
            if r2["status"] == "quota":
                store.update_record(record_id, conclusion="待重试", notes="Smarty 额度耗尽，未完成验证",
                                    quality=evidence.snapshot(), price_check={})
                self.emit(r2["message"], "error")
                self.stopped = True
                return

            # 可投递的其他套间并不能证明当前出租的房号。只验证挂牌明确给出的房号。
            msg_low = r2["message"].lower()
            needs_suite = ("missing" in msg_low or "缺房间号" in r2["message"] or "n1" in msg_low)
            if r2["status"] == "fail" and needs_suite:
                if not expected_unit:
                    note = "地址缺少房号，挂牌未提供可核对的套间，本轮不通过"
                    evidence.address_status = "缺少挂牌房号"
                    store.update_record(record_id, conclusion="不通过", notes=note, quality=evidence.snapshot(),
                                        price_check={"budget": budget, "monthly": []})
                    return
                hint = _suite_hint_addr(addr, expected_unit) if not _suite_no(addr) else ""
                suite_pass = _verify_suites([hint] if hint else [], record_id, shots,
                                            evidence, resume, photo_listing, budget)
                if suite_pass is suite_unavailable or self.stopped:
                    return
                for baseline, other in alternatives:
                    if (suite_pass or not hint or _cancelled() or not evidence.smarty_checks
                            or evidence.smarty_checks[-1].get("kind") != "missing_suite"):
                        break
                    from copy import deepcopy
                    alternate = deepcopy(baseline)
                    alternate.assess(other)
                    unit = alternate.unit
                    proposed = _suite_hint_addr(addr, unit.upper())
                    if (not unit or unit_key(proposed) != unit
                            or not same_building(addr, proposed) or store.is_known_address(proposed)
                            or store.is_failed_address(proposed)[0]
                            or store.has_record_for_address(proposed, exclude_id=record_id)):
                        continue
                    terms = alternate.terms
                    # 仅复用同一挂牌相同楼栋的图像预筛。报价、用途、冲突和地址按备选单独核对。
                    if evidence.terms.get("office_visual_verified") and not shared_gallery:
                        terms["office_visual_verified"] = True
                    if (not terms.get("base_monthly") or not terms.get("area_sf")
                            or not budget[0] <= other["payable_monthly"] <= budget[1]):
                        continue
                    alternate.compare(observations.matches(proposed, c_source))
                    alternate.compare(store.matching_listing_records(proposed, c_source, exclude_id=record_id))
                    if alternate.conflicts:
                        continue
                    key = _dispatch_key({"address": proposed})
                    with suite_ready:
                        if key in seen_addrs:
                            continue
                        seen_addrs.add(key)
                    alternate.smarty_checks = list(evidence.smarty_checks)
                    evidence, cand, qualified = alternate, alternate.card, proposed
                    cand.update(suite_no=unit.upper(), suite_name=other["name"], area=other["size"],
                                price=other.get("rate") or f"${terms['base_monthly']:,.2f}/月（总价）",
                                shared_gallery=shared_gallery)
                    evidence.prepare_contact(info)
                    calc = f"{other['name']}：{cand['area']} SF，月租 ${terms['base_monthly']:,.2f}"
                    self.emit(f"CBRE 上一套间缺少有效房号，独立核查备选 {calc}")
                    shots = list(photos[:3])
                    store.update_record(record_id, price=f"{cand['price']}（{other['name']} {cand['area']} SF）",
                                        area=cand["area"], notes=f"采用套间 {calc}", step1=f"pass：CBRE {calc}",
                                        step2="", quality=evidence.snapshot(), screenshots=shots,
                                        agent=cand.get("agent", ""), phone=cand.get("phone", ""),
                                        email=cand.get("email", ""))
                    suite_pass = _verify_suites([qualified], record_id, shots, evidence, resume, photo_listing, budget)
                    if suite_pass is suite_unavailable or self.stopped:
                        return
                if not suite_pass:
                    note = "无法验证挂牌套间，不能用同楼其他房号代替，本轮跳过"
                    if c_source == "cbre" and not resume:
                        note = "CBRE 挂牌未核实有效套间，已检查可独立核查的预算内备选，本轮跳过"
                    evidence.address_status = "挂牌套间未核实"
                    store.update_record(record_id, conclusion="不通过", notes=note,
                                        step2="warn：楼栋验证不能确认挂牌套间，本轮不通过",
                                        quality=evidence.snapshot(),
                                        screenshots=[s for s in shots if s])
                    return
                addr = suite_pass
                shots = [s for s in shots if s and "smarty" in s.lower()][-1:] + photos[:3]
                store.update_record(record_id, step2="pass：Suite 级地址双绿通过", screenshots=shots)
                store.set_record_display_address(record_id, addr)
                r2 = {"status": "pass", "message": "Suite 地址双绿", "standard_address": ""}
            elif r2["status"] == "fail":
                note = f"Smarty 未通过：{r2['message'][:80]}"
                store.update_record(record_id, conclusion="不通过", notes=note)
                # 楼栋级登记：空置/后缀变化/无效等属楼栋属性，下次无房号候选直接跳过
                store.add_failed_address(addr, "Smarty", note, building=True)
                self.emit("该地址淘汰，处理下一个候选", "warn")
                return
            if r2["status"] != "pass":
                # Smarty 未明确通过/失败时，不属于视觉人工核查；本轮直接跳过。
                # 不写失败地址档案，后续重跑仍可重新验证，避免人工队列被接口故障灌满。
                note = f"Smarty 未完成有效验证，本轮跳过：{r2['message'][:100]}"
                store.update_record(record_id, conclusion="待重试", notes=note,
                                    screenshots=shots, quality=evidence.snapshot(),
                                    price_check=recovery.smarty_marker(r2["smarty_retry"], budget,
                                        resumed=bool(resume), photo_listing=bool(photo_listing)))
                self.emit(f"  {note}", "warn")
                return

            evidence.address_status = "套间已核验" if _suite_no(addr) else "楼栋已核验"
            store.update_record(record_id, quality=evidence.snapshot())
            _lap("步骤2 Smarty")
            return _verify_visual(wid, record_id, addr, cand, evidence, photos, photo_listing,
                                  shared_gallery, _lap, shots, qualified,
                                  evidence.broker_context if resume and not info else info)

        def _verify_visual(wid, record_id, addr, cand, evidence, photos, photo_listing,
                           shared_gallery, _lap, shots, qualified, info, resume=None):
            nonlocal approved
            c_source = cand["source"]
            check_addr = addr
            # 固定历史专项沿用授权的三张合格图硬门槛，不能套用普通任务的单图例外。
            strict_photos = (retry_decisions.get(record_id, {}).get("mode")
                             == record_retry.LEGACY_FULL_REVIEW)

            # 步骤3 街景 + AI 对比（复用预筛阶段已下载的房源照片）
            # 与步骤4 查重并行：两者都用浏览器，但浏览器层已按线程隔离
            # （各自一个 Chrome 实例 + 独立配置目录），互不阻塞。
            # 实测单条：街景 ~26s、查重 ~18s，串行 45s → 并行 ~27s。
            if _cancelled():
                return
            r3 = (resume or {}).get("reuse_r3")
            r4 = (resume or {}).get("reuse_r4")
            retry_views = (resume or {}).get("retry_views")
            identity = dict(address=check_addr, listing_url=cand.get("listing_url", ""))
            quality = evidence.snapshot()
            quality.update((resume or {}).get("image_settings") or {})
            existing = tuple(shots)

            def photo_complete(street):
                paths = [*existing, *photos, street.get("screenshot"), *(street.get("extra_shots") or [])]
                row = dict(identity, id=record_id, source=c_source, screenshots=list(dict.fromkeys(filter(None, paths))),
                           quality=dict(quality, verification=dict(identity, street=street)))
                return ((not strict_photos and bool(high_confidence_photo(row)))
                        or _approval_photo_count(row) >= MIN_APPROVAL_PHOTOS)

            prior = None
            previous_detail = (r3 or {}).get("detail") or {}
            reread_buildings = bool(r3 and resume.get("refresh_photos") and not previous_detail.get("target_building")
                                    and _multi_building(previous_detail, previous_detail.get("source_numbers") or []))
            if reread_buildings:
                self.emit("旧街景涉及多栋楼且未绑定门牌，重新确认挂牌楼体")
                r3 = None
            if (r3 and resume.get("refresh_photos") and (r3.get("detail") or {}).get("view_files")
                    and not photo_complete(r3)):
                prior, r3 = r3, None
                self.emit("保留已核实的街景，继续补查其他视角")
            self.current_step = ("步骤3/4 断点续查" if resume else "步骤3/4 街景AI对比 + 查重（并行）")
            self.emit("步骤3/4：Google Maps 外观基本对应及楼下铺面核查；同址注册公司数量须不超过5家")
            # 街景丢给常驻辅助线程（独立 Chrome/配置目录），本线程同时跑查重
            job = None if r3 else browser.submit(lambda: streetview.check_street_view(
                check_addr, "" if c_source == "loopnet" else photo_listing,
                tag=f"r{record_id}", photos=photos, require_original=c_source != "cbre",
                shared_gallery=shared_gallery, check_business=True,
                conflict_check=_street_conflict, photo_complete=photo_complete,
                **({"retry_views": retry_views} if retry_views else {}),
                **({"prior_street": prior} if prior else {}),
                **({"reread_buildings": True} if reread_buildings else {}),
                business_search=self.params.get("business_search"),
                office_verified=_street_office_verified(evidence.snapshot(), photos),
                progress=lambda msg: self._maps_progress(wid, msg)))
            if job:
                maps_jobs.add(job)
                job.set_deadline(streetview._MAPS_STAGE_SECONDS)
            try:
                if r4:
                    self.emit("复用已通过的同址公司查重结果")
                else:
                    force = (retry_decisions.get(record_id, {}).get("mode") == record_retry.LEGACY_FULL_REVIEW)
                    r4 = opencorporates.check_duplicates(check_addr, tag=f"r{record_id}", **({"force": True} if force else {}))
            except Exception as e:
                r4 = {"status": "suspect", "screenshot": "",
                      "message": f"查重步骤异常: {type(e).__name__}: {e}"}
            # 街景从提交时独立计时，包含公平排队，超时只取消本条街景。
            try:
                if r3:
                    self.emit("复用已完成的街景对比结果")
                else:
                    r3 = job.result(timeout=20 if self.stopped else streetview._MAPS_STAGE_SECONDS)
            except Exception as e:
                if self.stopped:
                    r3 = {"status": "suspect", "screenshot": "", "extra_shots": [],
                          "message": "任务已终止，街景对比未完成"}
                else:
                    r3 = {"status": "suspect", "screenshot": "", "extra_shots": [],
                          "message": f"街景步骤异常: {type(e).__name__}: {e}"}
            finally:
                if job:
                    maps_jobs.discard(job)
            r3 = _check_response(r3, "街景")
            if (prior and r3["status"] == "suspect" and not _street_conflict(addr, r3)
                    and not (r3.get("detail") or {}).get("multi_building")
                    and (r3.get("business") or {}).get("status") != "fail"):
                self.emit("补图未完成，保留此前已核实的同楼街景和查重结果", "warn")
                r3 = prior
            r4 = _check_response(r4, "查重")

            _lap("步骤3/4 断点续查" if resume else "步骤3 街景AI对比 + 步骤4 查重（并行）")

            street_retry.drop_renamed(shots, r3, retry_views)
            shots.append(r3.get("screenshot", ""))
            shots.extend(r3.get("extra_shots") or [])
            # 街景步骤补抓到的房源照片也挂进记录（用户要求：展示用数据源照片，
            # 预筛阶段没抓到时由 check_street_view 内部补抓并随结果返回）
            grabbed = [p for p in (r3.get("photos") or []) if p and p not in shots]
            if grabbed:
                shots.extend(grabbed[:3])
                self.emit(f"  补挂房源照片 {len(grabbed[:3])} 张（数据源原图）")
            self.emit(f"步骤3结果：{r3['message']}",
                      "pass" if r3["status"] == "pass" else ("error" if r3["status"] == "fail" else "warn"))
            shots.append(r4.get("screenshot", ""))
            self.emit(f"步骤4结果：{r4['message']}",
                      "pass" if r4["status"] == "pass" else ("error" if r4["status"] == "fail" else "warn"))
            business = r3.get("business")
            evidence.business = business
            # 一侧暂时不可用时保留另一侧的原始判断和用途证据，以免重试重复计费。
            office_verified = (business_check.office_listing_verified(evidence.snapshot())
                               or evidence.terms.get("office_visual_verified") is True)
            verified_street = (r3["status"] == "pass"
                               and not _street_conflict(addr, r3)
                               and _business_clear(r3, office_verified))
            verification = dict(address=check_addr, listing_url=cand.get("listing_url", ""),
                                maps_access=r3.get("maps_access"),
                                street=r3 if verified_street else None,
                                duplicates=r4 if r4["status"] == "pass" and not _company_excess(r4) else None)
            street_retry.remember(verification, record_id, r3)
            store.update_record(record_id, step3=f"{r3['status']}：{r3['message']}",
                                step4=f"{r4['status']}：{r4['message']}",
                                quality=dict(evidence.snapshot(), verification=verification),
                                screenshots=list(dict.fromkeys(s for s in shots if s)))
            conclusion, note = _visual_decision(addr, r3, r4, office_verified=office_verified)
            if conclusion != "通过":
                store.update_record(record_id, conclusion=conclusion, notes=note)
                if _company_excess(r4):
                    store.add_failed_address(addr, "查重", note, building=True)
                elif r3["status"] == "fail" and not business:
                    store.add_failed_address(addr, "街景", note, building=False)
                self.emit(note, "warn")
                return

            if (evidence.terms.get("office_status") == "exclude"
                    or (evidence.terms.get("office_status") != "office"
                    and evidence.terms.get("office_visual_verified") is not True
                    and (r3.get("detail") or {}).get("listing_use") != "office")):
                note = "已完成照片和街景核查，仍缺独立办公室用途证据"
                store.update_record(record_id, conclusion="不通过", notes=note,
                                    quality=evidence.snapshot())
                return
            if evidence.unit:
                evidence.compare(observations.matches(qualified, c_source))
                store.update_record(record_id, quality=evidence.snapshot(), agent=cand.get("agent", ""),
                                    phone=cand.get("phone", ""), email=cand.get("email", ""))
            if evidence.conflicts:
                store.update_record(record_id, conclusion="不通过", notes="；".join(evidence.conflicts))
                return
            current = store.get_record(record_id)
            # 四步已完成，停止只禁止新请求。仍需核对图片并原子写入通过池。
            if not current or current["conclusion"] != "核查中" or current.get("reviewed"):
                return
            photo_count = _approval_photo_count(current)
            self._photo_counts[record_id] = photo_count
            confident = (high_confidence_photo(current)
                         if not strict_photos and 0 < photo_count < MIN_APPROVAL_PHOTOS else "")
            if confident:
                self.emit(f"#{record_id} 已有逐图同楼置信度 ≥ {HIGH_CONFIDENCE:.0%} 的有效街景，"
                          f"按单张街景规则通过图片核查（实际 {photo_count} 张）")
            if photo_count < MIN_APPROVAL_PHOTOS and not confident:
                reason = f"合格图片不足{MIN_APPROVAL_PHOTOS}张（现有{photo_count}张），待补图后再通过"
                store.update_record(record_id, conclusion="待重试", notes=reason,
                                    quality=dict(current["quality"], photo_incomplete=True))
                self.emit(reason, "warn")
                return
            # 只在街景、查重、用途和图片均合格后发起可选请求。断点使用原挂牌保存的身份。
            if not self.stopped and (not cand.get("phone") or not cand.get("email")):
                self.current_step = "核对公开联系方式"
                contact = evidence.broker_context if resume and not info else info
                previous = len(evidence.attempts)
                evidence.supplement_public(contact, self._broker_cache, lambda: self.stopped)
                evidence.supplement(contact, lambda: self.stopped, source_read=self._optional_source_read)
                evidence.collect_phone(self._broker_cache, lambda: self.stopped)
                for attempt in evidence.attempts[previous:]:
                    self.emit("  " + attempt)
                _lap("公开联系方式补采")
                # 补联期间其他来源可能又观察到同套间新报价。
                if evidence.unit:
                    evidence.compare(observations.matches(qualified, c_source))
                if not store.update_record(record_id, expected_record=current, agent=cand.get("agent", ""),
                                           phone=cand.get("phone", ""), email=cand.get("email", ""),
                                           quality=evidence.snapshot()):
                    self.emit("补联期间记录已更新，保留最新记录", "warn")
                    return
                if evidence.conflicts:
                    store.update_record(record_id, conclusion="不通过", notes="；".join(evidence.conflicts))
                    return
            elif current["quality"].get("photo_incomplete"):
                quality = dict(current["quality"])
                quality.pop("photo_incomplete", None)
                store.update_record(record_id, quality=quality)
            # 免费来源已查完，只有四步均通过且明确启用计费时才允许最后一次查询。
            if config.PHONE_ENRICH_PAID and config.APOLLO_API_KEY and not self.stopped and not cand.get("phone"):
                evidence.collect_phone(self._broker_cache, lambda: self.stopped, allow_paid=True)
                store.update_record(record_id, phone=cand.get("phone", ""), quality=evidence.snapshot())
            decision = retry_decisions.get(record_id)
            if decision is None:
                store.finalize_automatic_pass(record_id, addr)
            else:
                passed_id = store.finalize_automatic_pass(record_id, addr, retry=decision)
                if passed_id is None:
                    self.emit(f"#{record_id} {decision['reason']} → {addr}", "warn")
                    self._flush_record(record_id, decision["reason"])
                    return
                if passed_id != record_id:
                    self.emit(f"手动重试 #{record_id} 通过，已将 #{passed_id} 从不通过更新为通过，仅计一次 → {addr}", "pass")
                    self._record_evidence(record_id)
                    with self._stats_lock:
                        self._photo_counts[passed_id] = self._photo_counts.pop(record_id)
                        self._evidence_entries.pop(record_id, None)
                    record_id = self._wid_tls.record_id = passed_id
            # 达到目标数会取消联网，须在计数前完成最后一条的邮箱补全。
            if not self.stopped and email_enrich.is_missing(cand.get("email")) and cand.get("agent"):
                email_enrich.after_pass(record_id, self._broker_cache, self.emit, lambda: self.stopped)
            final_record = store.get_record(record_id)
            if not final_record or final_record["conclusion"] != "通过":
                self.emit("该房源已被人工调整结论，不计入本轮自动通过数")
                return
            with approved_lock:
                approved += 1
                if approved >= target and not p.get("_retry_items"):
                    maps_jobs.cancel()
            with self._stats_lock:
                # 全州模式下 approved 是"本城市内"的计数，对外显示需加上已完成城市
                self.approved = self._base_approved + approved
                self.worker_stats.setdefault(
                    wid, {"addr": addr, "last": "", "level": "", "ts": 0.0, "pass": 0,
                          "started_at": 0.0})["pass"] += 1
            progress.update(c_source, add={"approved": 1})
            self.emit(f"✓ 地址核查通过并归档：{addr}", "pass")
            inflight.pop(wid, None)

            if approved >= target and not p.get("_retry_items"):
                self.emit(f"已达成目标：{approved}/{target} 个通过地址", "pass")
                return

        # ---------------- 工人池调度 ----------------
        # 生产者：候选流（多源轮询）→ 队列；消费者：N 个工人并行跑全流程。
        # 每个工人：独立 Chrome（配置目录 _wN 隔离）+ 独立辅助道（街景/查重）。
        self.emit(f"工人池：{n_workers} 个工人并行处理候选"
                  + ("" if n_workers == 1 else "（每工人独立浏览器，任务栏无图标）"))
        # 队列容量必须够大：生产者翻一页要 8~120s，工人几秒就能吃光小队列。
        # 总容量仅作兜底，自动搜索按来源分批补充。
        q = SourceQueue(self._source_recovery, source, maxsize=60, queue_factory=queue.Queue, track=True)
        carried = set()
        for batch in held.values():
            seen_addrs.update(_dispatch_key(card) for card in batch)
        if rolling and self._parked_details:
            for card, after in self._parked_details:
                carried.add(card.get("source") or source)
                seen_addrs.add(_dispatch_key(card))
                q.defer(card, read_after=after)
            self._dispatched = len(self._parked_details)
            self.emit(f"{city} 接续 {self._dispatched} 条跨城候选，按原冷却时间恢复")
            self._parked_details = []

        def _batch_outstanding(key, paging=False):
            # 同页尚未交付的卡片也要移入等待队列，避免关闭生成器时丢失余下批次。
            if not paging and rolling and advance_to and q.only_cooling() and q.source_depth(key):
                return 0
            count = q.outstanding(key)
            if (n_workers > 1 and 0 < count <= batch_size and not q.pending_reads(key)
                    and q.available_slots() < n_workers and self._source_recovery.available(key)):
                return 0
            # 至少消化一条才提前补货。限制同源最多两批，不增加站点并发或缩短请求间隔。
            if (0 < count < batch_size and q.qsize() < 3 * n_workers
                    and self._source_recovery.available(key) and not q.only_cooling()):
                return 0
            return count
        with self._stats_lock:
            self._dispatch_queue = q
        producer_done = threading.Event()
        approved_lock = threading.Lock()
        inflight: dict = {}  # wid → 正在核查的 record_id（异常兜底改判用）

        def _with_recovery():
            if retry_items is not None:
                yield from candidate_stream
                return
            if not manual_urls and not _cancelled():
                available = [key for key in sources if self._source_recovery.available(key)]
                for ticket in recovery.technical_due(city, state, budget, available, limit=min(5, n_workers)):
                    if _cancelled():
                        return
                    row = ticket.row
                    key = row["source"]
                    if row["id"] in self._attempted_ids or not self._source_recovery.available(key):
                        continue
                    card = dict(address=row["address"], source=key, listing_url=row["listing_url"],
                                _queued=ticket, detail_loaded=bool(ticket.resume))
                    norm = _dispatch_key(card)
                    if norm in seen_addrs:
                        continue
                    seen_addrs.add(norm)
                    self.emit(f"{feed_of(key)[1]} 技术故障续查 #{row['id']}，复用原记录")
                    yield card
                domains = {key: feed_of(key)[2] for key in sources}
                tickets = list(recovery.due(city, state, budget, sources, domains))
                if tickets:
                    # 先启动来源读取。即使无新候选，已去重的同套间卡片仍可用于核对断点。
                    first = next(candidate_stream, None)
                    ready = first.get("_round_ready") if first else None
                    for ticket in tickets:
                        if _cancelled():
                            return
                        row = ticket.row
                        yield dict(address=row["address"], source=row["source"], listing_url=row["listing_url"],
                                   _queued=ticket, _round_ready=ready)
                    if first is not None:
                        yield first
            yield from candidate_stream

        def _produce():
            # 生产者也要独立浏览器命名空间 "_p"：数据源搜索接口的 Chrome 用
            # chrome_profile_p 目录，绝不与工人1的主配置 chrome_profile 撞车
            # （同一 user-data-dir 不允许两个 Chrome 实例，否则互相杀进程）。
            # Crexi 搜索接口不带登录态也能出候选（登录态只在详情页电话上有用，
            # 那由工人1的主配置负责）。
            try:
                browser.set_worker_ns("_p")
                for cand in _with_recovery():
                    if self.stopped:
                        break
                    # 已在列表取得全部必要字段的房源无需争用详情页读取许可。
                    if not cand.get("_queued") and not cand.get("_preloaded_detail"):
                        key = cand.get("source") or source
                        try:
                            if not _detail_needed(cand, key, feed_of(key)[0], _price_state(cand, budget)[0]):
                                cand["_verification_ready"] = True
                            elif not manual_urls and self._sync_cache and self._sync_cache.has_recent(key, cand):
                                # 仅作优先级提示。领取后仍通过 scheduled 校验缓存时效和站点许可。
                                cand["_cache_hint"] = True
                        except (AttributeError, TypeError, ValueError, OverflowError):
                            pass  # 仅决定调度优先级，异常卡片仍交由单条核查处理。
                    while not _cancelled():
                        try:
                            q.put(cand, timeout=0.2)
                            if getattr(cand.get("_queued"), "mode", "") == "technical":
                                progress.update(cand["source"], add={"candidates": 1, "dispatched": 1})
                            elif not cand.get("_queued"):
                                progress.update(cand.get("source") or source, add={"dispatched": 1})
                            with self._stats_lock:
                                self._dispatched += 1
                            break
                        except queue.Full:
                            if approved >= target:
                                return
                    if approved >= target:
                        break
            except Exception as exc:
                _incomplete("候选队列", f"处理异常（{type(exc).__name__}）")
                dispatch_abort.set()
            finally:
                try:
                    if not manual_urls:
                        candidate_stream.close()
                    page_sessions.close()
                    browser.close_current()
                except Exception as exc:
                    _incomplete("浏览器", f"关闭异常（{type(exc).__name__}）")
                finally:
                    producer_done.set()

        def _dbg(msg: str):
            """临时调试：工人生命周期写文件（排查用，之后删）。"""
            try:
                with open(config.DATA_DIR / "_workers_dbg.log", "a", encoding="utf-8") as f:
                    import datetime as _dt
                    f.write(f"{_dt.datetime.now():%H:%M:%S} {msg}\n")
            except Exception:
                pass

        def _worker(wid: int):
            self._wid_tls.wid = wid
            # 工人1 沿用主配置（保留 Crexi 登录态）；工人2+ 用独立配置目录 _wN
            browser.set_worker_ns(f"_w{wid}" if self._detail_pools_enabled or wid > 1 else "")
            try:
                claims = q.claims(_cancelled, producer_done)
                for cand in claims:
                    if _cancelled():
                        return
                    worker_source = (cand.get("source") or source).strip().lower()
                    cand.pop("_cache_hint", None)  # 缓存失效后重新排队必须遵守正常冷却。
                    if ("_preloaded_detail" not in cand and not cand.get("detail_loaded")
                            and not cand.get("_verification_ready") and not getattr(cand.get("_queued"), "resume", None)
                            and self._source_recovery.failure(worker_source)):
                        with self._stats_lock:
                            detail_failures.add((cand.get("_origin_city", default_context[0]), worker_source))
                            if self._source_recovery.check_at(worker_source) is not None:
                                cand.setdefault("_origin_city", default_context[0])
                                cand.pop("_round_ready", None)
                                held.setdefault(worker_source, []).append(cand)
                            elif not self._source_recovery.failure(worker_source):
                                q.defer(cand)
                        _incomplete(f"detail:{worker_source}", f"{feed_of(worker_source)[1]} 仍受限，"
                                    "本来源剩余候选保留待重试，不启动后续核查")
                        continue
                    with self._stats_lock:
                        self._busy.add(wid)
                    progress.update(worker_source, add={"busy": 1})
                    self._wstat(wid).update(addr=cand.get("address", ""), ts=time.time(),
                                            started_at=time.time(), last="已领取候选，等待网络就绪", level="info")
                    try:
                        ready = proxy_runtime.wait_ready()
                    except Exception:
                        ready = False
                    if not ready or _cancelled():
                        if not ready and not self.stopped and approved < target:
                            _incomplete("候选处理", "网络恢复超时，尚未核查的候选保留待重试")
                            dispatch_abort.set()
                        progress.update(worker_source, add={"busy": -1})
                        with self._stats_lock:
                            self._busy.discard(wid)
                        return
                    self._wid_tls.record_id = None
                    self._wstat(wid).update(addr=cand.get("address", ""), ts=time.time(),
                                            started_at=time.time(), last="接收候选", level="info")
                    _dbg(f"worker {wid} got: {cand.get('address', '?')[:50]}")
                    try:
                        # 首次详情在建记录之前预读。403只保留候选，不重放已计费的核查。
                        ticket = cand.get("_queued")
                        city, state, budget = cand.get("_retry_context", default_context)
                        city = cand.get("_origin_city", city)
                        queued_resume = isinstance(ticket, recovery.Ticket) and ticket.resume
                        if isinstance(ticket, recovery.Ticket) and ticket.explicit:
                            reason = store.retry_skip_reason(ticket.row, mode=ticket.mode)
                            if reason:
                                self.emit(f"#{ticket.row['id']} {reason} → {ticket.row['address']}", "warn")
                                if ticket.mode != record_retry.LEGACY_FULL_REVIEW and store.is_known_address(ticket.row["address"]):
                                    store.archive_known_retries(expected_record=ticket.row, cancelled=_cancelled)
                                continue
                        cross_lookup.sanitize_contact(cand)
                        addr = clean_address(cand.get("address", ""))
                        identity = _dispatch_address(cand) if addr and "_priority" in cand else addr
                        feed = feed_of(worker_source)[0]
                        if ("_preloaded_detail" not in cand and not queued_resume and cand.get("listing_url") and addr
                                and not ((worker_source in BACKUP_LISTINGS
                                          or (not manual_urls and CITY_STATE_ZIP.search(addr)))
                                         and not matches_location(addr, city, state))
                                and not store.is_known_address(store.retry_address(ticket.row) if isinstance(ticket, recovery.Ticket) else addr)
                                and (getattr(ticket, "mode", "retry") == record_retry.LEGACY_FULL_REVIEW
                                     or not store.is_failed_address(identity)[0])
                                and (ticket or not store.has_record_for_address(
                                    identity, cand["listing_url"], budget=budget,
                                    previous_address=cand.get("_previous_address", ""),
                                    increment=cand if not manual_urls and "_priority" in cand else None))
                                and _detail_needed(cand, worker_source, feed, _price_state(cand, budget)[0])):
                            reading = False

                            def start_read():
                                nonlocal reading
                                reading = True
                                self.current_step = "补抓详情页"
                                if not cand.get("_processed_started"):
                                    with self._stats_lock:
                                        self.processed += 1
                                    progress.update(worker_source, add={"processed": 1})
                                    cand["_processed_started"] = True
                                self.emit("预读详情页（遇临时拒绝保留候选，让出工人）...")
                                progress.update(worker_source, add={"reading": 1})

                            read_started = time.monotonic()
                            try:
                                info = self._source_detail(worker_source, cand["listing_url"],
                                                           _revision=cand.get("_revision"),
                                                           defer_busy=True, on_start=start_read,
                                                           _read_state=cand.setdefault("_read_state", {}))
                            except ReadDeadlineExceeded:
                                info = {"status": "fail", "unverified_address": True,
                                        "message": "详情补抓超过时间预算，待重试"}
                                self.emit("详情补抓未完成：超过时间预算，保留为待重试", "warn")
                            finally:
                                if reading:
                                    progress.update(worker_source, add={"reading": -1})
                            if info.get("cooldown_pending"):
                                q.defer(cand, read_after=info.get("read_after", 0))
                                continue
                            cand["_detail_elapsed"] = time.monotonic() - read_started
                            cand["_preloaded_detail"] = info
                        ready = cand.get("_round_ready")
                        if ready is not None and not ready.is_set():
                            cand["_awaiting_round"] = True
                            q.defer(cand)
                            continue
                        if _cancelled():
                            return
                        q.detail_finished(cand)
                        with store.automatic_record_updates(ticket):
                            _process_one(cand, wid)
                        _dbg(f"worker {wid} done: {cand.get('address', '?')[:50]}")
                    except store.ManualReviewPreserved:
                        self.emit("该房源记录已变化，保留最新结论和证据并继续处理其他候选")
                        inflight.pop(wid, None)
                    except Exception as exc:
                        # 保留最靠近异常源的六帧，避免调度层挤掉实际出错位置。
                        frames = traceback.extract_tb(exc.__traceback__, limit=-6)
                        err = f"{type(exc).__name__}（" + " → ".join(
                            f"{frame.name}:{frame.lineno}" for frame in frames) + "）"
                        _dbg(f"worker {wid} EXC: {err}")
                        _incomplete("候选处理", f"{feed_of(cand.get('source') or source)[1]} 处理异常，待重试")
                        self.emit(f"{feed_of(worker_source)[1]} 候选处理异常，待重试"
                                  f"（{type(exc).__name__}），详细位置已记录", "error")
                        rec = inflight.pop(wid, None)
                        if rec:
                            try:
                                self._flush_record(rec, f"处理异常：{type(exc).__name__}，读取或核查未完成，待重试。详见任务日志")
                            except Exception:
                                pass
                    else:
                        inflight.pop(wid, None)
                    finally:
                        rid = self._wid_tls.record_id
                        if rid:
                            if self.stopped or approved >= target:
                                self._flush_record(rid)
                            self._record_evidence(rid, final=True)
                        progress.update(worker_source, add={"busy": -1})
                        with self._stats_lock:
                            self._busy.discard(wid)
            finally:
                claims.close()
                # 收尾只标记尚未完成的记录。
                rec = inflight.pop(wid, None)
                if rec:
                    try:
                        self._flush_record(rec)
                    except Exception:
                        pass
                browser.close_current()

        wths = []
        if n_workers == 1:
            # 单工人也走同一套队列机制（行为与旧串行版一致，只是日志带 [工人1]）
            wths.append(threading.Thread(target=_worker, args=(1,), daemon=True,
                                         name="worker-1"))
        else:
            for i in range(1, n_workers + 1):
                wths.append(threading.Thread(target=_worker, args=(i,), daemon=True,
                                             name=f"worker-{i}"))
        self._detail_pools_enabled = True
        producer = threading.Thread(target=_produce, daemon=True, name="producer")
        try:
            producer.start()
            for t in wths:
                t.start()
            for t in wths:
                while t.is_alive():
                    t.join(timeout=0.25)
                    if producer_done.is_set() and not q.empty():
                        _park_for_next()
            # 未收尾的读页线程不能与下一城市使用同一浏览器配置。
            producer.join()
        finally:
            self._close_detail_pools()
            self._detail_pools_enabled = False
        if (pages_to_commit and not _cancelled() and q.empty()
                and "候选队列" not in incomplete and "候选处理" not in incomplete):
            retry_keys = {store.page_key(origin, state, price_min, price_max, source=key)
                          for origin, key in detail_failures}
            completed = {item for item in pages_to_commit if item[0] not in retry_keys}
            store.mark_completed_pages(completed)
            if self._candidate_cache:
                for key, number in completed:
                    self._candidate_cache.discard(key, number)
        with self._stats_lock:
            self._dispatch_queue = None

        # 仅收尾本任务已领取的记录，不能改动其它工人正在核查的地址。
        try:
            for rid in self._attempted_ids:
                self._flush_record(rid)
        except Exception:
            pass

        scope_state = str(self.params.get("scope") or "").lower() == "state"
        city_tag = f"{city} " if scope_state else ""
        if p.get("_retry_items"):
            outcome = "已终止" if self.stopped else "未全部执行" if incomplete or len(self._attempted_ids) < target else "完成"
            self.emit(f"批量重试{outcome}，已领取 {len(self._attempted_ids)}/{target} 条，通过 {approved} 条",
                      "warn" if outcome != "完成" else "info")
        elif approved >= target:
            self.emit(f"{city_tag}任务完成：通过 {approved}/{target} 个地址", "pass")
        elif self.stopped:
            self.emit(f"{city_tag}任务已终止：通过 {approved}/{target} 个地址", "warn")
        elif incomplete:
            self._incomplete_cities.append(city)
            self.emit(f"{city_tag}采集未完成，通过 {approved}/{target} 个地址。"
                      + "；".join(incomplete.values()), "warn")
        elif scope_state:
            self.emit(f"{city_tag}本城市候选已用尽，通过 {approved}/{target}，"
                      f"切换到下一个城市", "warn")
        else:
            self.emit(f"任务完成：候选已用尽，本轮通过 {approved}/{target} 个地址。"
                      f"可换城市/放宽价格区间再跑，或直接粘房源链接补搜", "warn")
        return approved


# 全局任务注册表（单机单用户足够）
RUNNERS: dict[str, TaskRunner] = {}


def start_task(task_id: str, params: dict) -> TaskRunner:
    runner = TaskRunner(task_id, params)
    runner._save_evidence = runner._retry_items is None
    RUNNERS[task_id] = runner

    def _run_and_cleanup():
        try:
            runner.run(check_network=True)
        finally:
            # 任务结束必须关掉本线程的 Chrome，否则进程残留会占住配置目录，
            # 下一个任务启动时报 "Opening in existing browser session"
            browser.close_current()

    # 用独立线程跑流水线（而非事件循环的 executor）：executor 线程池被 uvicorn
    # 复用后可能带事件循环上下文，Playwright Sync API 会报
    # "using Sync API inside the asyncio loop"。全新线程则干净无环。
    threading.Thread(target=_run_and_cleanup, daemon=True, name=f"task-{task_id}").start()
    return runner


def task_running() -> bool:
    """是否有主核查任务还在跑（含收尾阶段）。"""
    return any(not r.done for r in RUNNERS.values())


def active_task() -> tuple:
    """当前运行中的任务 (task_id, runner)；没有运行任务时返回 ("", None)。

    页面刷新后前端靠它找回 task_id，重新连接 SSE 继续看进度/终止任务。"""
    for tid, r in RUNNERS.items():
        if not r.done:
            return tid, r
    return "", None
