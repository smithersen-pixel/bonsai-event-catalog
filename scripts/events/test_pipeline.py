import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
import io
from types import SimpleNamespace
from unittest.mock import patch

from build_catalog import curated, deduplicate, encoded, fingerprint, parse_ics, publish, run, safe_url, validate

NOW = '2026-11-13T21:00:00Z'
SOURCE = {'id': 'official', 'url': 'https://organizer.example/events/one',
          'authority': 'organizer', 'priority': 10, 'countryCodes': ['NZ'],
          'timeZone': 'Pacific/Auckland', 'city': 'Hamilton', 'venue': 'Hamilton'}


def record(**changes):
    value = {'id': 'event-2027', 'title': 'Annual Show', 'venue': 'Hall, Hamilton',
        'startsAt': '2027-10-09', 'endsAt': '2027-10-10', 'countryCode': 'NZ',
        'category': 'exhibition', 'timeZone': 'Pacific/Auckland',
        'officialUrl': SOURCE['url'], 'sourceUrl': SOURCE['url'], 'sourceId': 'official',
        'verifiedAt': NOW, 'updatedAt': NOW, 'manualVerifiedAt': NOW,
        'evidence': ['Annual Show', '9–10 October 2027'], 'aliases': ['Annual Show'],
        'reviewedContentFingerprint': fingerprint('Annual Show 9–10 October 2027'),
        'legacyIds': [], 'conflicts': [], 'confirmationStatus': 'confirmed',
        'eventStatus': 'scheduled', 'internationalHighlight': False,
        'sourceRefs': [{'sourceId': 'official', 'url': SOURCE['url'], 'verifiedAt': NOW, 'authority': 'organizer'}]}
    value.update(changes)
    return value


def catalog(**changes):
    value = {'schemaVersion': 2, 'minimumReaderVersion': 2, 'releaseSequence': 1,
        'version': 'test-1', 'publishedAt': NOW, 'events': [record()], 'sources': [SOURCE]}
    value.update(changes)
    return value


