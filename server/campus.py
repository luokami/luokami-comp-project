"""多栋挂牌只按同项目、同套间的分栋表确认街址。"""
import math
import re

from .addrutil import CITY_STATE_ZIP, matches_location, same_building
from .listing_quality import positive, space_unit
from .terms_quality import assess_terms


def peer_url(cityfeet, loopnet):
    if cityfeet.get("source") != "cityfeet" or loopnet.get("source") != "loopnet":
        return ""
    left = re.fullmatch(r"https://(?:www\.)?cityfeet\.com/cont/listing/[\w-]+/cs(\d+)/?",
                        cityfeet.get("listing_url") or "", re.I)
    url = loopnet.get("listing_url") or ""
    right = re.fullmatch(r"https://(?:www\.)?loopnet\.com/listing/[\w-]+/(\d+)/?", url, re.I)
    if left and right and left[1] == right[1] and same_building(cityfeet["address"], loopnet["address"]):
        return url
    return ""


def resolve_spaces(card, detail, spaces, fetch):
    """不沿用项目总面积，无法唯一定位的套间保留在核查依据里。"""
    page = detail or card
    if not page.get("is_campus"):
        return spaces
    address = card["address"]
    location = CITY_STATE_ZIP.search(address)
    card["building_sf"] = None
    card["is_campus"] = True
    rows = page.get("campus_spaces") or spaces
    url = card.get("_campus_url")
    peer_rows = []
    if card["source"] == "cityfeet" and url and any(s.get("building_unverified") for s in rows):
        link = peer_url(card, dict(source="loopnet", address=address, listing_url=url))
        if link:
            peer = fetch(link)
            if (peer.get("is_campus") and same_building(address, peer.get("address"))
                    and not any(peer.get(k) for k in ("gone", "blocked", "not_found", "unverified_address"))
                    and peer.get("status") != "fail"):
                peer_rows = peer.get("campus_spaces") or []
    result = []
    for space in rows:
        s = dict(space, building_sf=None)
        unit = space_unit(s)
        street = s.get("building_address") if not s.get("building_unverified") else ""
        if s.get("street_conflict"):
            street = ""
        elif not street and unit and positive(s.get("monthly")):
            matches = [p for p in peer_rows if space_unit(p) == unit and p.get("size") == s.get("size")
                       and p.get("size") and positive(p.get("monthly"))
                       and math.isclose(p["monthly"], s["monthly"], abs_tol=0.01)]
            if len(matches) == 1:
                match = matches[0]
                terms = assess_terms(peer, match)
                if (not match.get("building_unverified") and not match.get("street_conflict")
                        and terms["base_monthly"] and terms["availability"] != "unavailable"
                        and terms["office_status"] not in ("exclude", "review")):
                    street = match.get("building_address")
                    s["building_source"] = url
        if not (location and street and matches_location(street, location[1], location[2])):
            street = ""
        s.update(building_address=street, building_unverified=not street)
        result.append(s)
    return result
