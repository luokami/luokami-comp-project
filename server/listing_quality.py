"""Evidence for one listing. A populated field is not a verification result."""
import math
import re
from datetime import datetime
from threading import Lock

from . import addrutil, store
from .lease_policy import lease_fields
from .steps import broker_directory, cross_lookup
from .steps.contact_quality import has_direct_contact, identity, same_agent
from .terms_quality import assess_terms


def standard_matches(requested, returned, expected_unit=""):
    """Smarty 用 City ST ZIP，挂牌通常用 City, ST ZIP。二者按同一格式比较。"""
    unit = (expected_unit or addrutil.unit_key(requested)).casefold()
    if unit != addrutil.unit_key(returned):
        return False
    if addrutil.same_building(requested, returned):
        return True
    # 仅用于 USPS 返回值。邮政城市名可与挂牌不同，但完整街址、州、
    # 双方明确提供的五位邮编及套间必须完全吻合，不能用于跨来源匹配。
    left, right = addrutil.listing_parts(requested), addrutil.listing_parts(returned)
    return bool(left and right and left[0] == right[0] and left[2] == right[2]
                and left[3] and left[3] == right[3])


def selected_range_building(address, space):
    """区间挂牌只能采用套间原文明确写出的端点门牌。"""
    parts = addrutil.listing_parts(address)
    if not parts or not re.fullmatch(r"\d+-\d+", parts[0][0]):
        return ""
    location = addrutil.CITY_STATE_ZIP.search(address)
    tail = address[location.start():]
    for number in parts[0][0].split("-"):
        concrete = re.sub(r"^\d+-\d+", number, address)
        expected = addrutil.listing_parts(concrete)
        # 用规范化完整街址核对原文，忽略后续独立的套间描述。
        name = str(space.get("name") or "")
        tokens = name.split()
        for end in range(2, len(tokens) + 1):
            remaining = " ".join(tokens[end:]).strip()
            if remaining and not re.fullmatch(
                    r"(?i)(?:(?:available\s+)?space\s+\d+|(?:suite|ste\.?|unit)\s*#?[\w-]+)", remaining):
                continue
            proposed = " ".join(tokens[:end]) + tail
            if addrutil.listing_parts(proposed) == expected:
                return concrete
    return ""


def space_unit(space):
    name = str(space.get("name") or "").strip()
    name = re.sub(r"(?i)(\b(?:ste\.?|suite)\s+#?\w+)\s*-\s*spec(?: suite)?$", r"\1", name)
    return addrutil.unit_key(name) or (name.casefold() if re.fullmatch(r"\d+[A-Za-z]?", name) else "")


def confirmed_building(space, address, campus=False):
    street = space.get("building_address")
    if space.get("building_unverified") or (campus and not street):
        return False
    return not street or addrutil.same_building(street, address)


class Observations:
    """Keep public card evidence even when the producer suppresses a duplicate."""
    def __init__(self):
        self.lock = Lock()
        self.cards = {}

    def observe(self, card, source):
        address = card.get("address", "")
        unit = addrutil.unit_key(address)
        if not unit and addrutil.without_unit(address) != address.strip(" ,"):
            return
        spaces = card.get("spaces") or []
        units = {space_unit(space) for space in spaces
                 if confirmed_building(space, address, card.get("is_campus"))}
        if unit:
            units = {unit} if not spaces or unit in units else set()
        with self.lock:
            for number in units - {""}:
                qualified = address if unit else f"{address}, Suite {number}"
                entries = self.cards.setdefault(store.listing_key(qualified), {})
                entries[source, card.get("listing_url", "")] = dict(card, source=source, address=qualified)

    def matches(self, address, source):
        key = store.listing_key(address)
        with self.lock:
            entries = list(self.cards.get(key, {}).values())
        return [c for c in entries if c["source"] != source
                and addrutil.same_listing(address, c["address"])]

    def retain_buildings(self, addresses):
        """换城后仅保留尚未完成的楼栋证据，后续仍按房号、邮编核对。"""
        buildings = {store.listing_key(addrutil.without_unit(addr)) for addr in addresses}
        with self.lock:
            self.cards = {key: entries for key, entries in self.cards.items()
                          if key.split("|unit:", 1)[0] in buildings} if buildings else {}


