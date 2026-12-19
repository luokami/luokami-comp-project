"""只采用已匹配楼体上的视觉证据。可选的同址检索只能提示疑点，不能单独判定有无商户。"""
import os
import re

from ..addrutil import listing_parts, same_building, without_unit
from ..lease_policy import office_use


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
_PUBLIC_ACCESS = re.compile(r"对外营业|营业时间|营业牌|营业中|营业厅|顾客入口|顾客通道|客户接待|接待顾客|"
                            r"对外接待|接待标识|到店(?:办理|服务)|(?:顾客|客户)(?:专用|专属)?(?:通道|入口|服务中心)|"
                            r"供客户.{0,8}(?:预约|办理)|"
                            r"\b(?:opening hours|business hours|office hours|hours(?=\s*[:：])|"
                            r"reception this way|open now|walk[ -]?ins?(?: welcome)?|"
                            r"(?:customer|client)s? (?:entrance|access|reception|check[ -]?in(?: desk)?|"
                            r"service (?:counter|desk)))\b", re.I)
_OFFICE_COMPANY = re.compile(
    r"(?:[a-z0-9][a-z0-9&.'’ -]*?\s+(?:insurance (?:agenc(?:y|ies)|broker(?:age|s)?)|"
    r"engineering|architect(?:s|ure)?|accounting|accountants?|consulting)"
    r"(?:[, ]+(?:llc|inc\.?|ltd\.?|corp\.?|pllc))?|"
    r"[\u4e00-\u9fff]{2,}(?:保险代理|保险经纪|工程咨询|建筑设计|会计师事务所|财务咨询))", re.I)
_OFFICE_LAYOUT = re.compile(r"办公(?:入口|楼入口|门|窗)|统一.{0,8}(?:入口|门)|门廊|玻璃门|窗格|"
                            r"\b(?:glass doors?|main entrance|central entrance|double doors?|"
                            r"lobby|windows?|portico|columns?)\b", re.I)
_USE_DOUBT = re.compile(
    r"便利店|超市|商店|餐馆|餐饮|汽车维修|商户入口|营业门面|仓储|工业用途|商住|混用|非办公|旧招牌|"
    r"(?:疑似|可能|似乎|看似|疑有|似有).{0,12}(?:商户|经营|营业|店|服务)|"
    r"(?:招牌|标牌|标识).{0,12}(?:看不清|无法辨认|不明|不清|模糊|难以辨认)|"
    r"(?:看不清|无法辨认|不明|不清|模糊|难以辨认).{0,12}(?:招牌|标牌|标识)|"
    r"(?-i:\bOPEN\b)(?!\s+(?:PLAN|OFFICE|LAYOUT|COURTYARD)\b)|"
    r"(?:招牌|标牌|写有|写着|sign|reads|says).{0,12}\bopen\b(?!\s+(?:plan|office)\b)|"
    r"\b(?:storefronts?|auto repair|car rental|physicians?|veterinar\w*|church(?:es)?|"
    r"unreadable (?:sign|signage)|(?:sign|signage).{0,12}unreadable)\b", re.I)
_NEGATED_USE = re.compile(
    r"(?:未见|未发现|未看到|没有|无|\bno\b|\bwithout\b)\s*"
    r"(?:(?:明显|任何|可见|明确|首层|楼下|的|visible|obvious|any|signs? of|evidence of|a|an)\s*)*"
    r"(?:\bretail (?:store|shop)s?\b|" + _SERVICE.pattern + "|" + _NONOFFICE.pattern + "|" + _PUBLIC_ACCESS.pattern
    + "|" + _USE_DOUBT.pattern + r")", re.I)
_WRONG_SCOPE = re.compile(r"邻楼|对街|归属不[明清]|\bneighbor(?:ing)?\b|across the street", re.I)


def office_listing_verified(details):
    """只采用选中挂牌/套间的明确办公用途，历史人审通过不等于用途补证。"""
    if not isinstance(details, dict) or details.get("conflicts"):
        return False
    terms = details.get("terms", details)
    if not isinstance(terms, dict) or terms.get("conflicts"):
        return False
    label = terms.get("use_type")
    return (terms.get("office_status") == "office" and isinstance(label, str)
            and not re.search(r"\b(?:non|not)[ -]+offices?\b", label, re.I)
            and office_use(label) == "office")


def _use_concern(text):
    # 否定只作用于紧邻的一个用途，不能把“未见商铺，但有诊所”整句当作无冲突。
    text = re.sub(r"(?<=[\u4e00-\u9fff])(?=[a-zA-Z])|(?<=[a-zA-Z])(?=[\u4e00-\u9fff])", " ", text)
    text = text.replace("咖啡色", "棕色")
    remaining = _NEGATED_USE.sub("", text)
    return any(pattern.search(remaining) for pattern in (_SERVICE, _NONOFFICE, _PUBLIC_ACCESS, _USE_DOUBT))


def _name_corroborated(name, fields):
    """名字须完整出现于同一项正面观察，不能跨字段拼接或采用否定/模糊描述。"""
    for field in fields:
        for clause in re.split(r"[,，;；。.!?\n]", field):
            words = " ".join(re.findall(r"[a-z0-9\u4e00-\u9fff]+", clause.lower()))
            if (" " + name + " " not in " " + words + " " or _UNCLEAR.search(clause)
                    or _STALE.search(clause) or re.search(
                        r"没有|不是|并非|未见|未看到|已搬离|搬走|\b(?:no|not|none|unknown)\b", clause, re.I)):
                continue
            return True
    return False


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


