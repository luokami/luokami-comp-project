"""挂牌来源的公开域名与展示名，不包含账户、接口凭据或运行状态。"""
from urllib.parse import urlsplit


DOMAINS = {
    "loopnet": "loopnet.com", "crexi": "crexi.com", "cityfeet": "cityfeet.com",
    "commercialcafe": "commercialcafe.com", "commercialsearch": "commercialsearch.com",
    "officespace": "officespace.com", "cbre": "cbre.com", "cimls": "cimls.com",
    "nai": "nainorcal.com",
}
LABELS = {
    "loopnet": "LoopNet", "crexi": "Crexi", "cityfeet": "CityFeet",
    "commercialcafe": "CommercialCafe", "commercialsearch": "CommercialSearch",
    "officespace": "OfficeSpace", "cbre": "CBRE", "cimls": "CIMLS",
    "nai": "NAI NorCal",
}


def source_of_url(url):
    """只认准确主机，路径、用户信息或相似域名不能冒充挂牌来源。"""
    try:
        parsed = urlsplit(url or "")
        if (parsed.scheme not in ("http", "https") or parsed.username is not None
                or parsed.password is not None or parsed.port not in (None, 80, 443)):
            return ""
        host = (parsed.hostname or "").lower().removeprefix("www.")
        return next((key for key, domain in DOMAINS.items() if host == domain), "")
    except (ValueError, TypeError, AttributeError):
        return ""