def positive(value):
    return type(value) in (float, int) and math.isfinite(value) and value > 0


def _identity_conflict(current, incoming):
    """检查名片明确给出的公司与执照，不能仅凭同名写入另一人的电话。"""
    companies, licenses = set(), set()
    place = addrutil.CITY_STATE_ZIP.search(current.get("address") or incoming.get("address") or "")
    city = place[1] if place else current.get("city") or incoming.get("city") or ""
    state = place[2].upper() if place else (current.get("state") or incoming.get("state") or "").upper()
    for row in (current, incoming):
        suffix = re.search(r"[（(](.*)[）)]\s*$", row.get("agent") or "")
        for firm in (row.get("company"), row.get("brokerage"), suffix[1] if suffix else ""):
            if firm:
                branch_state = broker_directory.company_branch_state(firm)
                if state and branch_state and state != branch_state:
                    return True
                companies.add(broker_directory._company(firm, city, state) or broker_directory._company_words(firm))
        if row.get("broker_license"):
            licenses.add(re.sub(r"^(?:CA )?(?:DRE )?", "", str(row["broker_license"]).upper().strip()))
    return len(companies) > 1 or len(licenses) > 1


def provenance(row, kind):
    return {"source": row.get("source", ""), "url": row.get("listing_url", ""), "kind": kind}


