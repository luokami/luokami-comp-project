"""只采用已匹配楼体上的视觉证据。可选的同址检索只能提示疑点，不能单独判定有无商户。"""
import os
import re

from ..addrutil import listing_parts, same_building, without_unit


_SERVICE = re.compile(
    r"\b(?:counsel(?:ing|ling)|psycholog\w*|psychotherap\w*|therap\w*|mental health|"
    r"behavioral health|dental|dentists?|dentistry|clinics?|pharmac(?:y|ies)|urgent care|"
    r"hospitals?|medical|healthcare|optometr\w*|orthodont\w*|chiropract\w*|pediatr\w*|"
    r"law (?:offices?|firms?)|lawyers?|attorneys?|legal services|cafe|coffee|restaurant|"
    r"salon|store|shop|retail|bank|fitness|gyms?|yoga|pilates|spa|hotel|daycare|boutique|"
    r"bakery|barber|massage)\b|店铺|店面|商铺|门店|零售|医院|医疗|诊所|门诊|牙科|口腔|"
    r"药房|药店|心理咨询|心理治疗|康复|律师|律所|法律服务|健身|瑜伽|普拉提|按摩|"
    r"餐厅|餐饮|咖啡|酒店|银行|美容|理发", re.I)
_STALE = re.compile(r"\b(?:permanently closed|formerly|relocated|moved to|for lease|for sale|"
                    r"nearby|next door|across (?:from|the street))\b", re.I)
_UNCLEAR = re.compile(r"不清|不明|无法|不确定|看不|未知|看不到|无法辨认|疑似|可能|邻楼|对街|"
                      r"已搬|旧招牌|已关闭|unknown|unclear|not visible|^n/?a$|^none$", re.I)
_NONOFFICE = re.compile(r"仓库|厂房|住宅|公寓|混合用途|\b(?:warehouses?|industrial|residential|"
                        r"apartments?|mixed.use)\b", re.I)
_INCONCLUSIVE = re.compile(
    r"招租|出租|出售|空置|已停业|未营业|未见|未发现|无.{0,8}(?:商户|营业|经营|服务)|遮挡|"
    r"\b(?:available|vacant|closed|for rent|to let|not open|no evidence|no sign)\b", re.I)
_PUBLIC_ACCESS = re.compile(r"对外营业|营业时间|营业牌|营业中|顾客入口|接待顾客|"
                            r"\b(?:opening hours|business hours|open now|walk.ins welcome)\b", re.I)


def _same_address_service(item, address):
    """忽略搜索排名、模糊位置与周边商户。门牌、街名、城市、州须落在同一地址内。"""
    if not isinstance(item, dict):
        return False
    title = str(item.get("title") or "")
    detail = str(item.get("address") or item.get("snippet") or "")
    category = str(item.get("category") or "")
    if not _SERVICE.search(title + " " + category) or _STALE.search(title + " " + detail):
        return False
    parts = listing_parts(address)
    if not parts:
        return False
    street, city, state, _ = parts
    # 允许网页省略逗号、使用缩写或写出不同的房号。不能拿隔壁的同名路或其他邮编佐证。
    number = re.escape(street[0])
    pattern = (rf"(?<![\w-])({number}\s+[^;|\n]{{1,100}}?)[,\s]+"
               rf"{re.escape(city)}[,\s]+{re.escape(state)}\b(?:\s+(\d{{5}}))?")
    for match in re.finditer(pattern, detail[:1200], re.I):
        candidate = f"{match[1]}, {city}, {state} {match[2] or ''}".strip()
        if same_building(address, candidate):
            return True
    return False


def _search(address, enabled=None):
    """每条视觉合格记录至多一轮。未启用时不联网，不保存原始搜索摘要。"""
    if enabled is None:
        enabled = os.getenv("BUSINESS_SERPER_ENABLED", "").strip().lower() in ("1", "true", "yes")
    if enabled is not True:
        return "disabled"
    from . import serper_enrich
    if not listing_parts(address):
        return "unavailable"
    query = " ".join(without_unit(address).replace('"', ' ').split())[:180]
    try:
        data, code = serper_enrich._post_search(f'"{query}" (business OR clinic OR counseling OR store)')
    except Exception:
        return "unavailable"
    if code != 200 or not serper_enrich._valid_search(data):
        return "unavailable"
    places = data.get("places") or []
    if not isinstance(places, list):
        return "unavailable"
    if any(_same_address_service(item, address) for item in data["organic"] + places):
        return "possible_service"
    return "no_match"


def _text(value):
    return " ".join(value.split())[:120] if isinstance(value, str) else ""


def assess(address, comparison, *, search_enabled=None):
    """只在同楼比对成功后执行。任一关键证据不完整便保留待核查。"""
    report = comparison.get("business")
    if comparison.get("conclusion") != "pass" or not isinstance(report, dict):
        return {"status": "suspect", "reason": "缺少与挂牌同楼的经营状态证据"}
    view, score = report.get("view"), report.get("confidence")
    if (type(view) is not int or view < 1 or view not in comparison.get("valid_views", [])
            or report.get("scope") != "target" or type(score) not in (float, int)
            or not 0.9 <= score <= 1):
        return {"status": "suspect", "reason": "商户归属或目标楼用途证据不足"}
    use = report.get("use")
    entry, ground, sign = (_text(report.get(k)) for k in ("entry", "ground", "sign"))
    evidence = {"view": view, "entry": entry, "ground": ground, "sign": sign}
    # 模型给出的类别必须有现场文字和布局两方面的依据。公司名或空房招租均不算营业证据。
    ambiguous = any(_UNCLEAR.search(v) or _STALE.search(v) or _INCONCLUSIVE.search(v)
                    for v in (entry, ground, sign))
    service = (use == "service" and _SERVICE.search(sign)
               and (_SERVICE.search(ground) or _PUBLIC_ACCESS.search(ground)))
    other = use == "other" and _NONOFFICE.search(sign) and _NONOFFICE.search(ground)
    if (service or other) and not ambiguous:
        return dict(evidence, status="fail", reason=f"同楼存在经营或非办公用途标识 · {sign} · {ground}")
    if (use != "office" or ambiguous or sign or len(entry) < 6 or len(ground) < 6 or entry == ground
            or any(_NONOFFICE.search(v) or _SERVICE.search(v) or _PUBLIC_ACCESS.search(v)
                   for v in (entry, ground))):
        return dict(evidence, status="suspect", reason="首层办公布局、入口或经营状态未核实")
    search = _search(address, search_enabled)
    evidence["search"] = search
    if search == "unavailable":
        return dict(evidence, status="suspect", reason="已启用的同址商户检索未完成")
    if search == "possible_service":
        return dict(evidence, status="suspect", reason="同址检索发现对外服务线索，待补证")
    scope = "仅视觉核实" if search == "disabled" else "同址检索未发现匹配线索"
    return dict(evidence, status="pass", reason=f"纯办公外观 · {scope} · {entry} · {ground}")
