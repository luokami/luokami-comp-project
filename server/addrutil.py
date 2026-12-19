"""地址清洗：修卡片文本里常见的重复片段。

实测脏数据（LoopNet / Crexi 卡片与外部 API 都会出现）：
  - "537 Long Point Road Road"        → 街名重复
  - "1640 Meeting Street Street # 103" → 同上
  - "413 & 415 415 E Remington st"    → 门牌号重复（会让 Google 地理编码跑偏）
  - "975 Savannah Highway # 8"        → 正常，不能动
清洗只做「紧邻重复」的折叠，不做缩写/重写，避免误改合法地址。
"""
import re

CITY_STATE_ZIP = re.compile(
    r"(?:^|,\s*)([A-Za-z][A-Za-z .’'-]*?)(?:,\s*|\s+(?=[A-Z]{2}\s+\d{5}))"
    r"([A-Za-z]{2})(?:\s+(\d{5}(?:-\d{4})?))?(?:,\s*USA)?\s*$", re.I)


def _city_key(city: str) -> str:
    return " ".join((city or "").casefold().replace(".", "").replace("’", "'").split())


def matches_location(address: str, city: str, state: str) -> bool:
    """只匹配末尾城市和州，允许街区、ZIP+4 和美国地址末尾的 USA。"""
    match = CITY_STATE_ZIP.search(address or "")
    return bool(match and (not state or match[2].casefold() == state.strip().casefold())
                and (not city or _city_key(match[1]) == _city_key(city)))


# 不把裸路号、楼层或 Ste 开头的街名（如 Stevens Ave）解释为套间。
_UNIT = re.compile(
    r"(?<!\w)(?:(?:suite|ste|unit|apt|room|rm)(?:\b|(?=\d))\.?\s*#?|#)"
    r"\s*([a-z0-9]+(?:-[a-z0-9]+)*)(?![\w-])", re.I)
_MULTI_UNIT = re.compile(r"^\s*(?:[&/+–—-]|and\b|to\b|,\s*\d+\b)", re.I)


def unit_key(address: str) -> str:
    """只认明确且唯一的房号。不要把一组房号的第一个当作整条挂牌。"""
    text = str(address or "")
    text = re.sub(r"(?i)\b(?:two|three|four|\d+)-room\b", "", text)
    matches = list(_UNIT.finditer(text))
    if not matches or len({m[1].casefold() for m in matches}) != 1:
        return ""
    if any(_MULTI_UNIT.match(text[m.end():]) for m in matches):
        return ""
    unit = matches[0][1].casefold()
    if re.fullmatch(r"\d+-\d+|available|unknown|tbd|none|n-a|number|no|suite|ste|room|unit|apt|rm", unit):
        return ""
    return unit


def without_unit(address: str) -> str:
    return _UNIT.sub(" ", str(address or "")).strip(" ,")


_DIRECTIONS = {
    "north": "n", "south": "s", "east": "e", "west": "w",
    "northeast": "ne", "northwest": "nw", "southeast": "se", "southwest": "sw",
}


def listing_parts(address: str):
    text = without_unit(address)
    location = CITY_STATE_ZIP.search(text)
    if not location:
        return None
    # 保留路号、楼栋标记、朝向及附加地址段，拒绝粗粒度的楼栋归一带来的误配。
    street = text[:location.start()].strip(" ,").casefold()
    if not re.match(r"^\d+\S*\s+\S+", street):
        return None
    tokens = re.sub(r"[.,]", " ", street).split()
    if len(tokens) < 2:
        return None
    # 仅处理前置或后置方向，保留位置和方向本身，不把 North 与 South 归成同路。
    tokens[1] = _DIRECTIONS.get(tokens[1], tokens[1])
    tokens[-1] = _DIRECTIONS.get(tokens[-1], tokens[-1])
    suffix = -2 if tokens[-1] in _DIRECTIONS.values() else -1
    tokens[suffix] = STREET_SUFFIXES.get(tokens[suffix], tokens[suffix])
    return tuple(tokens), _city_key(location[1]), location[2].casefold(), (location[3] or "")[:5]


def same_building(a: str, b: str) -> bool:
    """核对完整街址、城市州；双方都有邮编时必须相符。"""
    left, right = listing_parts(a), listing_parts(b)
    return bool(left and right and left[:3] == right[:3]
                and (not left[3] or not right[3] or left[3] == right[3]))


def same_listing(a: str, b: str) -> bool:
    """跨来源补充字段还要求明确同套间。"""
    unit = unit_key(a)
    return bool(unit and unit == unit_key(b) and same_building(a, b))


STREET_SUFFIXES = {
    "st": "street", "str": "street", "rd": "road", "ave": "avenue", "av": "avenue",
    "blvd": "boulevard", "ln": "lane", "hwy": "highway", "dr": "drive", "ct": "court",
    "pl": "place", "pkwy": "parkway", "cir": "circle", "ter": "terrace", "expy": "expressway",
    "sq": "square", "trl": "trail", "plz": "plaza", "ctr": "center",
}


# 连续重复的单词/号码："Road Road"、"415 415"、"Ste Ste"
_DUP_WORD = re.compile(r"\b([A-Za-z0-9#]+)\s+\1\b", re.I)
# 连续重复的两词短语："Long Point Long Point"
_DUP_PAIR = re.compile(r"\b([A-Za-z]+(?:\s+[A-Za-z]+)?)\s+\1\b", re.I)


def clean_address(addr: str) -> str:
    """折叠紧邻重复片段并整理空白；无变化的地址原样返回。"""
    s = (addr or "").strip()
    if not s:
        return s
    prev = None
    while prev != s:
        prev = s
        s = _DUP_WORD.sub(r"\1", s)
        s = _DUP_PAIR.sub(r"\1", s)
    s = re.sub(r"\s{2,}", " ", s)
    s = re.sub(r"\s+,", ",", s)
    s = re.sub(r",\s*,", ",", s)
    return s.strip(" ,")