_GROUND = re.compile(r"首层|底层|[一1][楼层]|楼下|临街|沿街|\b(?:ground|first|street)[ -](?:floor|level)\b", re.I)
_UPPER = re.compile(r"楼上|上层|高层|(?:[二三四五六七八九十]+|[2-9]|\d{2,})[楼层]|\b(?:upstairs|upper|second|third|\d+(?:nd|rd|th))\b", re.I)
_SHOP = re.compile(r"店铺|店面|商铺|铺面|营业门面|商店|门店|营业厅|便利店|超市|药店|咖啡店|咖啡馆|餐厅|"
                   r"\b(?:storefronts?|shops?|stores?|cafes?|restaurants?|supermarkets?)\b", re.I)
_NOT_CONFIRMED = re.compile(r"没有|未能|未看到|无(?:明显|任何|可见|明确|临街|沿街|零售|商业|独立|对外|首层|的|\s)*"
                            r"(?:营业|商铺|店铺|铺面|门店|店面|商店|便利店|超市|药店|咖啡店|咖啡馆|餐厅|顾客入口)|"
                            r"并非|不是|疑有|似有|或许|隔壁|旁边|对面|"
                            r"\b(?:no|not|without|possibly|possible|uncertain|vacant|obscured)\b", re.I)


def _storefront(text, sign, *, ground_field=False):
    """同一观察中须能定位首层和实际店面；楼上租客、楼名和同址检索均不构成此证据。"""
    if not isinstance(text, str):
        return ""
    on_ground = ground_field
    for clause in re.split(r"[,，。；;!?\n]", text):
        # 楼上或邻楼的后续描述不能借用首层上下文，直到重新指明目标首层。
        if _UPPER.search(clause) or _WRONG_SCOPE.search(clause):
            on_ground = False
            continue
        if _GROUND.search(clause):
            on_ground = True
        if not on_ground or any(pattern.search(clause) for pattern in (
                _STALE, _UNCLEAR, _INCONCLUSIVE, _NOT_CONFIRMED)):
            continue
        if (_SHOP.search(clause) or (_PUBLIC_ACCESS.search(clause) and
                                     (_SERVICE.search(clause) or _SERVICE.search(sign)))):
            return _text(clause)
    return ""


def assess(address, comparison, *, search_enabled=None, office_verified=False, matched_views=None):
    """外观匹配后，仅目标楼首层铺面可否决；其他经营线索和取景局限只保留提示。"""
    views = comparison.get("valid_views")
    if (comparison.get("conclusion") != "pass" or not isinstance(views, list)
            or not any(type(i) is int and i > 0 for i in views)):
        return {"status": "suspect", "reason": "缺少与挂牌匹配的目标楼街景"}
    report = comparison.get("business")
    if not isinstance(report, dict):
        report = {}
    view, score = report.get("view"), report.get("confidence")
    entry, ground, sign = (_text(report.get(k)) for k in ("entry", "ground", "sign"))
    trusted_views = views if matched_views is None else matched_views
    target = (type(view) is int and view > 0 and view in trusted_views
              and report.get("scope") == "target")
    confident = type(score) in (float, int) and 0.9 <= score <= 1
    evidence = {"view": view if target else None, "entry": entry, "ground": ground, "sign": sign}
    finding = report.get("ground_storefront")
    observation = report.get("storefront_evidence")
    checks = comparison.get("view_checks")
    features = [item.get("feature") for item in checks if isinstance(item, dict)
                and type(item.get("view")) is int and item["view"] > 0 and item["view"] in trusted_views
                and item.get("scene") == "facade"] if isinstance(checks, list) else []
    if target and confident:
        named = sign if not any(p.search(sign) for p in (_UPPER, _WRONG_SCOPE, _STALE, _UNCLEAR)) else ""
        proof = _storefront(report.get("ground"), named, ground_field=True)
        if finding == "present":
            proof = proof or _storefront(observation, named, ground_field=True)
        if not proof:
            proof = next((p for v in features if (p := _storefront(v, ""))), "")
        if proof:
            return dict(evidence, status="fail", ground_storefront="present",
                        storefront_evidence=proof, reason=f"目标楼首层有营业铺面 · {proof}")
    texts = [report.get("entry"), report.get("ground"), report.get("sign"), observation, *features]
    concern = any(_use_concern(v) or _WRONG_SCOPE.search(v) for v in texts if isinstance(v, str))
    # 其他楼层的服务、查不到商户及取景受限都不能单独决定首层有无店铺。
    name = " ".join(re.findall(r"[a-z0-9\u4e00-\u9fff]+", sign.lower()))
    company_only = (target and confident and not concern and _OFFICE_COMPANY.fullmatch(sign)
                    and _name_corroborated(name, (entry, ground)) and _OFFICE_LAYOUT.search(entry))
    warnings = []
    if not target or not confident or not ground or report.get("visibility_limited") or finding == "unknown":
        evidence["coverage"] = "partial"
        warnings.append("首层经营情况未完全核实")
    elif company_only:
        evidence["coverage"] = "company_sign_only"
        warnings.append("仅见普通公司标识，经营情况未完全核实")
    elif concern or finding == "present" or _UNCLEAR.search(ground):
        evidence["coverage"] = "unconfirmed"
        warnings.append("经营线索尚不能确认首层有营业铺面")
    evidence["ground_storefront"] = "absent" if not warnings and finding == "absent" else "unknown"
    evidence["storefront_evidence"] = _text(observation)
    search = _search(address, search_enabled)
    evidence["search"] = search
    if search == "unavailable":
        warnings.append("同址检索未完成")
    if search == "possible_service":
        warnings.append("发现同址服务线索，楼层与门面未证实")
    if warnings:
        evidence["warning"] = " · ".join(warnings)
    return dict(evidence, status="pass", reason=" · ".join(["街景匹配，未确认首层有营业铺面", *warnings]))
