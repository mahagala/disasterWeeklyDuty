import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('feeds', Path(__file__).resolve().parents[1] / 'scripts/update_feeds.py')
feeds = importlib.util.module_from_spec(spec)
spec.loader.exec_module(feeds)
RSS = b'<?xml version="1.0"?><rss xmlns:gdacs="https://example.org"><channel><item><title>Flood</title><gdacs:pubDate>Mon, 28 Sep 2026 01:00:00 GMT</gdacs:pubDate></item></channel></rss>'


class FeedTests(unittest.TestCase):
    def test_retired_source_not_downloaded_or_counted_as_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            directory = root / 'data'
            directory.mkdir()
            manifest = directory / 'manifest.json'
            manifest.write_text(json.dumps({'feeds': {'ercc': {'status': 'stale', 'error': 'HTTP 500'}}}))
            output = root / 'output.txt'
            calls = []
            def mock_update(key, source, url, directory, previous, now, appname):
                calls.append((key, source, url))
                return key, {'status': 'ok', 'count': 1, 'error': None}
            with patch.object(feeds, 'ROOT', root), patch.object(feeds, 'update_one', side_effect=mock_update), patch.dict('os.environ', {'GITHUB_OUTPUT': str(output), 'GITHUB_STEP_SUMMARY': ''}):
                feeds.main()
            self.assertEqual({key for key, _, _ in calls}, {'gdacs7d', 'gdacsEq3m', 'gdacsTc3m', 'gdacsFl3m', 'copernicus', 'usgs', 'reliefweb'})
            self.assertFalse(any('ercc' in url.lower() for _, _, url in calls))
            self.assertNotIn('ercc', json.loads(manifest.read_text())['feeds'])
            self.assertEqual(output.read_text(), 'degraded=false\n')

    def test_namespaced_date(self):
        self.assertEqual(feeds.validate(RSS, 'gdacs'), 1)

    def test_reject_html_empty_and_invalid_dates(self):
        for body in (b'<html>error</html>', b'<rss><channel/></rss>', RSS.replace(b'Mon, 28 Sep 2026 01:00:00 GMT', b'invalid')):
            with self.assertRaises((ValueError, TypeError)):
                feeds.validate(body, 'gdacs')

    def test_last_good_data_survives_bad_response(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            with patch.object(feeds, 'download', return_value=RSS):
                _, good = feeds.update_one('gdacs', 'gdacs', 'https://example.org', directory, {}, '2026-09-28T01:00:00Z')
            for failure in (ValueError('來源回傳 HTTP 503'), TimeoutError()):
                with patch.object(feeds, 'download', side_effect=failure):
                    _, bad = feeds.update_one('gdacs', 'gdacs', 'https://example.org', directory, {'gdacs': good}, '2026-09-28T02:00:00Z')
                self.assertEqual(bad['status'], 'stale')
                self.assertEqual(bad['lastSuccessAt'], good['lastSuccessAt'])
                self.assertEqual((directory / 'gdacs.xml').read_bytes(), RSS)
            with patch.object(feeds, 'download', return_value=b'<html>Challenge</html>'):
                _, bad = feeds.update_one('gdacs', 'gdacs', 'https://example.org', directory, {'gdacs': good}, 'later')
            self.assertTrue(bad['available'])
            self.assertEqual((directory / 'gdacs.xml').read_bytes(), RSS)

    def test_failure_without_cache(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(feeds, 'download', side_effect=TimeoutError()):
            _, result = feeds.update_one('gdacs', 'gdacs', 'https://example.org', Path(folder), {}, 'now')
            self.assertEqual(result['status'], 'error')
            self.assertFalse(result['available'])

    def test_copernicus_json_is_independent_and_retains_last_good_snapshot(self):
        record = {'code': 'EMSR939', 'name': 'Flood in Ecuador',
                  'activationTime': '2026-12-07T14:15:00', 'n_products': 0}
        body = json.dumps({'results': [record]}).encode()
        for invalid in (b'{"results":[]}', b'{"error":"unavailable"}',
                        json.dumps({'results': [dict(record, activationTime='not a date')]}).encode()):
            with self.assertRaises(ValueError):
                feeds.validate(invalid, 'copernicus')
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            with patch.object(feeds, 'download', return_value=body):
                _, good = feeds.update_one('copernicus', 'copernicus', 'https://example.org', directory, {}, 'first')
            self.assertEqual(good['status'], 'ok')
            self.assertEqual(good['count'], 1)
            self.assertEqual(good['file'], 'copernicus.json')
            with patch.object(feeds, 'download', return_value=b'{"results":[]}'):
                _, stale = feeds.update_one('copernicus', 'copernicus', 'https://example.org',
                                            directory, {'copernicus': good}, 'later')
            self.assertEqual(stale['status'], 'stale')
            self.assertEqual(stale['lastSuccessAt'], 'first')
            self.assertEqual((directory / 'copernicus.json').read_bytes(), body)

    def test_reliefweb_unconfigured_never_requests(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(feeds, 'download') as download:
            _, result = feeds.update_one('reliefweb', 'reliefweb', 'https://example.org', Path(folder), {}, 'now')
            self.assertEqual(result['status'], 'unconfigured')
            download.assert_not_called()

    def test_reliefweb_v2_fields(self):
        body = json.dumps({'data': [{'id': 1, 'fields': {'title': 'Flood', 'url': 'https://reliefweb.int/report/example', 'date': {'created': '2026-09-28T01:00:00Z'}}}]}).encode()
        self.assertEqual(feeds.validate(body, 'reliefweb'), 1)
        with self.assertRaises(ValueError):
            feeds.validate(b'{"error":"denied"}', 'reliefweb')

    def test_reliefweb_snapshot_hides_appname(self):
        secret = 'approved-appname-123'
        link = 'https://api.reliefweb.int/v2/reports?appname=' + secret
        body = json.dumps({'href': link, 'links': {'self': {'href': link}, 'next': {'href': link + '&offset=1'}},
                           'totalCount': 1, 'count': 1,
                           'data': [{'id': 1, 'href': link, 'fields': {'title': 'Flood', 'url': 'https://reliefweb.int/report/example',
                                                                       'date': {'created': '2026-09-28T01:00:00Z'}}}]}).encode()
        with tempfile.TemporaryDirectory() as folder, patch.object(feeds, 'download', return_value=body):
            _, result = feeds.update_one('reliefweb', 'reliefweb', 'https://example.org', Path(folder), {}, 'now', secret)
            saved = (Path(folder) / 'reliefweb.json').read_bytes()
        self.assertEqual(result['status'], 'ok')
        self.assertNotIn(secret.encode(), saved)
        self.assertEqual(feeds.validate(saved, 'reliefweb'), 1)
        self.assertEqual(result['sha256'], hashlib.sha256(saved).hexdigest())


if __name__ == '__main__':
    unittest.main()
