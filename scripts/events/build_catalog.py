"""Controlled public-event publisher. Python 3.11+, standard library only.

Only this maintainer process visits organizer sites. The app reads the bounded
manifest/catalogue JSON it produces. No user locations or collection data enter it.
"""
from __future__ import annotations
import argparse
import copy
from datetime import date, datetime, timedelta, timezone
import hashlib
from html import unescape
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener
from urllib.robotparser import RobotFileParser
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
UA = 'BonsaiLebenOne-PublicEvents/2.0'
MAX_BYTES = 4 * 1024 * 1024
CATEGORIES = {'exhibition', 'convention', 'workshop', 'market', 'club', 'other'}


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8')


def atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_bytes(data)
    temporary.replace(path)


class Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'noscript'):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'noscript'):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def text(html):
    parser = Text()
    parser.feed(html)
    return re.sub(r'\s+', ' ', ' '.join(parser.parts)).strip()


def normalize(value):
    return re.sub(r'\s+', ' ', unescape(value)).strip().casefold()


def fingerprint(document):
    # Some organizers randomize sponsor order on every request. Keep word
    # multiplicity, ignore this order, and separately require exact date/place
    # anchors. Added cancellation words or other factual edits invalidate review.
    return hashlib.sha256('\n'.join(sorted(normalize(document).split())).encode()).hexdigest()


def reviewed_text(document, record):
    document = normalize(document)
    region = record.get('evidenceRegion')
    if region is None:
        return document
    # Reviewed literal boundaries, not remote selectors or executable parsers.
    # Missing/ambiguous boundaries fail closed instead of matching another year.
    first, last = normalize(region['start']), normalize(region['end'])
    if not first or not last or document.count(first) != 1 or document.count(last) != 1:
        return ''
    start, end = document.index(first), document.index(last)
    return document[start:end] if end > start else ''


def safe_url(url, allowed_hosts):
    p = urlsplit(url)
    if p.scheme != 'https' or p.username or p.password or p.hostname not in allowed_hosts or p.port not in (None, 443):
        raise ValueError('URL is outside the reviewed HTTPS host allowlist')
    return p


