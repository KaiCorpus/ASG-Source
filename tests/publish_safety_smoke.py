"""No-network publisher safety regression tests; synthetic client and fixtures only."""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch, Mock

ROOT = Path(__file__).resolve().parents[1]
interfaces = {line.split(':', 1)[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:] if ':' in line}
if interfaces != {'lo'} or any(line.split()[1] == '00000000' for line in Path('/proc/net/route').read_text().splitlines()[1:]):
    raise SystemExit('Refusing to run publisher tests outside isolated network namespace.')
sys.path.insert(0, str(ROOT / 'source'))
import server_publish as pub

CHANNEL = 'UC' + 'S' * 22
ID1, ID2, ID3, ID4 = 'SYNTH000001', 'SYNTH000002', 'SYNTH000003', 'SYNTH000004'
NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)
STAMP = '2026-01-01T00:00:00Z'


def playlist_row(vid):
    return {'contentDetails': {'videoId': vid}}


def detail_row(vid, privacy='public', **changes):
    row = {'id': vid, 'snippet': {'channelId': CHANNEL, 'publishedAt': STAMP, 'title': 'Synthetic'},
           'status': {'privacyStatus': privacy}}
    for k, v in changes.items():
        row[k].update(v)
    return row


class FakeClient:
    def __init__(self):
        self.public = False
        self.calls = []
    def channel(self):
        self.calls.append('channel')
        return {'channel_id': CHANNEL}
    def start(self, metadata, size):
        self.calls.append('start')
        if metadata['status']['privacyStatus'] != 'private':
            raise AssertionError('public upload requested')
        return 'https://www.googleapis.com/upload/youtube/synthetic'
    def transfer(self, session, data, content_range):
        self.calls.append('transfer')
        return (200, {}, {'id': ID1})
    def video(self, vid):
        self.calls.append('video')
        return {'id': vid, 'status': {'privacyStatus': 'public' if self.public else 'private',
                'uploadStatus': 'processed'}, 'processingDetails': {'processingStatus': 'succeeded'},
                'snippet': {'publishedAt': STAMP, 'channelId': CHANNEL}}
    def make_public(self, *args, **kwargs):
        self.calls.append('make_public')
        self.public = True
        return 'public'