class Evidence:
    def __init__(self, card):
        self.card = card
        self.origins = {field: provenance(card, "挂牌") for field in ("agent", "phone", "email")
                        if card.get(field)}
        self.raw_card = card.get("raw_price") or card.get("price") or ""
        self.card_price = card.get("price") or ""
        self.card_agent = card.get("agent") or ""
        self.detail_price = ""
        self.terms = {}
        self.conflicts = []
        self.comparisons = []
        self.spaces = []
        self.contact_warnings = []
        self.broker_context = {}
        self.quote_warnings = list(card.get("terms_warnings") or [])
        self.address_status = "仅挂牌"
        self.unit = addrutil.unit_key(card.get("address", ""))
        self.attempts = []
        self.smarty_checks = []
        self.business = None
        self.supplements = []

    def merge_detail(self, info):
        # CBRE 搜索页只列一位联系人，详情页可能由同挂牌另一位经纪人负责。
        c = self.card
        if info.get("identity_conflict"):
            self.broker_context = {"agent": c.get("agent", ""), "identity_conflict": True}
            self.contact_warnings.append("挂牌联系人身份或号码冲突，停止自动补采")
            return
        if (broker_directory._key(c.get("agent")) == broker_directory._key(info.get("agent"))
                and c.get("agent") and _identity_conflict(c, info)):
            self.broker_context = {"agent": c["agent"], "identity_conflict": True}
            self.contact_warnings.append("挂牌联系人公司或执照冲突，停止自动补采")
            return
        if (c.get("source") == "cbre" and info.get("contact_verified_card")
                and c.get("agent") and not same_agent(c["agent"], info.get("agent"))
                and not c.get("phone") and not c.get("email")
                and has_direct_contact(info.get("agent"), info.get("phone"), info.get("email"))):
            self.contact_warnings.append(f"列表仅列出 {c['agent']}，采用同一挂牌详情页的完整经纪人名片")
            for key in ("agent", "phone", "email"):
                c[key] = info.get(key) or ""
                if c[key]:
                    self.origins[key] = provenance(c, "挂牌详情")
            for key in ("profile_url", "broker_url", "brokerage", "company"):
                c.pop(key, None)
            return
        if (c.get("agent") and broker_directory._key(c["agent"]) == broker_directory._key(info.get("agent"))
                and not _identity_conflict(c, info)):
            if (not same_agent(c["agent"], info.get("agent")) and c.get("phone") and info.get("phone")
                    and not cross_lookup.matching_channel({"phone": c["phone"]}, {"phone": str(info["phone"])})):
                self.broker_context = {"agent": c["agent"], "identity_conflict": True}
                self.contact_warnings.append("挂牌联系人电话或分机冲突，停止自动补采")
                return
            info = dict(info, agent=c["agent"])
        self.merge(info, "挂牌详情", external=False)

    def prepare_contact(self, detail):
        """只在本地核对经纪人身份，保留断点重试时补联需要的证据。"""
        c = self.card
        if (self.broker_context.get("identity_conflict") or not c.get("agent")
                or (c.get("phone") and c.get("email"))):
            return
        query = dict(c)
        place = addrutil.CITY_STATE_ZIP.search(c.get("address") or "")
        city = place[1] if place else c.get("city") or ""
        state = place[2].upper() if place else (c.get("state") or "").upper()
        if broker_directory._key(c["agent"]) == broker_directory._key(detail.get("agent")):
            if _identity_conflict(c, detail):
                self.contact_warnings.append("经纪人名片公司或执照冲突，未自动补全")
                self.broker_context = {"agent": c["agent"], "identity_conflict": True}
                return
            for k in ("brokerage", "broker_url", "profile_url", "company", "broker_license"):
                if detail.get(k):
                    if (query.get(k) and query[k] != detail[k]
                            and (k not in ("brokerage", "company")
                                 or not broker_directory.same_company(query[k], detail[k], city, state))):
                        self.contact_warnings.append("经纪人名片归属冲突，未自动补全")
                        self.broker_context = {"agent": c["agent"], "identity_conflict": True}
                        return
                    query[k] = detail[k]
        self.broker_context = {k: query[k] for k in ("agent", "brokerage", "broker_url", "company", "broker_license")
                               if query.get(k)}
        if query.get("profile_url"):
            from .steps.contact_quality import _profile_url, _site
            try:
                profile = _profile_url(query["profile_url"], _site(c.get("listing_url") or ""))
            except (AttributeError, TypeError, ValueError):
                profile = ""
            if profile:
                self.broker_context["profile_url"] = profile
        return query

    def supplement_public(self, detail, cache, stopped):
        from . import email_enrich
        if stopped():
            return
        query = self.prepare_contact(detail)
        if not query:
            return
        c = self.card
        if not (query.get("source") == "cbre" or any(query.get(k) for k in
                ("brokerage", "broker_url", "profile_url", "company")) or re.search(r"[（(]", c["agent"])):
            return
        try:
            member = email_enrich.association_contact(query, cache, stopped)
            if stopped() or member["status"] == "stopped":
                return
            if member["status"] == "conflict":
                self.broker_context["identity_conflict"] = True
                self.contact_warnings.append("协会名录同名或联系方式冲突，未自动补全")
                return
            if member["status"] == "hit":
                if self.merge(member, member["kind"]):
                    self.attempts.append(member["kind"] + " 已补充")
                if c.get("email") and c.get("phone"):
                    return
                query.update(phone=c.get("phone", ""), email=c.get("email", ""))
            elif member["status"] == "unavailable":
                self.attempts.append("协会名录暂不可用")
            if stopped():
                return
            found = broker_directory.lookup_broker(query, cache=cache)
            if broker_directory.phone_conflict(query, found):
                self.broker_context["identity_conflict"] = True
                self.contact_warnings.append("经纪公司官网与挂牌电话不一致，未自动补全")
                return
            status = "已补充" if found and self.merge(found, "经纪公司官网") else "无可确认的新增联系方式"
        except Exception as exc:
            status = f"未完成（{type(exc).__name__}）"
        self.attempts.append(f"经纪公司官网 {status}")

    def merge(self, info, kind, *, external=True):
        if self.broker_context.get("identity_conflict"):
            return False
        before = {k: self.card.get(k) for k in ("agent", "phone", "email")}
        if self.card.get("agent") and info.get("agent") and not cross_lookup.same_agent(
                self.card["agent"], info["agent"]):
            self.contact_warnings.append(f"{kind}经纪人不一致，未合并联系方式")
            return False
        if _identity_conflict(self.card, info) or _identity_conflict(self.broker_context, info):
            self.broker_context.update(agent=self.card.get("agent", ""), identity_conflict=True)
            self.contact_warnings.append(f"{kind}公司或执照不一致，未合并联系方式")
            return False
        for key, label in (("phone", "电话"), ("email", "邮箱")):
            if before[key] and info.get(key) and not cross_lookup.matching_channel(
                    {key: before[key]}, {key: str(info[key])}):
                self.contact_warnings.append(f"{kind}{label}与已有值不同，保留原值")
                if key == "email" or external:
                    self.broker_context.update(agent=self.card.get("agent", ""), identity_conflict=True)
                    return False
        if not cross_lookup.merge_contact(self.card, info, cross_source=external):
            return False
        for field, value in before.items():
            if self.card.get(field) and not value:
                self.origins[field] = provenance(info if external else self.card, kind)
        return True

    def assess(self, space=None):
        self.terms = assess_terms(self.card, space)
        if space:
            self.unit = self.unit or space_unit(space)

    def record_space(self, space, terms):
        self.spaces.append({"name": space.get("name"), "raw_price": terms["raw_price"],
                            "monthly": terms["base_monthly"], "area": terms["area_sf"],
                            **{k: terms[k] for k in ("available_date", "availability", "office_status",
                                                     "use_type", "quoted_total_monthly", "total_rate")},
                            "building_address": space.get("building_address"),
                            "building_unverified": bool(space.get("building_unverified")),
                            "conditions": terms["conditions"], "introductory": terms["introductory"],
                            "issues": terms["issues"]})

    def compare(self, peers):
        """Never use another listing's price or area to qualify this listing."""
        base = self.terms.get("base_monthly")
        area = self.terms.get("area_sf")
        for peer in peers:
            identity = provenance(peer, "同套间")
            if any(all(row[k] == identity[k] for k in identity) for row in self.comparisons):
                continue
            saved = peer.get("quality") or {}
            if peer.get("spaces"):
                matches = [s for s in peer["spaces"] if self.unit and space_unit(s) == self.unit]
                if (len(matches) != 1 or not confirmed_building(
                        matches[0], peer.get("address"), peer.get("is_campus"))):
                    continue
                other = assess_terms(peer, matches[0])
            else:
                other = saved.get("terms") or assess_terms(peer)
            monthly, size = other.get("base_monthly"), other.get("area_sf")
            diffs = []
            if other.get("conflicts"):
                self.conflicts.append(f"{identity['source']} 同套间报价待核实：" + "、".join(other["conflicts"]))
            if positive(base) and positive(monthly) and abs(base - monthly) > 0.01:
                diffs.append("月租")
            if positive(area) and positive(size) and area != size:
                diffs.append("面积")
            if other.get("office_status") == "exclude" or re.search(
                    r"\b(?:retail|medical|dental|clinic|warehouse|industrial|restaurant|counseling)\b",
                    other.get("use_type") or "", re.I):
                diffs.append("办公用途")
            if other.get("availability") == "unavailable":
                diffs.append("可租状态")
            self.comparisons.append(dict(identity, raw_price=other.get("raw_price") or peer.get("price"),
                                         monthly=monthly, area=size, differences=diffs))
            if diffs:
                self.conflicts.append(f"{identity['source']} 同套间{'、'.join(diffs)}不一致")
            elif (not other.get("conflicts") and not saved.get("conflicts")
                  and peer.get("agent") and self.card.get("agent")):
                self.merge(peer, "同套间")

    def supplement(self, detail, stopped, *, source_read=None):
        """At most one broker page and one cross-source lookup per qualified record."""
        if self.broker_context.get("identity_conflict"):
            return
        c = self.card
        def missing():
            return not c.get("phone") or not c.get("email")

        def attempt(kind, lookup):
            try:
                found = lookup()
                status = "已补充" if found and self.merge(found, kind) else "未找到匹配信息"
            except Exception as exc:
                status = f"未完成（{type(exc).__name__}）"
            self.attempts.append(f"{kind} {status}")

        profile = detail.get("profile_url") or c.get("profile_url")
        agent = detail.get("agent") if detail.get("profile_url") else self.card_agent
        if not stopped() and missing() and profile and c.get("agent"):
            def read_profile():
                return cross_lookup.lookup_profile(dict(c, profile_url=profile, profile_agent=agent))

            attempt("经纪人主页", read_profile if source_read is None else lambda: source_read(
                c["source"], read_profile, cache_key=("profile", profile, c["agent"], agent)))
        if not stopped() and missing() and c.get("source") != "crexi" and (
                c.get("agent") or (self.unit and (c.get("phone") or c.get("email")))):
            attempt("Crexi", lambda: cross_lookup.lookup_contact(
                c["address"], exclude_source=c["source"],
                suite_name=f"Suite {self.unit}" if self.unit else c.get("suite_name", ""),
                **({"source_read": source_read} if source_read is not None else {})))

    def collect_phone(self, cache, stopped, *, allow_paid=False):
        """在本次核查内收齐电话。已取得邮箱不表示有电话，不跨人拼接。"""
        from . import phone_lookup
        c = self.card
        if (stopped() or c.get("phone") or not c.get("agent") or
                self.broker_context.get("identity_conflict") or
                (self.broker_context.get("agent") and not same_agent(c["agent"], self.broker_context["agent"]))):
            return
        query = dict(c, quality={"broker_context": self.broker_context})
        try:
            found = phone_lookup.lookup(query, cache, allow_paid=allow_paid, stopped=stopped)
            if stopped() or found["status"] == "stopped":
                return
            if found["status"] == "conflict":
                self.broker_context["identity_conflict"] = True
                self.contact_warnings.append("电话归属冲突，未采用该号码")
            if found["status"] == "hit":
                kind = found.get("kind") or found["source"]
                verified = dict(agent=found["agent"], phone=found["phone"],
                                source=found["source"], listing_url=found.get("url", ""))
                if self.merge(verified, kind):
                    self.attempts.append(f"{kind} 已核对电话")
                    return
            self.attempts.append("未确认经纪人电话，保留空白")
        except Exception as exc:
            self.attempts.append(f"电话查询未完成（{type(exc).__name__}），保留空白")

    def snapshot(self):
        c, t = self.card, self.terms
        fields = {"挂牌地址": c.get("address"), "可核算月租": positive(t.get("base_monthly")),
                  "面积": positive(t.get("area_sf")), "经纪人": c.get("agent"),
                  "电话": c.get("phone"), "邮箱": c.get("email"), "挂牌链接": c.get("listing_url")}
        missing = [name for name, value in fields.items() if not value]
        channels = [label for k, label in (("phone", "电话"), ("email", "邮箱")) if c.get(k)]
        if c.get("contact_form"):
            channels.append("询盘表单")
        elif c.get("contact_action") or c.get("inquiry_button"):
            channels.append("询盘按钮")
        if c.get("contact_hidden"):
            channels.append("有联系方式被隐藏")
        lease = t or lease_fields(c)
        return dict(checked_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                    admission_policy="simple-office-v1",
                    contact_channels=channels, broker_context=self.broker_context,
                    smarty_checks=self.smarty_checks, business=self.business,
                    spaces_total=c.get("spaces_total"),
                    building_source=c.get("building_source"),
                    shared_gallery=bool(c.get("shared_gallery") or c.get("is_campus")),
                    spaces_incomplete=bool(c.get("spaces_incomplete")),
                    building_sf=t.get("building_sf") or c.get("building_sf"),
                    **{k: lease.get(k) for k in ("available_date", "availability", "office_status", "use_type")},
                    filled=len(fields) - len(missing), total=len(fields), missing=missing,
                    supplements=self.supplements, spaces=self.spaces, unit=self.unit, address_status=self.address_status, terms=t,
                    card_price=self.raw_card, detail_price=self.detail_price,
                    listing=provenance(c, "挂牌"), contacts=self.origins, comparisons=self.comparisons,
                    conflicts=self.conflicts, quote_warnings=self.quote_warnings, attempts=self.attempts, contact_warnings=self.contact_warnings)