class ControlledRedirect(HTTPRedirectHandler):
    def __init__(self, hosts):
        self.hosts = hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        safe_url(newurl, self.hosts)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Fetcher:
    def __init__(self, evidence_dir, timeout=20):
        self.evidence_dir, self.timeout = Path(evidence_dir), timeout
        self.robots = {}

    def raw(self, url, hosts):
        safe_url(url, hosts)
        opener = build_opener(ControlledRedirect(hosts))
        with opener.open(Request(url, headers={'User-Agent': UA}), timeout=self.timeout) as response:
            data = response.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES or not data:
                raise ValueError('Empty or oversized source response')
            return data, {'httpStatus': response.status, 'finalUrl': response.url,
                          'contentType': response.headers.get('Content-Type'),
                          'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data)}

    def get(self, source, url=None):
        url = url or source['url']
        p = safe_url(url, source['allowedHosts'])
        origin = f'https://{p.netloc}'
        if origin not in self.robots:
            robots_url = origin + '/robots.txt'
            try:
                data, _ = self.raw(robots_url, source['allowedHosts'])
                parser = RobotFileParser(robots_url)
                parser.parse(data.decode('utf-8', 'replace').splitlines())
                self.robots[origin] = parser
            except HTTPError as error:
                if error.code not in (404, 410):
                    raise ValueError(f'Robots check failed: HTTP {error.code}') from error
                self.robots[origin] = None
        parser = self.robots[origin]
        if parser and not parser.can_fetch(UA, url):
            raise ValueError('robots.txt disallows this source')
        if parser and (parser.crawl_delay(UA) or parser.crawl_delay('*')):
            time.sleep(min(30, parser.crawl_delay(UA) or parser.crawl_delay('*')))
        data, meta = self.raw(url, source['allowedHosts'])
        meta.update(lastSuccessfulFetchAt=stamp(), robots='allowed' if parser else 'not_found')
        suffix = hashlib.sha256(url.encode()).hexdigest()[:12]
        atomic(self.evidence_dir / f'{source["id"]}-{suffix}.raw', data)
        return data, meta


class FixtureFetcher:
    """Explicit synthetic QA input; never reports a successful HTTP fetch."""
    def __init__(self, directory):
        self.directory = Path(directory)

    def get(self, source, url=None):
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', source['id']):
            raise ValueError('Unsafe fixture ID')
        data = (self.directory / (source['id'] + '.raw')).read_bytes()
        if not 0 < len(data) <= MAX_BYTES:
            raise ValueError('Invalid fixture size')
        return data, {'httpStatus': None, 'syntheticFixture': True,
                      'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data)}


def provenance(event, source, verified):
    result = copy.deepcopy(event)
    result.update(sourceId=source['id'], sourceUrl=event.get('officialUrl', source['url']),
                  verifiedAt=verified, updatedAt=event.get('updatedAt', verified))
    result.setdefault('aliases', [])
    result.setdefault('legacyIds', [])
    result.setdefault('description', '')
    result.setdefault('confirmationStatus', 'confirmed')
    result.setdefault('eventStatus', 'scheduled')
    result.setdefault('internationalHighlight', False)
    result.setdefault('conflicts', [])
    result['sourceRefs'] = [{'sourceId': source['id'], 'url': event.get('officialUrl', source['url']),
                             'verifiedAt': verified, 'authority': source['authority']}]
    for key in ('evidence', 'manualVerifiedAt', 'dedupeKey', 'reviewedContentFingerprint', 'evidenceRegion', 'pageEvidence'):
        result.pop(key, None)
    return result


def curated(source, raw, records, now):
    document = text(raw.decode('utf-8', 'replace'))
    events, errors = [], []
    for record in records:
        evidence = record.get('evidence', [])
        reviewed = reviewed_text(document, record)
        valid = (bool(reviewed) and bool(evidence) and all(normalize(anchor) in reviewed for anchor in evidence)
                 and all(normalize(anchor) in normalize(document) for anchor in record.get('pageEvidence', []))
                 and record.get('reviewedContentFingerprint') == fingerprint(reviewed))
        reviewed = record['manualVerifiedAt']
        age = datetime.fromisoformat(now.replace('Z', '+00:00')) - datetime.fromisoformat(reviewed.replace('Z', '+00:00'))
        event = provenance(record, source, reviewed)
        if not valid or age > timedelta(days=90) or age < timedelta(0):
            event['confirmationStatus'] = 'unconfirmed'
            errors.append({'eventId': event['id'], 'code': 'evidence_changed' if not valid else 'manual_review_due'})
        # An HTTP success NEVER renews a manual fact-check date.
        events.append(event)
    return events, errors


def ics_fields(raw):
    unfolded = re.sub(r'\r?\n[ \t]', '', raw.decode('utf-8-sig'))
    if 'BEGIN:VCALENDAR' not in unfolded or 'END:VCALENDAR' not in unfolded:
        raise ValueError('Invalid iCalendar envelope')
    records, current = [], None
    for line in unfolded.splitlines():
        if line == 'BEGIN:VEVENT':
            current = {}
        elif line == 'END:VEVENT':
            if current is not None:
                records.append(current)
            current = None
        elif current is not None and ':' in line:
            key, value = line.split(':', 1)
            parts = key.split(';')
            current[parts[0]] = (dict(p.split('=', 1) for p in parts[1:] if '=' in p),
                                 value.replace('\\n', '\n').replace('\\,', ',').replace('\\;', ';').replace('\\\\', '\\'))
    return records


def ics_date(field, zone):
    params, value = field
    if params.get('VALUE') == 'DATE' or re.fullmatch(r'\d{8}', value):
        return datetime.strptime(value, '%Y%m%d').date(), None, True
    clock = datetime.strptime(value.removesuffix('Z'), '%Y%m%dT%H%M%S')
    clock = clock.replace(tzinfo=timezone.utc if value.endswith('Z') else ZoneInfo(params.get('TZID', zone)))
    local = clock.astimezone(ZoneInfo(zone))
    return local.date(), local.strftime('%H:%M'), False


def parse_ics(source, raw, now):
    events = []
    for fields in ics_fields(raw):
        if 'RRULE' in fields:
            raise ValueError('Recurring ICS requires an explicitly reviewed expansion adapter')
        uid = fields['UID'][1]
        first, start, all_day = ics_date(fields['DTSTART'], source['timeZone'])
        last, end, end_all_day = ics_date(fields.get('DTEND', fields['DTSTART']), source['timeZone'])
        if all_day and end_all_day and 'DTEND' in fields:
            last -= timedelta(days=1)  # iCalendar DTEND is exclusive.
        event = {'id': source.get('eventId', source['id'] + ':' + hashlib.sha256(uid.encode()).hexdigest()[:20]),
                 'title': fields['SUMMARY'][1], 'startsAt': first.isoformat(), 'endsAt': max(first, last).isoformat(),
                 'startTime': start, 'endTime': end, 'timeZone': source['timeZone'],
                 'countryCode': source['countryCodes'][0], 'city': source['city'],
                 'venue': fields.get('LOCATION', ({}, source['venue']))[1],
                 'category': source.get('category', 'exhibition'),
                 'officialUrl': source.get('officialUrl', source['url']),
                 'eventStatus': 'cancelled' if fields.get('STATUS', ({}, ''))[1] == 'CANCELLED' else 'scheduled'}
        if 'GEO' in fields:
            event['latitude'], event['longitude'] = map(float, fields['GEO'][1].split(';'))
            event['coordinatePrecision'] = 'source_location'
        events.append(provenance(event, source, now))
    if not events:
        raise ValueError('ICS contains no supported events')
    return events


def parse_tribe(source, raw, now, postcodes):
    document = json.loads(raw)
    if not isinstance(document.get('events'), list):
        raise ValueError('Tribe response has no events list')
    result = []
    for record in document['events']:
        venue = record.get('venue') or {}
        country = venue.get('country', '')
        if country not in ('', 'Germany', 'Deutschland', 'DE'):
            continue  # Current adapter's postal resolver is explicitly German.
        city = text(venue.get('city', ''))
        postal = str(venue.get('zip', ''))
        matches = [row for row in postcodes.get(postal, []) if normalize(row[0]) == normalize(city)]
        if not country and not matches:
            continue
        first = record['start_date'][:10]
        last = record['end_date'][:10]
        event = {'id': f"bonsai-art:{record['id']}", 'title': text(record['title']),
                 'startsAt': first, 'endsAt': last, 'category': 'other', 'countryCode': 'DE',
                 'city': city, 'venue': ', '.join(filter(None, [text(venue.get('venue', '')), city, postal])) or 'Deutschland',
                 'officialUrl': record['url'], 'timeZone': 'Europe/Berlin'}
        title = normalize(event['title'])
        if 'workshop' in title:
            event['category'] = 'workshop'
        elif any(word in title for word in ('ausstellung', 'bonsaitage', 'exhibition')):
            event['category'] = 'exhibition'
        if not record.get('all_day'):
            event.update(startTime=record['start_date'][11:16], endTime=record['end_date'][11:16])
        if len(matches) == 1:
            event.update(latitude=matches[0][2], longitude=matches[0][3], coordinatePrecision='postal_locality')
        result.append(provenance(event, source, now))
    return result, document.get('next_rest_url'), int(document.get('total', len(result)))


def deduplicate(events, sources):
    priorities = {s['id']: s['priority'] for s in sources}
    groups = []
    for event in sorted(events, key=lambda e: (priorities[e['sourceId']], e['id'])):
        match = None
        for existing in groups:
            explicit = (event['id'] == existing['id'] or event['id'] in existing['legacyIds'] or
                        existing['id'] in event['legacyIds'] or bool(set(event['legacyIds']) & set(existing['legacyIds'])))
            same_identity = (event.get('officialUrl') == existing.get('officialUrl') and
                             event['startsAt'] == existing['startsAt'] and
                             event['countryCode'] == existing['countryCode'] and
                             normalize(event['venue']) == normalize(existing['venue']))
            if explicit or same_identity:
                match = existing
                break
        if match is None:
            groups.append(copy.deepcopy(event))
            continue
        match['aliases'] = list(dict.fromkeys(match['aliases'] + event['aliases']))
        for alias in [event['id']] + event['legacyIds']:
            if alias != match['id'] and alias not in match['legacyIds']:
                match['legacyIds'].append(alias)
        for reference in event['sourceRefs']:
            if reference not in match['sourceRefs']:
                match['sourceRefs'].append(reference)
        for field in ('startsAt', 'endsAt', 'venue', 'eventStatus', 'startTime', 'endTime'):
            if event.get(field) != match.get(field):
                preferred = priorities[match['sourceId']] < priorities[event['sourceId']]
                match['conflicts'].append({'field': field, 'sourceId': event['sourceId'],
                    'value': event.get(field), 'preferredSourceId': match['sourceId'] if preferred else None,
                    'resolved': preferred, 'resolution': 'higher_authority' if preferred else 'manual_review_required'})
                if not preferred:
                    match['confirmationStatus'] = 'conflicted'
    return sorted(groups, key=lambda e: (e['startsAt'], e['id']))


def validate(catalog, iso_codes=None):
    if catalog.get('schemaVersion') != 2 or catalog.get('minimumReaderVersion') != 2 or type(catalog.get('releaseSequence')) is not int or catalog.get('releaseSequence', 0) < 1:
        raise ValueError('Catalogue compatibility invalid')
    if not 0 <= len(catalog['events']) <= 10000 or not 0 < len(catalog['sources']) <= 1000:
        raise ValueError('Catalogue count invalid')
    sources = {s['id'] for s in catalog['sources']}
    if len(sources) != len(catalog['sources']):
        raise ValueError('Duplicate source IDs')
    ids, aliases = set(), set()
    published = datetime.fromisoformat(catalog['publishedAt'].replace('Z', '+00:00'))
    for event in catalog['events']:
        if event['id'] in ids or event['sourceId'] not in sources:
            raise ValueError('Duplicate ID or unknown source')
        ids.add(event['id'])
        for key, limit in [('id', 200), ('title', 1000), ('venue', 2000)]:
            value = event[key]
            if not isinstance(value, str) or not value.strip() or len(value) > limit or re.search(r'[<>\x00-\x1f\x7f]', value):
                raise ValueError('Invalid plain text: ' + key)
        if not re.fullmatch('[A-Z]{2}', event['countryCode']) or (iso_codes and event['countryCode'] not in iso_codes):
            raise ValueError('Invalid ISO country')
        if event['category'] not in CATEGORIES or event['confirmationStatus'] not in ('confirmed', 'unconfirmed', 'provisional', 'conflicted') or event['eventStatus'] not in ('scheduled', 'cancelled', 'postponed'):
            raise ValueError('Invalid event status/category')
        first, last = date.fromisoformat(event['startsAt']), date.fromisoformat(event.get('endsAt') or event['startsAt'])
        if last < first:
            raise ValueError('Reversed dates')
        if event.get('timeZone'):
            ZoneInfo(event['timeZone'])
        for key in ('startTime', 'endTime'):
            if event.get(key) and (not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', event[key]) or not event.get('timeZone')):
                raise ValueError('Invalid local clock')
        for key in ('sourceUrl', 'officialUrl'):
            if event.get(key):
                safe_url(event[key], {urlsplit(event[key]).hostname})
        for reference in event['sourceRefs']:
            if reference['sourceId'] not in sources:
                raise ValueError('Unknown provenance source')
        verified = datetime.fromisoformat(event['verifiedAt'].replace('Z', '+00:00'))
        if verified > published + timedelta(minutes=5):
            raise ValueError('Future verification timestamp')
        for alias in event.get('legacyIds', []):
            if not isinstance(alias, str) or len(alias) > 200 or alias in aliases:
                raise ValueError('Invalid/duplicate alias')
            aliases.add(alias)
        lat, lon = event.get('latitude'), event.get('longitude')
        if (lat is not None or lon is not None) and (not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)) or not -90 <= lat <= 90 or not -180 <= lon <= 180):
            raise ValueError('Invalid coordinates')
    if ids & aliases:
        raise ValueError('Alias conflicts with a canonical ID')


def publish(catalog, output):
    validate(catalog)
    output = Path(output)
    current = output / 'current.json'
    if current.exists() and load(current)['releaseSequence'] >= catalog['releaseSequence']:
        raise ValueError('Release sequence must increase, including rollback releases')
    version = catalog['version']
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,120}', version):
        raise ValueError('Unsafe version')
    payload = encoded(catalog)
    if len(payload) > 8 * 1024 * 1024:
        raise ValueError('Catalogue exceeds app byte limit')
    relative = f'releases/events-{version}.json'
    target = output / relative
    if target.exists() and target.read_bytes() != payload:
        raise ValueError('Immutable release already exists with different bytes')
    atomic(target, payload)
    manifest = {'kind': 'bonsai-event-catalog-manifest', 'schemaVersion': 1, 'minimumReaderVersion': 2,
                'releaseSequence': catalog['releaseSequence'], 'catalogVersion': version,
                'publishedAt': catalog['publishedAt'],
                'catalog': {'path': relative, 'sha256': hashlib.sha256(payload).hexdigest(), 'bytes': len(payload)}}
    atomic(current, encoded(manifest))  # last, after all validation and immutable bytes
    return manifest


