"""Evidence-based discovery outside the fixed brokerage-domain map."""
from html.parser import HTMLParser
import ipaddress
import json
import re
import socket
from urllib.parse import urlsplit


def public_url(url, resolve=False):
    from . import serper_enrich as s
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or '').lower().removeprefix('www.')
        if (parsed.scheme != 'https' or parsed.port is not None or parsed.username or parsed.password
                or not host or '.' not in host or host.endswith(('.local', '.localhost')) or s._host_matches_skip(host)):
            return False
        try:
            ipaddress.ip_address(host)
            return False
        except ValueError:
            pass
        if resolve:
            addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
            return bool(addresses) and all(ipaddress.ip_address(item[4][0]).is_global for item in addresses)
        return True
    except (ValueError, OSError):
        return False


class Organizations(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = False
        self.parts, self.values = [], []

    def handle_starttag(self, tag, attrs):
        if tag == 'script':
            self.active = dict(attrs).get('type', '').lower() == 'application/ld+json'
            self.parts = []

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == 'script' and self.active:
            self.active = False
            try:
                self.values.append(json.loads(''.join(self.parts)))
            except (ValueError, RecursionError):
                pass


def organizations(html, url):
    parser = Organizations()
    parser.feed(html)
    host = urlsplit(url).hostname.lower().removeprefix('www.')
    found = {}
    stack = list(parser.values)
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            kind = node.get('@type')
            kinds = kind if isinstance(kind, list) else [kind]
            if any(k in ('Organization', 'RealEstateAgent', 'LocalBusiness') for k in kinds):
                name, site = node.get('name'), node.get('url')
                if isinstance(name, str) and isinstance(site, str) and public_url(site):
                    if urlsplit(site).hostname.lower().removeprefix('www.') == host:
                        found[name] = host
            stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
    return found


def middle_variant(first, second):
    from . import serper_enrich as s
    a, b = s._words(first).split(), s._words(second).split()
    if not 2 <= len(a) <= 4 or not 2 <= len(b) <= 4 or a[0] != b[0] or a[-1] != b[-1]:
        return False
    if any(p in ('jr', 'sr', 'ii', 'iii', 'iv', 'v') for p in a + b):
        return False
    am, bm = a[1:-1], b[1:-1]
    if not am or not bm:
        return True
    return len(am) == len(bm) and all(x == y or (x[0] == y[0] and min(len(x), len(y)) == 1) for x, y in zip(am, bm))


def page_identity(page, who):
    """Aliases and first-name emails require a personal phone or labeled license."""
    from . import serper_enrich as s
    proposed = dict(who)
    def license_anchor(block):
        known = str(who.get('broker_license') or '')
        if not re.fullmatch(r'\d{6,12}', known):
            return False
        text = '\n'.join(value for _, value in block)
        return bool(re.search(r'(?i)\b(?:DRE|BRE|LIC(?:ENSE)?)(?:\s+(?:No\.?|Number))?\s*[#:]?\s*'
                              + re.escape(known) + r'\b', text))
    block = s._person_block(page.rows, proposed)
    if not block:
        variants = {value for kind, value in page.rows if kind in ('h1', 'h2', 'h3')
                    and middle_variant(who['name'], value)}
        if len(variants) != 1:
            return proposed
        candidate = dict(proposed, name=next(iter(variants)))
        candidate_block = s._person_block(page.rows, candidate)
        personal = s._phone_evidence([value for _, value in candidate_block])[1]
        if not (who.get('phone') and who['phone'] in personal) and not license_anchor(candidate_block):
            return proposed
        proposed, block = candidate, candidate_block
    lines = [value for _, value in block]
    personal = s._phone_evidence(lines)[1]
    proposed['_page_license_anchor'] = license_anchor(block)
    proposed['_page_phone_anchor'] = bool(who.get('phone') and who['phone'] in personal)
    if proposed['_page_phone_anchor'] or proposed['_page_license_anchor']:
        emails = {email.lower() for email in s._EMAIL_RE.findall('\n'.join(lines)) if s._email_ok(email)}
        if len(emails) == 1:
            email = next(iter(emails))
            parts = s._words(proposed['name']).split()
            if email.split('@')[0] in (parts[0], parts[-1]) and email.split('@')[1] == s._known_domain(proposed):
                proposed['_anchored_email'] = email
    return proposed


def parse_discovered(html, url, who):
    from . import serper_enrich as s
    if not isinstance(html, str) or not public_url(url):
        return {'status': 'miss'}
    companies = organizations(html, url)
    expected = who.get('company') or ''
    matches = {name: host for name, host in companies.items()
               if not expected or s.directory.same_company(name, expected)}
    if len(matches) != 1:
        return {'status': 'unverified'}
    company, domain = next(iter(matches.items()))
    if s._company_domain(expected) and s._company_domain(expected) != domain:
        return {'status': 'conflict', 'reason': 'employment'}
    proposed = dict(who, company=expected or company, _discovered_domain=domain)
    page = s.directory._PublicPage()
    page.feed(html)
    initial = s._person_block(page.rows, proposed)
    phones, _, excluded = s._phone_evidence([value for _, value in initial])
    if who.get('phone') and (set(phones) - excluded - {who['phone']}):
        return {'status': 'conflict', 'reason': 'phone'}
    proposed = page_identity(page, proposed)
    if not proposed.get('_page_phone_anchor') and not proposed.get('_page_license_anchor'):
        return {'status': 'unverified'}
    result = s._parse_team_html(html, url, proposed)
    if result.get('status') in ('hit', 'phone_only'):
        result['evidence'] = {'schema': 2, 'type': 'discovered_page', 'html': html, 'url': url}
    return result


def candidates(organic, who, reason):
    from . import serper_enrich as s
    found = {}
    for item in organic:
        if not isinstance(item, dict):
            continue
        title, snippet, url = (str(item.get(k) or '') for k in ('title', 'snippet', 'link'))
        if not public_url(url) or not s._has_name(title, who):
            continue
        for email in s._EMAIL_RE.findall(snippet):
            email = email.lower()
            if s._email_ok(email) and s.has_direct_contact(who['name'], '', email):
                found[(email, url)] = {'email': email, 'url': url, 'reason': reason}
    return list(found.values())[:5]


def explore(organic, who, stopped, mark=None):
    from . import serper_enrich as s
    accepted, pending, seen = [], candidates(organic, who, '公司官网归属或个人名片证据不足'), set()
    unavailable = False
    for item in organic:
        if stopped():
            return {'status': 'stopped'}
        if not isinstance(item, dict):
            continue
        title, url = str(item.get('title') or ''), str(item.get('link') or '')
        if not public_url(url) or not s._has_name(title, who) or s._source_key(url) in seen:
            continue
        seen.add(s._source_key(url))
        try:
            value = s._read_public_profile(url, public_only=True)
            html, chain = value if isinstance(value, tuple) else (value, [url])
            result = parse_discovered(html, chain[-1], who)
            if isinstance(html, str):
                page = s.directory._PublicPage()
                page.feed(html)
                block = s._person_block(page.rows, who)
                for email in s._EMAIL_RE.findall('\n'.join(value for _, value in block)):
                    if s._email_ok(email) and s.has_direct_contact(who['name'], '', email):
                        pending.append({'email': email.lower(), 'url': chain[-1], 'reason': '名片已找到，官网归属或身份佐证仍不足'})
            if result['status'] == 'conflict':
                return result
            if result['status'] in ('hit', 'phone_only'):
                accepted.append(result)
            if mark:
                mark('候选公司官网 · 结构化公司归属与个人电话核验', result['status'])
        except s._PageError as exc:
            unavailable = True
            if mark:
                mark('候选公司官网 · ' + str(exc), 'page_unavailable')
        if len(seen) >= 2:
            break
    if len({r.get('email') for r in accepted if r.get('email')}) > 1:
        return {'status': 'conflict', 'reason': 'multiple_contacts'}
    if accepted:
        return accepted[0]
    unique = {(r['email'], r['url']): r for r in pending}
    return {'status': 'unverified' if unique else 'page_unavailable' if unavailable else 'miss',
            'candidates': list(unique.values())[:5]}