class Safety(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='asg-publish-safety-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.job = self.root / 'job'
        self.ledger = self.root / 'ledger'
        self.job.mkdir()
        self.ledger.mkdir()
        b = b'synthetic fixture for hash binding only'
        (self.job / 'final.mp4').write_bytes(b)
        (self.job / 'edition.json').write_text(json.dumps({'event_id': 'SYNTHETIC-TEST', 'title': 'Synthetic title', 'description': 'Synthetic only'}))
        (self.job / 'qc.json').write_text(json.dumps({'status': 'PASS', 'event_id': 'SYNTHETIC-TEST', 'sha256': hashlib.sha256(b).hexdigest()}))
        self.token = self.root / 'nonexistent-token.json'
        self.env = patch.dict(os.environ, {'HOME': str(self.root), 'ATH_YOUTUBE_ENABLED': '1'}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.channel = patch.object(pub, 'CHANNEL_ID', CHANNEL)
        self.channel.start()
        self.addCleanup(self.channel.stop)
        self.block = patch.object(pub, 'request', side_effect=AssertionError('No real network'))
        self.block.start()
        self.addCleanup(self.block.stop)
        self.qc = patch.object(pub, 'presentation_passed', return_value=True)
        self.qc.start()
        self.addCleanup(self.qc.stop)

    def publish(self, **kwargs):
        return pub.publish_job(self.job, ledger_dir=self.ledger, token_path=self.token, **kwargs)

    def test_01_missing_gate_blocks_before_token_read_or_upload(self):
        with patch.object(pub, 'token_file', side_effect=AssertionError('token discovery forbidden')), patch.object(pub, 'YouTube', side_effect=AssertionError('account forbidden')):
            self.assertEqual(self.publish(), {'status': 'held', 'reason': 'publication_eligibility_required'})
            self.assertEqual(self.publish(before_public=True), {'status': 'held', 'reason': 'publication_eligibility_required'})

    def test_02_inner_publish_required_even_with_mock_client(self):
        with patch.object(pub, 'YouTube', side_effect=AssertionError('account forbidden')):
            with self.assertRaisesRegex(pub.PublishIssue, 'publication_eligibility_required'):
                pub._publish(self.job, self.ledger, self.token)

    def test_03_disabled_default_holds_all_account_construction(self):
        os.environ.pop('ATH_YOUTUBE_ENABLED')
        with patch.object(pub, 'token_file', side_effect=AssertionError('token discovery forbidden')):
            self.assertEqual(pub.preflight(self.token), {'status': 'held', 'reason': 'youtube_disabled'})
            self.assertEqual(self.publish(before_public=lambda: True), {'status': 'held', 'reason': 'youtube_disabled'})
        with self.assertRaisesRegex(pub.PublishIssue, 'youtube_disabled'):
            pub.YouTube(self.token)

    def test_04_unconfigured_channel_holds_before_account_construction(self):
        with patch.object(pub, 'CHANNEL_ID', 'REQUIRES_OWNER_CONFIG'), patch.object(pub, 'token_file', side_effect=AssertionError('token discovery forbidden')):
            self.assertEqual(pub.preflight(self.token), {'status': 'held', 'reason': 'youtube_channel_unconfigured'})
            self.assertEqual(self.publish(before_public=lambda: True), {'status': 'held', 'reason': 'youtube_channel_unconfigured'})

    def test_05_false_or_truthy_nonstrict_gate_blocks_before_upload(self):
        with patch.object(pub, 'YouTube', side_effect=AssertionError('account forbidden')), patch.object(pub, 'token_file', side_effect=AssertionError('token discovery forbidden')):
            for value in (False, 1, 'yes', {}, None):
                with self.subTest(value=value):
                    self.assertEqual(self.publish(before_public=lambda: value), {'status': 'held', 'reason': 'edition_no_longer_eligible'})

    def test_06_exception_is_sanitized_and_holds(self):
        def fail():
            raise RuntimeError('PRIVATE SYNTHETIC DETAIL')
        with patch.object(pub, 'YouTube', side_effect=AssertionError('account forbidden')):
            result = self.publish(before_public=fail)
            self.assertEqual(result, {'status': 'deferred', 'reason': 'publication_eligibility_unavailable'})

    def test_07_stale_gate_rechecked_before_public_mock(self):
        client = FakeClient()
        gate = Mock(side_effect=[True, False])
        with patch.object(pub, 'YouTube', return_value=client):
            self.assertEqual(self.publish(before_public=gate), {'status': 'held', 'reason': 'edition_no_longer_eligible'})
        self.assertEqual(gate.call_count, 2)
        self.assertIn('start', client.calls)
        self.assertNotIn('make_public', client.calls)
        self.assertFalse(client.public)

    def test_08_valid_gate_mock_private_then_public(self):
        client = FakeClient()
        gate = Mock(return_value=True)
        with patch.object(pub, 'YouTube', return_value=client):
            result = self.publish(before_public=gate)
        self.assertEqual(result['status'], 'published')
        self.assertEqual(gate.call_count, 2)
        self.assertEqual(client.calls.count('make_public'), 1)

    def test_09_method_also_requires_gate(self):
        client = object.__new__(pub.YouTube)
        with patch.object(client, 'json', side_effect=AssertionError('API forbidden')):
            with self.assertRaisesRegex(pub.PublishIssue, 'publication_eligibility_required'):
                client.make_public(ID1, True, {})
            with self.assertRaisesRegex(pub.PublishIssue, 'edition_no_longer_eligible'):
                client.make_public(ID1, True, {}, before_public=lambda: 1)

    def history(self, playlist, detail, *extra):
        client = object.__new__(pub.YouTube)
        client.uploads_playlist = 'SYNTHETIC'
        with patch.object(client, 'json', side_effect=[(200, {}, playlist), (200, {}, detail), *extra]):
            return client.public_history(NOW)

    def test_10_missing_videos_detail_held(self):
        with self.assertRaisesRegex(pub.PublishIssue, 'incomplete_channel_history'):
            self.history({'items': [playlist_row(ID1)]}, {'items': []})

    def test_11_malformed_playlist_rows_held(self):
        for row in ({}, None, {'contentDetails': {}}, playlist_row('bad')):
            with self.subTest(row=row), self.assertRaisesRegex(pub.PublishIssue, 'incomplete_channel_history'):
                self.history({'items': [row]}, {'items': []})

    def test_12_extraneous_or_duplicate_detail_ids_held(self):
        for details in ([detail_row(ID1), detail_row(ID1)], [detail_row(ID2)], [None], [{}]):
            with self.subTest(details=details), self.assertRaisesRegex(pub.PublishIssue, 'incomplete_channel_history'):
                self.history({'items': [playlist_row(ID1)]}, {'items': details})

    def test_13_duplicate_playlist_ids_held(self):
        with self.assertRaisesRegex(pub.PublishIssue, 'incomplete_channel_history'):
            self.history({'items': [playlist_row(ID1), playlist_row(ID1)]}, {'items': [detail_row(ID1)]})

    def test_14_bad_channel_or_status_held(self):
        for row in (detail_row(ID1, snippet={'channelId': 'wrong'}), detail_row(ID1, 'mystery'), detail_row(ID1, []), detail_row(ID1, 'public', snippet={'liveBroadcastContent': {}}), detail_row(ID1, 'public', snippet={'publishedAt': 'invalid'})):
            with self.subTest(row=row), self.assertRaisesRegex(pub.PublishIssue, 'incomplete_channel_history'):
                self.history({'items': [playlist_row(ID1)]}, {'items': [row]})

    def test_15_legitimate_private_unlisted_and_scheduled_excluded(self):
        rows = [detail_row(ID1), detail_row(ID2, 'private'), detail_row(ID3, 'unlisted'),
                detail_row(ID4, 'public', status={'publishAt': '2027-01-01T00:00:00Z'})]
        out = self.history({'items': [playlist_row(row['id']) for row in rows]}, {'items': rows})
        self.assertEqual([row['video_id'] for row in out], [ID1])

    def test_16_old_or_malformed_cache_rejected(self):
        p = self.root / 'old-history.json'
        base = dict(channel_id=CHANNEL, checked_at=NOW.isoformat(), videos=[])
        p.write_text(json.dumps(base))
        self.assertIsNone(pub.cached_channel_history(p, NOW))
        base.update(history_version=2, videos=[{'channel_id': CHANNEL, 'privacy_status': 'public'}])
        p.write_text(json.dumps(base))
        self.assertIsNone(pub.cached_channel_history(p, NOW))

    def test_17_exact_two_page_window_accepted_and_cache_bound(self):
        first = [f'SYNTH{i:06d}' for i in range(50)]
        second = [f'SYNTH{i:06d}' for i in range(50, 100)]
        playlist = lambda ids, token: {'items': [playlist_row(v) for v in ids], 'nextPageToken': token}
        details = lambda ids: {'items': [detail_row(v) for v in ids]}
        client = object.__new__(pub.YouTube)
        client.uploads_playlist = 'SYNTHETIC'
        p = self.root / 'new-history.json'
        with patch.object(client, 'channel', return_value={'channel_id': CHANNEL}), patch.object(client, 'json', side_effect=[
                (200, {}, playlist(first, 'PAGE2')), (200, {}, details(first)),
                (200, {}, playlist(second, 'MORE')), (200, {}, details(second))]), patch.object(pub, 'YouTube', return_value=client):
            result = pub.preflight(self.token, history_path=p, at=NOW)
        self.assertEqual(result.get('channel_id'), CHANNEL)
        self.assertEqual(len(pub.cached_channel_history(p, NOW)), 100)

    def test_18_repeated_or_malformed_pagination_rejected(self):
        ids = [f'SYNTH{i:06d}' for i in range(50)]
        for token in ('', [], 'PAGE'):
            client = object.__new__(pub.YouTube)
            client.uploads_playlist = 'SYNTHETIC'
            first = {'items': [playlist_row(v) for v in ids], 'nextPageToken': 'PAGE'}
            second = {'items': [], 'nextPageToken': token}
            with patch.object(client, 'json', side_effect=[(200, {}, first), (200, {}, {'items': [detail_row(v) for v in ids]}), (200, {}, second)]):
                with self.assertRaisesRegex(pub.PublishIssue, 'incomplete_channel_history'):
                    client.public_history(NOW)


    def test_19_request_boundary_holds_when_opt_in_removed(self):
        os.environ.pop('ATH_YOUTUBE_ENABLED')
        self.block.stop()
        try:
            with patch.object(pub.urllib.request, 'build_opener', side_effect=AssertionError('network forbidden')):
                with self.assertRaisesRegex(pub.PublishIssue, 'youtube_disabled'):
                    pub.request('GET', 'https://www.googleapis.com/synthetic')
        finally:
            self.block.start()

    def test_20_malformed_channel_and_video_results_held(self):
        client = object.__new__(pub.YouTube)
        for response in ({'items': [None]}, {'items': {}}, {'items': [{'id': CHANNEL, 'contentDetails': []}]}):
            with self.subTest(response=response), patch.object(client, 'json', return_value=(200, {}, response)):
                with self.assertRaises(pub.PublishIssue):
                    client.channel()
        for response in ({'items': [None]}, {'items': {}}, {'items': [detail_row(ID1), detail_row(ID2)]}):
            with self.subTest(response=response), patch.object(client, 'json', return_value=(200, {}, response)):
                with self.assertRaises(pub.PublishIssue):
                    client.video(ID1)

    def test_21_authenticated_methods_recheck_opt_in(self):
        client = object.__new__(pub.YouTube)
        client.auth = {}
        os.environ.pop('ATH_YOUTUBE_ENABLED')
        session = 'https://www.googleapis.com/upload/youtube/synthetic'
        for call in (lambda: client.json('GET', 'https://www.googleapis.com/synthetic'),
                     lambda: client.transfer(session, b'', 'bytes */0')):
            with self.assertRaisesRegex(pub.PublishIssue, 'youtube_disabled'):
                call()

    def receipt_fixture(self, **override):
        event = 'SYNTHETIC-TEST'
        result = {'status': 'published', 'privacy_status': 'public', 'channel_id': CHANNEL,
                  'event_id': event, 'title': 'Synthetic title', 'video_id': ID1,
                  'url': 'https://www.youtube.com/watch?v=' + ID1,
                  'published_at': STAMP, 'verified_at': STAMP, **override}
        p = self.ledger / hashlib.sha256(event.encode()).hexdigest()
        p.mkdir(exist_ok=True)
        (p / 'receipt.json').write_text(json.dumps(result))

    def test_22_existing_invalid_receipt_held(self):
        for override in ({'privacy_status': 'private'}, {'video_id': 'bad'},
                         {'url': 'https://example.invalid/fixture'}, {'published_at': 'invalid'},
                         {'verified_at': 'invalid'}, {'title': 'changed synthetic edition'},
                         {'verified_at': '2020-01-01T00:00:00Z'}):
            self.receipt_fixture(**override)
            with self.subTest(override=override), patch.object(pub, 'YouTube', side_effect=AssertionError('account forbidden')):
                self.assertEqual(self.publish(before_public=lambda: True), {'status': 'held', 'reason': 'invalid_published_receipt'})

    def test_23_valid_existing_receipt_is_idempotent(self):
        self.receipt_fixture()
        with patch.object(pub, 'YouTube', side_effect=AssertionError('account forbidden')):
            result = self.publish(before_public=lambda: True)
        self.assertEqual(result['status'], 'published')
        self.assertEqual(json.loads((self.job / 'receipt.json').read_text()), result)

if __name__ == '__main__':
    unittest.main(verbosity=2)
