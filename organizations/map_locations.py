"""Maps links are stored as entered. Never fetch user-supplied URLs on the server."""
import re
from urllib.parse import urlsplit, parse_qs, unquote, urlencode

PAIR = re.compile(r'^\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*$')


def google_maps_url(value):
    raw = (value or '').strip()
    match = re.search(r'https?://[^\s<>]+', raw, re.I)
    candidate = match.group() if match else ('https://' + raw if re.match(r'^(maps\.|www\.|goo\.gl/)', raw, re.I) else raw)
    try:
        url = urlsplit(candidate)
        host = (url.hostname or '').lower()
        if url.scheme not in ('https', 'http') or url.username or url.password or url.port:
            return None
        google = re.fullmatch(r'(www\.|maps\.)?google\.(com|[a-z]{2}|com\.[a-z]{2}|co\.[a-z]{2})', host)
        shared = host == 'maps.app.goo.gl' or (host == 'goo.gl' and url.path.startswith('/maps/'))
        if shared or (google and (host.startswith('maps.') or url.path == '/maps' or url.path.startswith('/maps/'))):
            return candidate
    except ValueError:
        pass
    return None


def _point(lat, lon):
    try:
        from decimal import Decimal
        a, b = Decimal(lat), Decimal(lon)
        if a.is_finite() and b.is_finite() and abs(a) <= 90 and abs(b) <= 180:
            return a.quantize(Decimal('.000001')), b.quantize(Decimal('.000001'))
    except (ValueError, ArithmeticError):
        pass
    return None


def location_coordinates(value):
    match = PAIR.fullmatch(value or '')
    if match:
        return _point(*match.groups())
    link = google_maps_url(value)
    if not link:
        return None
    url = urlsplit(link)
    query = parse_qs(url.query)
    for key in ('query', 'q', 'destination', 'daddr'):
        match = PAIR.fullmatch(query.get(key, [''])[0])
        if match:
            point = _point(*match.groups())
            if point:
                return point
    path = unquote(url.path + '?' + url.query)
    match = re.search(r'!3d([+-]?[\d.]+)!4d([+-]?[\d.]+)', path)
    if match:
        return _point(*match.groups())
    match = PAIR.fullmatch(query.get('ll', [''])[0]) or re.search(r'@([+-]?[\d.]+),([+-]?[\d.]+)', path)
    return _point(*match.groups()) if match else None


def map_url(value, latitude=None, longitude=None):
    link = google_maps_url(value)
    if link:
        return link
    point = _point(str(latitude), str(longitude)) if latitude is not None and longitude is not None else location_coordinates(value)
    query = ','.join(map(str, point)) if point else (value or '').strip()
    if not query or re.match(r'^([a-z][a-z\d+.-]*:|//)', query, re.I):
        return None
    return 'https://www.google.com/maps/search/?' + urlencode({'api': 1, 'query': query})