class PipelineTest(unittest.TestCase):
    def test_http_success_does_not_refresh_manual_facts(self):
        events, errors = curated(SOURCE, '<h1>Annual Show</h1><p>9–10 October 2027</p>'.encode(), [record()], '2026-11-14T21:00:00Z')
        self.assertFalse(errors)
        self.assertEqual(events[0]['verifiedAt'], NOW)
        self.assertEqual(events[0]['confirmationStatus'], 'confirmed')

    def test_venue_and_bonsai_program_outside_reviewed_date_remain_required(self):
        data = record(evidenceRegion={'start': 'Annual Show', 'end': 'Tickets'},
                      pageEvidence=['Bonsai zone', 'Park Hall'])
        for extra, expected in [('Bonsai zone Park Hall', 'confirmed'),
                                ('Park Hall', 'unconfirmed'), ('Bonsai zone', 'unconfirmed')]:
            page = ('Annual Show 9–10 October 2027 Tickets ' + extra).encode()
            events, _ = curated(SOURCE, page, [data], NOW)
            self.assertEqual(events[0]['confirmationStatus'], expected)
            self.assertNotIn('pageEvidence', events[0])

    def test_changed_date_is_unconfirmed_and_old_verification_retained(self):
        events, errors = curated(SOURCE, b'<h1>Annual Show</h1><p>16-17 October 2027</p>', [record()], NOW)
        self.assertEqual(events[0]['confirmationStatus'], 'unconfirmed')
        self.assertEqual(events[0]['verifiedAt'], NOW)
        self.assertEqual(errors[0]['code'], 'evidence_changed')

    def test_stale_manual_facts_are_not_freshened_by_page(self):
        events, _ = curated(SOURCE, 'Annual Show 9–10 October 2027'.encode(), [record()], '2027-03-01T21:00:00Z')
        self.assertEqual(events[0]['confirmationStatus'], 'unconfirmed')

    def test_added_cancellation_invalidates_unchanged_date_anchors(self):
        events, errors = curated(SOURCE, 'Annual Show 9–10 October 2027 CANCELLED'.encode(), [record()], NOW)
        self.assertEqual(events[0]['confirmationStatus'], 'unconfirmed')
        self.assertEqual(errors[0]['code'], 'evidence_changed')

    def test_reviewed_calendar_region_ignores_cookie_banner_but_not_factual_edits(self):
        reviewed = record(evidenceRegion={'start': 'Calendar 2027', 'end': 'Footer'},
            reviewedContentFingerprint=fingerprint('Calendar 2027 Annual Show 9–10 October 2027'))
        for banner in ['', 'Cookie choices changed']:
            events, errors = curated(SOURCE, ('Calendar 2027 Annual Show 9–10 October 2027 Footer ' + banner).encode(), [reviewed], NOW)
            self.assertFalse(errors)
            self.assertEqual(events[0]['confirmationStatus'], 'confirmed')
        for body in ['Calendar 2027 Annual Show 9–10 October 2027 CANCELLED Footer',
                     'Calendar 2028 Annual Show 9–10 October 2027 Footer',
                     'Calendar 2027 Annual Show 16–17 October 2027 Footer']:
            events, errors = curated(SOURCE, body.encode(), [reviewed], NOW)
            self.assertEqual(events[0]['confirmationStatus'], 'unconfirmed')
            self.assertTrue(errors)

    def test_ics_utc_uses_venue_local_calendar_day_and_includes_2028(self):
        raw = b'BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:x\nDTSTART:20281006T200000Z\nDTEND:20281008T020000Z\nSUMMARY:Hamilton 2028\nEND:VEVENT\nEND:VCALENDAR'
        event = parse_ics(SOURCE, raw, NOW)[0]
        self.assertEqual(event['startsAt'], '2028-10-07')
        self.assertEqual(event['endsAt'], '2028-10-08')
        self.assertEqual(event['startTime'], '09:00')
        self.assertEqual(event['endTime'], '15:00')

    def test_ics_all_day_end_is_exclusive_without_timezone_shift(self):
        raw = b'BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:x\nDTSTART;VALUE=DATE:20270220\nDTEND;VALUE=DATE:20270222\nSUMMARY:The Trophy\nEND:VEVENT\nEND:VCALENDAR'
        event = parse_ics(SOURCE, raw, NOW)[0]
        self.assertEqual(event['startsAt'], '2027-02-20')
        self.assertEqual(event['endsAt'], '2027-02-21')
        self.assertIsNone(event['startTime'])

    def test_unsupported_recurring_feed_fails_instead_of_silent_incomplete_import(self):
        raw = b'BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:x\nDTSTART:20281006T200000Z\nRRULE:FREQ=WEEKLY\nSUMMARY:Show\nEND:VEVENT\nEND:VCALENDAR'
        with self.assertRaises(ValueError):
            parse_ics(SOURCE, raw, NOW)

    def test_same_title_alias_across_years_does_not_merge(self):
        a, b = record(), record(id='event-2028', startsAt='2028-10-07', endsAt='2028-10-08')
        result = deduplicate([a, b], [SOURCE])
        self.assertEqual(len(result), 2)
        validate(catalog(events=result))

    def test_explicit_legacy_id_merges_and_official_source_wins_conflict(self):
        other = {**SOURCE, 'id': 'association', 'priority': 30, 'authority': 'federation'}
        official = record(legacyIds=['association-old'])
        secondary = record(id='association-old', sourceId='association', startsAt='2027-10-08')
        merged = deduplicate([secondary, official], [SOURCE, other])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]['startsAt'], '2027-10-09')
        self.assertTrue(merged[0]['conflicts'][0]['resolved'])

    def test_equal_authority_conflict_is_flagged(self):
        a = record(legacyIds=['alternate'])
        b = record(id='alternate', startsAt='2027-10-08')
        self.assertEqual(deduplicate([a, b], [SOURCE])[0]['confirmationStatus'], 'conflicted')

    def test_invalid_country_zone_markup_and_date_are_rejected(self):
        for changes in [{'countryCode': 'ZZ'}, {'timeZone': 'bad/time'}, {'title': '<script>x</script>'}, {'startsAt': '2027-02-30'}]:
            with self.subTest(changes=changes), self.assertRaises((ValueError, KeyError)):
                validate(catalog(events=[record(**changes)]), {'NZ'})

    def test_only_reviewed_https_hosts(self):
        for url in ['http://organizer.example/x', 'https://evil.example/x', 'https://user:pass@organizer.example/x', 'https://organizer.example:8443/x']:
            with self.subTest(url=url), self.assertRaises(ValueError):
                safe_url(url, {'organizer.example'})

    def test_atomic_manifest_hash_downgrade_and_new_sequence_rollback(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            first = publish(catalog(), path)
            raw = (path / first['catalog']['path']).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), first['catalog']['sha256'])
            self.assertEqual(len(raw), first['catalog']['bytes'])
            original = (path / 'current.json').read_bytes()
            with self.assertRaises(ValueError):
                publish(catalog(events=[record(title='<bad>')]), path)
            self.assertEqual((path / 'current.json').read_bytes(), original)
            with self.assertRaises(ValueError):
                publish(catalog(), path)
            restored = catalog(version='test-2', releaseSequence=2, restoresVersion='older-reviewed-catalog')
            publish(restored, path)
            self.assertEqual(json.loads((path / 'current.json').read_text())['releaseSequence'], 2)


class PublisherIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.source = {**SOURCE, 'organization': 'Synthetic test organizer',
            'enabled': True, 'adapter': 'ics', 'allowedHosts': ['organizer.example']}
        self.write('sources.json', {'schemaVersion': 1, 'sources': [self.source]})
        self.write('curated.json', {'events': []})
        self.write('markets.json', {'markets': [{'countryCode': 'NZ'}], 'isoAlpha2': ['NZ']})
        self.args = SimpleNamespace(config=str(self.path/'sources.json'), curated=str(self.path/'curated.json'),
            markets=str(self.path/'markets.json'), state=str(self.path/'state.json'),
            output=str(self.path/'published'), report=str(self.path/'report.json'), evidence=str(self.path/'evidence'),
            fixture_dir=str(self.path), previous=None, previous_feed=None, bundled=None,
            sequence=1, version='integration-1', accept_count_drop=False)
        self.calendar(3)
        self.run_pipeline()

    def write(self, name, data):
        (self.path/name).write_bytes(encoded(data))

    def calendar(self, count):
        data = 'BEGIN:VCALENDAR\n' + ''.join(
            f'BEGIN:VEVENT\nUID:event-{i}\nDTSTART;VALUE=DATE:2030010{i+1}\nSUMMARY:Test event {i}\nEND:VEVENT\n'
            for i in range(count)) + 'END:VCALENDAR\n'
        (self.path/'official.raw').write_text(data, encoding='utf-8')

    def run_pipeline(self):
        with redirect_stdout(io.StringIO()):
            report = run(self.args)
        self.args.sequence += 1
        self.args.version = 'integration-' + str(self.args.sequence)
        return report

    def test_source_count_drop_retains_old_facts_without_freshening(self):
        previous = json.loads((self.path/'state.json').read_text())['sources']['official']['events']
        self.calendar(1)
        report = self.run_pipeline()
        self.assertEqual(report['eventCount'], 3)
        self.assertEqual(report['sources'][0]['status'], 'error')
        published = json.loads((self.path/'published'/report['manifest']['catalog']['path']).read_text())
        self.assertTrue(all(e['confirmationStatus'] == 'unconfirmed' for e in published['events']))
        self.assertEqual(published['events'][0]['verifiedAt'], previous[0]['verifiedAt'])

    def test_timeout_preserves_cache(self):
        with patch('build_catalog.FixtureFetcher.get', side_effect=TimeoutError('simulated timeout')):
            report = self.run_pipeline()
        self.assertEqual(report['eventCount'], 3)
        self.assertTrue(report['sources'][0]['retainedLastGood'])
        self.assertEqual(report['sources'][0]['errors'][0]['code'], 'TimeoutError')

    def test_empty_response_preserves_cache(self):
        (self.path/'official.raw').write_bytes(b'')
        report = self.run_pipeline()
        self.assertEqual(report['eventCount'], 3)
        self.assertEqual(report['sources'][0]['status'], 'error')

    def test_disable_last_source_requires_explicit_count_drop_review(self):
        old = (self.path/'published/current.json').read_bytes()
        self.source['enabled'] = False
        self.write('sources.json', {'schemaVersion': 1, 'sources': [self.source]})
        with self.assertRaises(ValueError):
            self.run_pipeline()
        self.assertEqual((self.path/'published/current.json').read_bytes(), old)
        self.args.accept_count_drop = True
        report = self.run_pipeline()
        self.assertEqual(report['eventCount'], 0)
        self.assertEqual(report['sources'][0]['status'], 'disabled')

    def test_removed_source_is_retired_for_client_snapshot(self):
        self.write('sources.json', {'schemaVersion': 1, 'sources': []})
        self.args.accept_count_drop = True
        report = self.run_pipeline()
        self.assertEqual(report['eventCount'], 0)
        self.assertEqual(report['sources'][0]['id'], 'official')
        self.assertEqual(report['sources'][0]['status'], 'disabled')


if __name__ == '__main__':
    unittest.main(verbosity=2)
