"""只在同城、同来源、同预算的后续自动任务中恢复新记录。"""
import json
import time
from typing import NamedTuple
from urllib.parse import urlsplit

from . import store
from .addrutil import matches_location
from .listing_quality import Evidence
from .shot_paths import listing_photos


class Ticket(NamedTuple):
    row: dict
    resume: dict | None


def review_marker(budget, *, attempted=False):
    check = {"budget": list(budget), "monthly": []}
    if not attempted:
        check["review_after"] = time.time() + 86400
    return check


def smarty_marker(report, budget, *, suite=False, resumed=False, photo_listing=True):
    """发送状态不明不重放。鉴权或额度恢复后可由用户另起任务重查。"""
    if report.get("kind") in {"auth", "quota"}:
        return {}
    if report.get("kind") in {"uncertain_delivery", "service"} or resumed:
        return {"smarty_hold": True}
    if report.get("kind") == "rate_limit" and not report.get("retryable"):
        return {"smarty_hold": True}
    if not report.get("retryable") or report.get("kind") not in {"network", "rate_limit"}:
        return {}
    now = time.time()
    wait = max(60, report.get("retry_after_s", 0))
    if wait >= 86400:
        return {"smarty_hold": True}
    return {"smarty_resume": dict(budget=list(budget), suite=suite, photo_listing=photo_listing,
                                  after=now + wait, expires=now + 86400)}


def due(city, state, budget, sources, domains, *, limit=20):
    """仅重用经过站点及城市核验的挂牌。无标记的历史记录不参加。"""
    now = time.time()
    count = 0
    for row in store.recovery_rows(city, sources):
        if not matches_location(row["address"], city, state):
            continue
        try:
            link = urlsplit(row["listing_url"] or "")
            domain = domains[row["source"]]
            if link.scheme != "https" or link.netloc.lower() not in (domain, "www." + domain):
                continue
            check = json.loads(row["price_check"])
            resume = check.get("smarty_resume")
            if resume:
                if (row["conclusion"] != "待重试" or resume["budget"] != list(budget)
                        or not resume["after"] <= now < resume["expires"]):
                    continue
                terms = row["quality"].get("terms", {})
                payable = max(terms.get("base_monthly") or 0, terms.get("known_monthly") or 0,
                              terms.get("quoted_total_monthly") or 0)
                if (not terms.get("base_monthly") or not terms.get("area_sf")
                        or not budget[0] <= payable <= budget[1]
                        or row["quality"].get("conflicts")):
                    continue
            elif (row["conclusion"] != "待核查" or check.get("budget") != list(budget)
                  or not 0 < check.get("review_after", 0) <= now):
                continue
        except (KeyError, TypeError, ValueError):
            continue
        yield Ticket(row, resume)
        count += 1
        if count >= limit:
            break


def restore(row):
    """重建步骤一核价证据，只恢复已归档的挂牌原图，绝不把街景回填为挂牌照片。"""
    q = row["quality"]
    card = {k: row[k] for k in ("address", "source", "listing_url", "price", "area", "agent", "phone", "email")}
    for key in ("spaces_total", "spaces_incomplete", "building_source", "building_sf"):
        card[key] = q.get(key)
    card.update(suite_no=q.get("unit", ""), shared_gallery=bool(q.get("shared_gallery") or q.get("building_source")))
    evidence = Evidence(card)
    for key in ("terms", "unit", "spaces", "broker_context", "detail_price",
                "attempts", "smarty_checks", "supplements", "business", "quote_warnings", "contact_warnings", "conflicts"):
        if key in q:
            setattr(evidence, key, q[key])
    evidence.origins = q.get("contacts", {})
    evidence.raw_card = q.get("card_price", "")
    photos = listing_photos(row["id"], row["screenshots"], q.get("archived_shots") or ())
    return card, evidence, photos
