"""显式历史全量复核：预览和准备不写库，不复用历史步骤的通过结论。"""
import uuid
from urllib.parse import urlsplit

from . import batch_retry, record_retry, recovery, store


MODE = record_retry.LEGACY_FULL_REVIEW
STATES = frozenset(("待人工", "待核查"))


def _budget(value):
    if not record_retry.valid_budget(value):
        raise ValueError("请明确填写有效复核预算，0≤最低月租<最高月租")
    return list(value)


def plan_row(row, budget):
    """由入口和事务内claim共同使用；不把旧状态伪装成普通待重试。"""
    budget = _budget(budget)
    out = dict(ok=True, eligible=False, requires_budget=False, budget=budget,
               phase="listing", label="重新读取原挂牌并完整复核", reason="", mode=MODE)
    if not row or row.get("conclusion") not in STATES:
        return dict(out, reason="专项复核仅支持历史待人工或待核查记录")
    if row.get("reviewed") or record_retry._object(row.get("price_check")).get("manual"):
        return dict(out, reason="保留历史人工决定，该记录不能自动复核")
    hold = record_retry._smarty_hold_reason(row, respect_completed=False)
    if hold:
        return dict(out, reason=hold)
    source = row.get("source")
    domain = record_retry.DOMAINS.get(source)
    try:
        link = urlsplit(row.get("listing_url") or "")
        valid = (link.scheme == "https" and domain
                 and link.hostname in (domain, "www." + domain)
                 and link.username is None and link.password is None
                 and link.port in (None, 443))
    except (TypeError, ValueError):
        valid = False
    if not valid or not record_retry.location_context(row):
        return dict(out, reason=record_retry.MISSING_IDENTITY)
    # 旧自动fail只作审计历史。必须重读，不能以旧pass续查或直接放行。
    return dict(out, eligible=True)


def plan(ids, budget):
    budget = _budget(budget)
    ids = batch_retry._ids(ids)
    rows = store.records_by_ids(ids)
    items = []
    for rid in ids:
        row = rows.get(rid)
        item = plan_row(row, budget)
        item.update(id=rid, address=row["address"] if row else "",
                    expected_created_at=row["created_at"] if row else None,
                    expected_revision=record_retry.revision(row) if row else None)
        if not row:
            item["reason"] = "记录不存在"
        items.append(item)
    return dict(ok=True, mode=MODE, items=items, max_workers=batch_retry.MAX_WORKERS)


def prepare(items, budget):
    """返回(params, accepted物理ID, skipped)，只准备内存Ticket，不领取记录。"""
    budget = _budget(budget)
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError("请提交复核记录和对应的版本")
    ids = batch_retry._ids([item.get("id") for item in items])
    rows = store.records_by_ids(ids)
    seen, jobs, accepted, skipped = set(), [], [], []
    for item in items:
        rid = item["id"]
        reason = ""
        row = rows.get(rid)
        if rid in seen:
            reason = "重复的记录 ID，仅处理第一项"
        elif row is None:
            reason = "记录不存在"
        elif not item.get("expected_created_at") or not item.get("expected_revision"):
            reason = "缺少记录版本，请重新确认复核"
        elif (item["expected_created_at"] != row["created_at"]
              or item["expected_revision"] != record_retry.revision(row)):
            reason = "该记录已变化，请刷新后重新确认复核"
        else:
            decision = plan_row(row, budget)
            if not decision["eligible"]:
                reason = decision["reason"]
        seen.add(rid)
        if reason:
            skipped.append(dict(id=rid, reason=reason))
            continue
        city, state = record_retry.location_context(row)
        ticket = recovery.Ticket(row, None, explicit=True, mode=MODE, attempt_id=uuid.uuid4().hex)
        jobs.append(dict(city=city, state=state, source=row["source"],
                         price_min=budget[0], price_max=budget[1], workers=1, target=1,
                         scope="city", _retry_phase="listing", _retry_ticket=ticket))
        accepted.append(rid)
    params = dict(_retry_items=jobs, workers=min(batch_retry.MAX_WORKERS, len(jobs)),
                  target=len(jobs), source=",".join(dict.fromkeys(job["source"] for job in jobs)),
                  city="", state="", scope="city", price_min=budget[0], price_max=budget[1],
                  _legacy_review=True)
    return params, accepted, skipped