def previous_feed(url, evidence):
    """Read the publisher's own previous manifest; failure aborts publication."""
    hosts = {urlsplit(url).hostname}
    fetcher = Fetcher(evidence)
    manifest_bytes, _ = fetcher.raw(url, hosts)
    manifest = json.loads(manifest_bytes)
    if len(manifest_bytes) > 65536 or manifest.get('kind') != 'bonsai-event-catalog-manifest' or manifest.get('schemaVersion') != 1:
        raise ValueError('Invalid previous manifest')
    file = manifest['catalog']
    if not re.fullmatch(r'releases/[A-Za-z0-9][A-Za-z0-9._-]*\.json', file['path']):
        raise ValueError('Unsafe previous payload path')
    data, _ = fetcher.raw(urljoin(url, file['path']), hosts)
    if len(data) != file['bytes'] or hashlib.sha256(data).hexdigest() != file['sha256']:
        raise ValueError('Previous published catalogue integrity mismatch')
    catalog = json.loads(data)
    validate(catalog)
    if catalog['releaseSequence'] != manifest['releaseSequence'] or catalog['version'] != manifest['catalogVersion']:
        raise ValueError('Previous manifest/payload mismatch')
    return catalog


def run(args):
    registry = load(args.config)
    if registry.get('schemaVersion') != 1 or not isinstance(registry.get('sources'), list):
        raise ValueError('Unsupported source registry')
    source_ids = [s['id'] for s in registry['sources']]
    if len(set(source_ids)) != len(source_ids):
        raise ValueError('Duplicate source registry IDs')
    curated_records = load(args.curated)['events']
    markets = load(args.markets)
    now = stamp()
    today = date.fromisoformat(now[:10])
    cache_path = Path(args.state)
    previous = load(cache_path) if cache_path.exists() else {'sources': {}}
    prior_catalog = previous_feed(args.previous_feed, args.evidence) if args.previous_feed else (load(args.previous) if args.previous else None)
    if args.previous_feed:
        previous = {'sources': {source['id']: {
            'definition': source, 'lastSuccessAt': source.get('lastSuccessAt'),
            'lastSuccessfulFetchAt': source.get('lastSuccessfulFetchAt'),
            'events': [e for e in prior_catalog['events'] if e['sourceId'] == source['id']]}
            for source in prior_catalog['sources']}}
    state = copy.deepcopy(previous)
    if args.fixture_dir and (Path(args.output).resolve() == (ROOT / 'web/catalog').resolve() or args.bundled):
        raise ValueError('Synthetic fixtures cannot write the production catalog or bundled seed')
    fetch = FixtureFetcher(args.fixture_dir) if args.fixture_dir else Fetcher(args.evidence)
    all_events, source_rows, alerts = [], [], []
    postcodes = load(ROOT / 'assets/events/de-postcodes.json')['postcodes']
    for source in registry['sources']:
        sid = source['id']
        prior = previous['sources'].get(sid, {})
        row = {k: copy.deepcopy(v) for k, v in source.items() if k not in ('allowedHosts',)}
        row.update(name=source['organization'], lastAttemptAt=now, lastSuccessAt=prior.get('lastSuccessAt'),
                   lastSuccessfulFetchAt=prior.get('lastSuccessfulFetchAt'), status='unknown', errors=[])
        if not source.get('enabled', True):
            row.update(status='disabled', confirmedFutureCount=0, importedEventCount=0)
            source_rows.append(row)
            continue
        events = []
        try:
            request_url = source['url']
            if source['adapter'] == 'tribe':
                parsed = urlsplit(request_url)
                query = parse_qs(parsed.query)
                query.update(ends_after=[(today - timedelta(days=1)).isoformat()], per_page=['50'], page=['1'])
                request_url = urlunsplit(parsed._replace(query=urlencode(query, doseq=True)))
            raw, metadata = fetch.get(source, request_url)
            row.update(metadata)
            mode = source['adapter']
            if mode == 'curated-evidence':
                records = [e for e in curated_records if e['sourceId'] == sid]
                events, errors = curated(source, raw, records, now)
                row['errors'] = errors
                if not records:
                    raise ValueError('No reviewed dated event records for this source')
            elif mode == 'ics':
                events = parse_ics(source, raw, metadata.get('lastSuccessfulFetchAt', now))
            elif mode == 'tribe':
                events, next_url, total = parse_tribe(source, raw, metadata.get('lastSuccessfulFetchAt', now), postcodes)
                visited = {source['url']}
                while next_url:
                    if next_url in visited or len(visited) >= 50:
                        raise ValueError('Invalid/excessive pagination')
                    visited.add(next_url)
                    page, _ = fetch.get(source, next_url)
                    more, next_url, _ = parse_tribe(source, page, now, postcodes)
                    events.extend(more)
                row['upstreamReportedCount'] = total
            elif mode == 'monitor':
                row.update(status='gap', gap='Reachable official source; no validated future-event parser/records in this release.')
            else:
                raise ValueError('Unknown controlled adapter')
            upcoming_prior = [e for e in prior.get('events', []) if (e.get('endsAt') or e['startsAt']) >= today.isoformat()]
            upcoming_new = [e for e in events if (e.get('endsAt') or e['startsAt']) >= today.isoformat()]
            if upcoming_prior and len(upcoming_new) < len(upcoming_prior) * 0.5 and not args.accept_count_drop:
                raise ValueError('Suspicious source count drop; explicit maintainer review required')
            if mode != 'monitor':
                if not events:
                    raise ValueError('Empty parsed event list')
                row['status'] = 'stale' if row['errors'] else 'healthy'
                if not row['errors']:
                    row['lastSuccessAt'] = stamp()
                    row['factsVerifiedAt'] = max(e['verifiedAt'] for e in events)
            state['sources'][sid] = {'events': events, 'lastSuccessAt': row['lastSuccessAt'],
                                     'lastSuccessfulFetchAt': row['lastSuccessfulFetchAt'], 'definition': source}
        except Exception as error:
            row.update(status='error', errors=[{'code': type(error).__name__, 'message': str(error)[:500]}])
            events = copy.deepcopy(prior.get('events', []))
            for event in events:
                event['confirmationStatus'] = 'unconfirmed'
            row['retainedLastGood'] = bool(events)
        events = [e for e in events if (e.get('endsAt') or e['startsAt']) >= today.isoformat()]
        row['importedEventCount'] = len(events)
        row['confirmedFutureCount'] = sum(e['confirmationStatus'] == 'confirmed' and e['eventStatus'] == 'scheduled' for e in events)
        row['firstFutureDate'] = min((e['startsAt'] for e in events), default=None)
        if row['status'] in ('error', 'stale', 'gap'):
            alerts.append({'sourceId': sid, 'status': row['status'], 'errors': row['errors']})
        all_events.extend(events)
        source_rows.append(row)
    # Removing a registry entry is an intentional retirement, not permission to
    # leave its former catalogue rows permanently visible in clients.
    configured_ids = {s['id'] for s in registry['sources']}
    for sid, prior in previous['sources'].items():
        if sid not in configured_ids and prior.get('definition'):
            definition = prior['definition']
            source_rows.append({**definition, 'name': definition['organization'],
                'enabled': False, 'status': 'disabled', 'retiredAt': now,
                'lastAttemptAt': now, 'lastSuccessAt': prior.get('lastSuccessAt'),
                'errors': [], 'confirmedFutureCount': 0, 'importedEventCount': 0})
    events = deduplicate(all_events, source_rows)
    coverage = []
    for market in markets['markets']:
        country = market['countryCode']
        relevant = [s for s in source_rows if country in s['countryCodes']]
        selected = [e for e in events if e['countryCode'] == country and e['confirmationStatus'] == 'confirmed' and e['eventStatus'] == 'scheduled']
        coverage.append({**market, 'sourceIds': [s['id'] for s in relevant],
            'reachableSources': sum(s.get('httpStatus') == 200 for s in relevant),
            'functionalImportSources': sum(s['confirmedFutureCount'] > 0 and s['status'] == 'healthy' and any(e['countryCode'] == country and e['sourceId'] == s['id'] for e in events) for s in relevant),
            'confirmedFutureCount': len(selected), 'firstFutureDate': min((e['startsAt'] for e in selected), default=None),
            'gap': None if selected else 'No confirmed future event in this country in the validated catalog. Official source reachability is not event coverage.'})
    sequence = args.sequence or int(datetime.now(timezone.utc).timestamp())
    if prior_catalog and sequence <= prior_catalog['releaseSequence']:
        raise ValueError('Sequence must exceed the previous published release')
    version = args.version or f'{today.isoformat()}.{sequence}'
    published = stamp()
    catalog = {'schemaVersion': 2, 'minimumReaderVersion': 2, 'releaseSequence': sequence,
        'version': version, 'publishedAt': published, 'verifiedAt': published, 'coverageStart': today.isoformat(),
        'coverageEnd': max([today + timedelta(days=366)] + [date.fromisoformat(e.get('endsAt') or e['startsAt']) for e in events]).isoformat(),
        'completeSourceIds': [s['id'] for s in source_rows], 'sources': source_rows, 'events': events,
        'targetMarkets': markets['markets'], 'countryCoverage': coverage,
        'scope': 'Initial explicit target markets; selected verified records, not exhaustive worldwide coverage.',
        'syntheticFixture': bool(args.fixture_dir),
        'intentionalEmpty': bool(args.accept_count_drop and not events),
        'coordinateAttribution': 'City/postal centroids: GeoNames via Open-Meteo, CC BY 4.0; exact source coordinates where indicated.'}
    validate(catalog, set(markets['isoAlpha2']))
    report = {'attemptedAt': now, 'version': version, 'eventCount': len(events),
              'sources': source_rows, 'countryCoverage': coverage, 'alerts': alerts, 'published': False}
    # Report remains available even if the global gate refuses publication.
    atomic(args.report, encoded(report))
    if not events and not args.accept_count_drop:
        raise ValueError('No event catalogue to publish; previous manifest retained')
    if prior_catalog:
        active_old = [e for e in prior_catalog['events'] if (e.get('endsAt') or e['startsAt']) >= today.isoformat()]
        if len(events) < len(active_old) * 0.5 and not args.accept_count_drop:
            raise ValueError('Global count-drop gate: previous manifest retained')
    manifest = publish(catalog, args.output)
    atomic(cache_path, encoded(state))
    if args.bundled:
        atomic(args.bundled, encoded(catalog))
    report.update(published=True, manifest=manifest)
    atomic(args.report, encoded(report))
    print(json.dumps({'published': True, 'version': version, 'events': len(events),
                      'countriesWithConfirmedEvents': sum(c['confirmedFutureCount'] > 0 for c in coverage),
                      'targetCountries': len(coverage), 'alerts': len(alerts), 'report': args.report}))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default=str(ROOT / 'catalog/sources.json'))
    parser.add_argument('--curated', default=str(ROOT / 'catalog/curated-events.json'))
    parser.add_argument('--markets', default=str(ROOT / 'catalog/markets.json'))
    parser.add_argument('--output', default=str(ROOT / 'web/catalog'))
    parser.add_argument('--state', default=str(ROOT / 'catalog/last-good.json'))
    parser.add_argument('--report', default=str(ROOT / 'catalog/health-report.json'))
    parser.add_argument('--evidence', default=str(ROOT / '.dart_tool/event-source-evidence'))
    parser.add_argument('--bundled')
    parser.add_argument('--previous')
    parser.add_argument('--previous-feed', help='Configured publisher HTTPS manifest; required after public hosting exists, fetch failure stops publication')
    parser.add_argument('--fixture-dir', help='Explicit synthetic QA responses <source-id>.raw; requires isolated output, cannot update bundled seed')
    parser.add_argument('--sequence', type=int)
    parser.add_argument('--version')
    parser.add_argument('--accept-count-drop', action='store_true', help='Only after explicit review of intended withdrawals')
    parser.add_argument('--rollback', help='Old catalog JSON: republish facts with a NEW sequence/version, retain factual verifiedAt')
    args = parser.parse_args()
    if args.rollback:
        catalog = load(args.rollback)
        catalog['restoresVersion'] = catalog['version']
        catalog.update(releaseSequence=args.sequence or int(time.time()), version=args.version or 'rollback-' + str(int(time.time())), publishedAt=stamp())
        print(json.dumps(publish(catalog, args.output)))
    else:
        run(args)


if __name__ == '__main__':
    main()
