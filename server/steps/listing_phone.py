"""仅从同一挂牌明确标记的经纪人读取公开结构化电话，不另发请求。"""
import json
from urllib.parse import urlsplit

from .contact_quality import _phone_key, identity, personal_name, same_agent


def ambiguous_contacts(rows):
    """同名不同号码/邮箱、不同姓名共号时不能凭卡片先后确定归属。"""
    by_name, owners = {}, {}
    for name, phone, email in rows:
        key = identity(name)[0]
        number = _phone_key(phone)
        numbers, addresses = by_name.setdefault(key, (set(), set()))
        if number:
            if owners.setdefault(number, key) != key:
                return True
            numbers.add(number)
        if email:
            addresses.add(email.casefold())
        if len(numbers) > 1 or len(addresses) > 1:
            return True
    return False


def _key(url):
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme != "https" or not parsed.netloc or not parsed.path.strip("/"):
        return None
    return parsed.netloc.lower().removeprefix("www."), parsed.path.rstrip("/")


def _people(scripts, key):
    for script in scripts:
        if not isinstance(script, str) or len(script) > 1_000_000:
            continue
        try:
            root = json.loads(script)
        except (ValueError, RecursionError):
            continue
        nodes = root if isinstance(root, list) else [root]
        if isinstance(root, dict) and isinstance(root.get("@graph"), list):
            nodes += root["@graph"]
        for node in nodes:
            if (not isinstance(node, dict) or node.get("@type") not in ("RealEstateListing", "Offer")
                    or _key(node.get("url")) != key):
                continue
            for field in ("broker", "agent"):
                value = node.get(field)
                for person in value if isinstance(value, list) else [value]:
                    if isinstance(person, dict) and person.get("@type") == "Person":
                        yield person


def supplement_phone(page, listing_url, info):
    """当前页、结构化挂牌 URL、可见姓名必须一致；同名、共号、公司冲突均不补。"""
    agent = info.get("agent")
    key = _key(listing_url)
    if info.get("identity_conflict") or not key or info.get("phone") or not info.get("address") or not personal_name(agent):
        return
    try:
        if _key(page.url) != key:
            return
        scripts = page.locator('script[type="application/ld+json"]').all_text_contents()
        if not isinstance(scripts, list) or _key(page.url) != key:
            return
    except Exception:
        return
    people = list(_people(scripts, key))
    matches = [p for p in people if same_agent(agent, p.get("name"))]
    if len(matches) != 1:
        return
    person, = matches
    company = person.get("worksFor") or {}
    if isinstance(company, dict):
        company = company.get("name")
    if company:
        expected = [*identity(agent)[1:], info.get("brokerage")]
        if any(c and identity(company)[0] != identity(c)[0] for c in expected):
            return
    phone = str(person.get("telephone") or "").strip()
    number = _phone_key(phone)
    if not number or any(p is not person and _phone_key(str(p.get("telephone") or "").strip()) == number
                         for p in people):
        return
    if person.get("email") and info.get("email") and str(person["email"]).casefold() != info["email"].casefold():
        return
    info["phone"] = phone
