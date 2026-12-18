"""核对 Lee & Associates 加州分公司团队名录和个人页。仅查询固定官网。"""
import re
from urllib.parse import urlsplit

from ..addrutil import CITY_STATE_ZIP
from . import broker_directory as directory
from .contact_quality import _phone_key, _stream_profile, personal_name

_BRANCH = {
    "pasadena": ("https://www.lee-associates.com/pasadena/", "team/", ""),
    "irvine": ("https://lee-irvine.com/", "our-team/", "agents/"),
}


def _office(value):
    m = re.fullmatch(r"Lee (?:&|and) Associates\s*[-–—]\s*([a-z ]+)", value.strip(), re.I)
    return m[1].strip().casefold() if m else ""


def _read(url, cache):
    # 分公司页面由官网名称限定，不能接收候选中的任意外链。只缓存本批次解析结果。
    def read():
        page = directory._PublicPage()
        page.feed(_stream_profile(url, timeout=14))
        return {"lines": [value for _, value in page.rows]}
    return cache.members(("Lee", url), read).get("lines", [])


def _unique(lines, name):
    hits = [i for i, line in enumerate(lines) if line.casefold() == name.casefold()]
    return hits[0] if len(hits) == 1 else -1


def _team_phone(lines, branch, name):
    i = _unique(lines, name)
    if i < 1 or len(lines) <= i + 3:
        return ""
    if branch == "pasadena":
        if lines[0] != "Team - Lee & Associates Pasadena" or lines[i + 3] != "Visit Broker Website":
            return ""
        number = lines[i + 2]
    elif branch == "irvine":
        if (lines[0] != "Our Team - Lee & Associates Irvine Inc. - Irvine"
                or lines[i + 5:i + 6] != ["Read More"] or lines[i + 2][:4] != "tel:"
                or _phone_key(lines[i + 2][4:]) != _phone_key(lines[i + 3])):
            return ""
        number = lines[i + 3]
    else:
        return ""
    # 团队重复使用的电话可能是前台或公用总机。
    key = _phone_key(number)
    if not key or sum(_phone_key(s) == key for s in lines) != 1:
        return ""
    return number


def _profile(lines, branch, name):
    if branch == "pasadena" and len(lines) >= 5:
        # 官网页首为姓名加职务，随后是个人电话、邮箱占位文本及执照。
        license_match = re.fullmatch(r"License ID ([0-9]{8})", lines[4])
        if (lines[1].partition(",")[0].casefold() == name.casefold() and ", " in lines[1]
                and license_match and lines[0].casefold().startswith(name.casefold())):
            return lines[2], license_match[1]
    if branch == "irvine":
        i = _unique(lines, name)
        if (i > 0 and lines[0].casefold() == name.casefold() + " - lee & associates irvine inc. - irvine"
                and len(lines) > i + 6 and lines[i + 2:i + 4] == ["|", "License #:"]
                and re.fullmatch(r"[0-9]{8}", lines[i + 4]) and lines[i + 5].startswith("tel:")
                and _phone_key(lines[i + 5][4:]) == _phone_key(lines[i + 6])):
            return lines[i + 6], lines[i + 4]
    return "", ""


def lookup(cand, cache):
    """挂牌所在城市可不同于经纪人办公室。只按挂牌明确注明的分支与所在州匹配。"""
    agent = str(cand.get("agent") or "").strip()
    name = directory._name(agent)
    if (cand.get("identity_conflict") or cand.get("phone") or not personal_name(name)
            or not re.fullmatch(r"[a-zA-Z]+(?: [a-zA-Z]+){1,4}", name)):
        return {}
    place = CITY_STATE_ZIP.search(cand.get("address") or "")
    if ((place and place[2].upper() != "CA") or (not place and not cand.get("state"))
            or (cand.get("state") and cand["state"].strip().upper() != "CA")):
        return {}
    company = re.search(r"[（(](.+)[）)]$", agent)
    fields = [cand.get("brokerage"), cand.get("company"), company[1] if company else ""]
    branches = {_office(value) for value in fields if value}
    if len(branches) != 1 or (branch := branches.pop()) not in _BRANCH:
        return {}
    base, team, prefix = _BRANCH[branch]
    url = base + prefix + name.lower().replace(" ", "-") + "/"
    expected = str(cand.get("broker_license") or "").strip().upper()
    if expected and not re.fullmatch(r"(?:CA )?(?:DRE )?[0-9]{8}", expected):
        return {}
    cache = cache or directory.BrokerCache()
    phone = _team_phone(_read(base + team, cache), branch, name)
    if not phone:
        return {}
    other, license_id = _profile(_read(url, cache), branch, name)
    if not other or _phone_key(other) != _phone_key(phone) or expected and expected[-8:] != license_id:
        return {}
    return dict(agent=agent, phone=phone, email="", listing_url=url,
                source=urlsplit(base).hostname.removeprefix("www."), broker_license=license_id)
