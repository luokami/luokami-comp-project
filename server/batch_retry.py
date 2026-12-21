"""按用户确认的物理 ID 生成重试任务，不在预览或启动时领取记录。"""
from . import record_retry, store


MAX_WORKERS = 6


def _ids(values):
    # 拒绝 True、浮点数和数字字符串，避免误选 ID 1 等记录。
    if not isinstance(values, list) or not values or any(
            type(v) is not int or not 0 < v < 2**63 for v in values):
        raise ValueError("请选择有效的记录 ID，必须为正整数")
    return list(dict.fromkeys(values))


def plan(ids):
    ids = _ids(ids)
    rows = store.records_by_ids(ids)
    items = []
    for rid in ids:
        row = rows.get(rid)
        item = record_retry.plan(row)
        if row:
            item.update(address=row["address"], expected_created_at=row["created_at"],
                        expected_revision=record_retry.revision(row))
        else:
            item.update(address="", expected_created_at=None, expected_revision=None, reason="记录不存在")
        items.append(dict(item, id=rid))
    return dict(ok=True, items=items, max_workers=MAX_WORKERS)


def _prepare_one(row, item):
    if not row:
        raise ValueError("记录不存在")
    if not item.get("expected_created_at") or not item.get("expected_revision"):
        raise ValueError("缺少记录版本，请重新确认重试")
    if (item["expected_created_at"] != row["created_at"]
            or item["expected_revision"] != record_retry.revision(row)):
        raise ValueError("该记录已变化，请刷新后重新确认重试")
    # 仅缺少历史预算时允许补填，不能覆盖其他记录原有的预算。
    budget = None
    if record_retry.plan(row)["requires_budget"]:
        budget = [item.get("price_min"), item.get("price_max")]
        if not record_retry.valid_budget(budget):
            raise ValueError("历史记录缺少原预算，请填写有效预算，0≤最低月租<最高月租")
    return record_retry.prepare(row, budget)["params"]


def prepare(items):
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError("请提交重试记录和对应的版本")
    ids = _ids([item.get("id") for item in items])
    rows = store.records_by_ids(ids)
    seen = set()
    jobs, accepted, skipped = [], [], []
    for item in items:
        rid = item["id"]
        if rid in seen:
            skipped.append(dict(id=rid, reason="重复的记录 ID，仅处理第一项"))
            continue
        seen.add(rid)
        try:
            job = _prepare_one(rows.get(rid), item)
        except ValueError as exc:
            skipped.append(dict(id=rid, reason=str(exc)))
            continue
        jobs.append(job)
        accepted.append(rid)
    params = dict(_retry_items=jobs, workers=min(MAX_WORKERS, len(jobs)), target=len(jobs),
                  source=",".join(dict.fromkeys(job["source"] for job in jobs)),
                  city="", state="", scope="city")
    return params, accepted, skipped
