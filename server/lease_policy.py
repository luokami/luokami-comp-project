"""只解释挂牌或套间的用途和可租时间字段，不从地址、附近设施或抓取时间推断。"""
import re
from datetime import date, datetime


_DESK = re.compile(r"\b(?:virtual offices?|(?:dedicated|hot|shared|open|coworking) desks?|"
                   r"desk space|mailbox|meeting room|conference room)s?\b", re.I)
_OTHER = re.compile(r"\b(?:industrial|warehouses?|manufacturing|restaurants?|retail|land|"
                    r"storage|residential|multifamily|apartments?|hotels?|showrooms?|auto repair)\b", re.I)
_OFFICE = re.compile(r"\boffices?\b|行政办公室|办公用途", re.I)
_SHARED = re.compile(r"\b(?:co[- ]?working|shared offices?|open workspace)\b", re.I)


def office_use(label):
    text = str(label or "").strip()
    if not text:
        return "unknown"
    if re.search(r"\b(?:non[- ]office|not (?:an? )?office)\b", text, re.I):
        return "exclude"
    private = re.search(r"\b(?:private|dedicated|executive) offices?\b", text, re.I)
    if _DESK.search(text) or (_SHARED.search(text) and not private):
        return "review" if private else "exclude"
    office = _OFFICE.search(text)
    if _OTHER.search(text):
        return "review" if office else "exclude"
    if re.search(r"\b(?:mixed.use|flex)\b", text, re.I):
        return "review"
    return "office" if office else "review"


def availability(value, today=None):
    """已过的日期不能证明今天仍空置。月、季度精度只在整个区间尚未来到时算未来。"""
    today = today or date.today()
    raw = str(value or "").strip()
    text = re.sub(r"^(?:date available|available|availability)\s*:?\s*", "", raw, flags=re.I)
    if re.fullmatch(r"(?:fully )?leased|rented|withdrawn|not available|no longer available|off market", text, re.I):
        return "unavailable"
    if re.fullmatch(r"now|immediate(?:ly)?|today|asap|立即可租", text, re.I):
        return "now"
    if re.fullmatch(r"(?:(?:in|within)\s+)?[1-9]\d*(?:\s*[-–]\s*\d+)?\s*(?:days?|weeks?|months?)"
                    r"(?:\s+(?:after|from)\s+lease signing)?", text, re.I):
        return "future"
    quarter = re.fullmatch(r"Q([1-4])\s+([1-9]\d{3})", text, re.I)
    if quarter:
        start = date(int(quarter[2]), 3 * int(quarter[1]) - 2, 1)
        return "future" if start > today else "unknown"
    text = re.sub(r"[,\.]", "", text)
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%b %d %Y", "%B %d %Y", "%b %Y", "%B %Y", "%m/%Y"):
        try:
            start = datetime.strptime(text, fmt).date()
        except ValueError:
            continue
        if start == today and "%d" in fmt:
            return "now"
        return "future" if start > today else "unknown"
    return "unknown"


_PENDING = re.compile(
    r"(?:^|[.!?;:\n]\s*|\b(?:suite|space|premises|unit|office|floor|building|build[- ]?out)"
    r"(?:\s+#?\d+[a-z]?)?\s+(?:(?:is|are)\s+)?)"
    r"(?:(?:currently|still)\s+)?(?:under (?:active )?(?:construction|renovation)|"
    r"(?:construction|renovation|build[- ]?out) (?:is )?in progress|"
    r"(?:will be|to be) delivered\b|(?:awaiting|pending) (?:delivery|completion)|"
    r"available (?:upon|after) (?:completion|construction|build[- ]?out))\b", re.I)
_PLANNED_SPEC = re.compile(
    r"^(?:planned spec suite(?=$|[.!?,;:–—-])|(?:new )?spec suite (?:is )?coming soon\b)", re.I)
_SPEC_READY = re.compile(
    r"\b(?:(?:is|now|already|has been|recently) (?:completed?|finished)|newly built|move[- ]in ready|"
    r"no construction (?:needed|required))\b|(?:^|[.!?;:–—-])\s*(?:completed|finished)\b", re.I)


def pending_delivery(description):
    """只采信当前套间明示的施工或交付限制，不用已竣工、无需施工或周边建设推断。"""
    text = str(description or "")
    for line in re.split(r"(?<=[.!?;])\s+|\n+", text):
        line = line.strip()
        planned = _PLANNED_SPEC.match(line)
        if planned and not _SPEC_READY.search(text):
            return planned[0]
        match = _PENDING.search(line)
        if not match or re.search(r"\b(?:nearby|neighboring|adjacent|across the street|previously|"
                                  r"formerly|no longer|was|were|already completed)\b", line[:match.end()], re.I):
            continue
        if re.search(r"\b(?:now (?:complete[d]?|finished|move[- ]in ready)|"
                     r"(?:construction|renovation) (?:is |has been )?(?:completed?|finished))\b", line, re.I):
            continue
        return match[0].strip(" :;.!?")
    return ""


def lease_fields(card, space=None):
    row = card if space is None else space
    label = row.get("use_type") or card.get("use_type") or ""
    status = office_use(label)
    if status == "office" and office_use(card.get("use_type")) == "exclude":
        status = "review"
    raw = row.get("available_date") or ""
    if row.get("lease_status") and availability(row["lease_status"]) == "unavailable":
        raw = row["lease_status"]
    state = availability(raw)
    pending = pending_delivery(row.get("description"))
    if pending and state == "now":
        state = "unknown"
    return dict(use_type=label, office_status=status, available_date=raw, availability=state,
                pending_delivery=pending)
