"""仅图片不足的待重试记录可由人工确认街景替代张数要求，其他核查不变。"""
from copy import deepcopy
from datetime import datetime
from pathlib import Path
import re

from . import config, excel_export, photo_policy, record_retry, store
from .steps import business_check
from .lease_policy import office_use


def revision(row):
    quality = dict(row["quality"])
    quality.pop("email_trace", None)
    return record_retry.revision(dict(row, quality=quality))


def photo_shortage(row):
    return (row.get("conclusion") == "待重试" and not row.get("reviewed")
            and bool(re.fullmatch(r"合格图片不足\d+张（现有\d+张），待补图后再通过", (row.get("notes") or "").strip()))
            and record_retry._passed(row.get("step3")))


USE_INCOMPLETE = "办公用途或可租套间范围未核实"
USE_UNVERIFIED = "已完成照片和街景核查，仍缺独立办公室用途证据"


def use_pending(row):
    """仅允许人审补充用途判断，保留挂牌中明确的排除项。"""
    q = record_retry._object(row.get("quality"))
    terms = record_retry._object(q.get("terms"))
    status = terms.get("office_status") or q.get("office_status")
    label = terms.get("use_type") or q.get("use_type")
    return (status in ("review", "unknown") and q.get("office_status") != "exclude"
            and terms.get("office_visual_verified") is not True
            and office_use(label) != "exclude"
            and q.get("availability") != "unavailable" and not record_retry.saved_rejection(row))


def blocker(row):
    if (row.get("conclusion") != "不通过" and not photo_shortage(row)) or row.get("reviewed"):
        return "仅支持尚未人工判定的街景存疑不通过记录"
    if store._quality_dict(row.get("price_check")).get("manual"):
        return "原淘汰记录已被人工修改，请先重新核查"
    q = row.get("quality") or {}
    problem = record_retry.saved_rejection(row)
    if problem:
        return problem
    terms = q.get("terms") or {}
    if row.get("notes") == USE_INCOMPLETE and not record_retry._passed(row.get("step1")):
        return "原核查停在挂牌阶段，需先补核报价、套间、地址、街景及公司数，不能仅确认用途通过"
    if not record_retry._passed(row.get("step1")):
        return "挂牌或报价核查未通过"
    if not record_retry._passed(row.get("step2")):
        return "地址核查未通过"
    # 复用重试计划对原挂牌、预算、套间和地址绑定的完整检查，不把记录改成待重试。
    plan = record_retry.plan(dict(row, conclusion="待重试"))
    if plan.get("phase") != "verify34":
        return plan.get("reason") or "原挂牌、预算、面积或地址证据不完整，请先重试核查"
    if q.get("office_status") == "exclude" or q.get("availability") == "unavailable":
        return "办公室用途或可租状态不符"
    if office_use(terms.get("use_type") or q.get("use_type")) == "exclude":
        return "挂牌用途明确不符合独立办公室条件"
    if not (terms.get("office_status") == "office" or terms.get("office_visual_verified") is True
            or use_pending(row)):
        return "缺少独立办公室用途证据，不能只凭同楼确认通过"
    v = q.get("verification") or {}
    if not isinstance(v, dict) or any(not row.get(k) or v.get(k) != row[k] for k in ("address", "listing_url")):
        return "原核查证据不属于当前地址和挂牌"
    street = v.get("street") or {}
    if not isinstance(street, dict) or not isinstance(street.get("detail") or {}, dict):
        return "原街景证据结构无效"
    from .pipeline import _street_conflict
    conflict = _street_conflict(row["address"], street)
    saved_business = street.get("business") or {}
    if (conflict or street.get("status") == "fail" or not isinstance(saved_business, dict)
            or saved_business.get("status") == "fail" or saved_business.get("ground_storefront") == "present"):
        return conflict or "原街景或经营核查存在明确冲突"
    d = v.get("duplicates") or {}
    count = record_retry.company_count(row.get("step4"))
    if (not isinstance(d, dict) or d.get("status") != "pass" or count is None or count > 5
            or row["step4"] != "pass：" + str(d.get("message", ""))):
        return "缺少同址公司数不超过 5 家的有效查重结果"
    biz = q.get("business") or {}
    if photo_shortage(row) and (street.get("status") != "pass" or
            row["step3"][5:] != street.get("message") or biz.get("status") != "pass"):
        return "缺少与本次记录一致的街景或经营核查通过证据，请先重试"
    if (biz.get("ground_storefront") == "present" or
            (biz and biz.get("status") != "pass" and not (
                biz.get("status") == "suspect" and biz.get("reason") == "缺少挂牌原图，不能确认同楼经营状态"))):
        return "原经营核查有疑点或首层存在营业铺面"
    return ""


def prepare(row, names, *, independent_office=False, no_storefront=False):
    reason = blocker(row)
    if reason:
        raise ValueError(reason)
    if independent_office is not True or no_storefront is not True:
        raise ValueError("请分别确认独立办公室用途和目标楼首层无营业铺面")
    if (not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names)
            or len(set(names)) != len(names)):
        raise ValueError("请至少勾选一张能确认同楼的街景")
    paths = {Path(p).name: p for p in row["screenshots"] if excel_export.is_street_photo(Path(p).name)}
    root = Path(config.SHOTS_DIR).resolve()
    for name in names:
        if name not in paths:
            raise ValueError("只能选择本条记录已有的街景")
        path = Path(paths[name])
        if path.is_symlink() or path.resolve().parent != root or not path.is_file():
            raise ValueError("所选街景文件不可用，请重新查看图片")
    quality = deepcopy(row["quality"])
    verification = quality["verification"]
    quality["manual_street"] = dict(
        independent_office=True, no_storefront=True,
        previous_use_pending=use_pending(row),
        checked_at=datetime.now().astimezone().isoformat(timespec="seconds"), selected=names,
        previous_step3=row["step3"], previous_notes=row["notes"], previous_business=quality.get("business"),
        previous_street=verification.get("street"), previous_choices=quality.get("street_export"))
    quality["street_export"] = {name: name in names for name in paths}
    views = list(range(1, len(names) + 1))
    detail = dict(conclusion="pass", verification_method="manual", matched_views=views,
                  valid_views=views, view_files={str(i): paths[n] for i, n in enumerate(names, 1)})
    business = quality.get("business")
    if not business or business.get("status") != "pass":
        business = business_check.assess(row["address"], detail, search_enabled=False,
                                         office_verified=True, matched_views=views)
        if business.get("status") != "pass":
            raise ValueError("经营核查未通过")
        business["verification_method"] = "manual"
        quality["business"] = business
    message = f"人工确认独立办公室及同楼，选中 {len(names)} 张街景，确认目标楼首层无营业铺面"
    verification["street"] = dict(status="pass", message=message, screenshot=paths[names[0]],
                                  extra_shots=[paths[n] for n in names[1:]], detail=detail, business=business)
    quality.pop("photo_incomplete", None)
    candidate = dict(row, quality=quality, conclusion="通过")
    valid = photo_policy.approval_photos(candidate)
    if not set(names).issubset({Path(p).name for p in valid}):
        raise ValueError("所选街景含重复、损坏或无法核实归属的图片，请重新勾选")
    # 人工逐项确认后，一张有效同楼图即可；不改变自动核查的三图门槛。
    # 沿用人工补足图片证据标记，避免导出时再次强制补图或消耗识图额度。
    if photo_shortage(row) or len(valid) < photo_policy.MIN_APPROVAL_PHOTOS:
        quality["manual_street"]["photo_shortage_confirmed"] = True
    return quality, message
