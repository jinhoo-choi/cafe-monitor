"""Offline branch-race reproduction; no credentials, network, SMTP or live queue."""
import copy
import http.client
import io
import json
import unittest
from unittest.mock import MagicMock, call, patch
from urllib.parse import unquote, urlsplit, parse_qs

from negative_queue import (BROKER_INDEX, CONFLICT_ATTEMPTS, PREFIX, Queue,
                            QueueHTTPError, batch_signature)


def batch_path(value):
    return 'broker-voice/batches/' + batch_signature(value) + '.json'


class QueueTransportTests(unittest.TestCase):
    def setUp(self):
        with patch.dict('os.environ', {'NEGATIVE_QUEUE_TOKEN': 'offline'}):
            self.q = Queue()
        self.urlopen = self.enterContext(patch('negative_queue.urllib.request.urlopen'))
        self.sleep = self.enterContext(patch('negative_queue.time.sleep'))

    def test_batch_get_recovers_after_remote_disconnect(self):
        self.urlopen.side_effect = [
            http.client.RemoteDisconnected('Remote end closed connection without response'),
            io.BytesIO(b'{"type":"file","content":"W10=","sha":"batch-sha"}'),
        ]
        self.assertEqual(self.q.get(batch_path([])), ([], 'batch-sha'))
        self.assertEqual(self.urlopen.call_count, 2)
        self.assertEqual(self.urlopen.call_args_list[0], self.urlopen.call_args_list[1])
        self.sleep.assert_called_once_with(1)

    def test_incomplete_response_and_timeout_share_get_budget(self):
        partial = MagicMock()
        partial.__enter__.return_value.read.side_effect = http.client.IncompleteRead(b'{')
        self.urlopen.side_effect = [partial, TimeoutError(), io.BytesIO(b'{"ok":true}')]
        self.assertEqual(self.q.request('/contents/test'), {'ok': True})
        self.assertEqual(self.urlopen.call_count, 3)
        self.assertEqual(self.sleep.call_args_list, [call(1), call(2)])

    def test_get_stops_after_three_transport_failures(self):
        self.urlopen.side_effect = ConnectionResetError('connection reset')
        with self.assertRaisesRegex(RuntimeError, '^비공개 큐 네트워크 실패 — 쓰기 자동 재시도 없음$'):
            self.q.request('/contents/test')
        self.assertEqual(self.urlopen.call_count, 3)
        self.assertEqual(self.sleep.call_args_list, [call(1), call(2)])

    def test_disconnected_writes_are_never_replayed(self):
        for method in ('POST', 'PUT', 'PATCH'):
            with self.subTest(method=method):
                self.urlopen.reset_mock()
                self.urlopen.side_effect = http.client.RemoteDisconnected()
                with self.assertRaisesRegex(RuntimeError, '쓰기 자동 재시도 없음'):
                    self.q.request('/test', method, {})
                self.urlopen.assert_called_once()
                self.sleep.assert_not_called()


class ContentsConflictTests(unittest.TestCase):
    def setUp(self):
        sleeper = patch('negative_queue.time.sleep')
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)
        jitter = patch('negative_queue.random.uniform', return_value=0.25)
        jitter.start()
        self.addCleanup(jitter.stop)
        self.q = Queue.__new__(Queue)

    def test_three_unrelated_head_moves_recover_with_backoff_and_same_cas(self):
        self.q.get = MagicMock(return_value=({}, 'original'))
        self.q.request = MagicMock(side_effect=[QueueHTTPError('PUT', 409)]*3 + [{'ok': True}])
        self.assertEqual(self.q.put('jobs/job.json', {'state': 'running'}, 'original'), {'ok': True})
        self.assertEqual(self.q.request.call_count, 4)
        self.assertEqual(self.sleep.call_args_list, [unittest.mock.call(0.75), unittest.mock.call(1.25), unittest.mock.call(2.25)])
        self.assertTrue(all(c == self.q.request.call_args_list[0] for c in self.q.request.call_args_list))

    def test_exhaustion_is_five_puts_with_four_bounded_delays(self):
        self.q.get = MagicMock(return_value=(None, None))
        self.q.request = MagicMock(side_effect=QueueHTTPError('PUT', 409))
        with self.assertRaises(QueueHTTPError):
            self.q.put('checks/new.json', {})
        self.assertEqual(self.q.request.call_count, CONFLICT_ATTEMPTS)
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [0.75, 1.25, 2.25, 4.25])

    def test_tuple_state_batch_reuses_same_json_value_without_put(self):
        value = [('article', {'checked': '2026-12-06'})]
        self.q.get = MagicMock(return_value=(json.loads(json.dumps(value)), 'existing'))
        self.q.request = MagicMock()
        self.assertTrue(self.q.put(batch_path(value), value)['already_exists'])
        self.q.request.assert_not_called()

    def test_batch_created_by_another_writer_between_get_and_put(self):
        value = [{'sourceId': 'article'}]
        for status in (409, 422):
            with self.subTest(status=status):
                self.q.get = MagicMock(side_effect=[(None, None), (value, 'existing')])
                self.q.request = MagicMock(side_effect=QueueHTTPError('PUT', status))
                self.assertTrue(self.q.put(batch_path(value), value)['already_exists'])
                self.assertEqual(self.q.request.call_count, 1)
        self.sleep.assert_not_called()

    def test_identical_receipt_at_changed_sha_still_loses_cas(self):
        value = {'receipts': {'recipient': 'sending'}}
        self.q.get = MagicMock(return_value=(value, 'another-writer'))
        self.q.request = MagicMock(side_effect=QueueHTTPError('PUT', 409))
        with self.assertRaises(QueueHTTPError):
            self.q.put('jobs/job.json', value, 'original')
        self.assertEqual(self.q.request.call_count, 1)
        self.sleep.assert_not_called()

    def test_invalid_batch_hash_and_conflicting_contents_are_rejected(self):
        self.q.request = MagicMock()
        with self.assertRaises(ValueError):
            self.q.put('broker-voice/batches/' + '0'*64 + '.json', [])
        self.q.get = MagicMock(return_value=([{'wrong': True}], 'blob'))
        with self.assertRaisesRegex(RuntimeError, 'immutable'):
            self.q.put(batch_path([]), [])
        self.q.request.assert_not_called()

    def test_jitter_is_sampled_for_each_branch_retry(self):
        self.q.get = MagicMock(return_value=(None, None))
        self.q.request = MagicMock(side_effect=[QueueHTTPError('PUT', 409)]*2 + [{}])
        with patch('negative_queue.random.uniform', side_effect=[0.1, 0.4]) as jitter:
            self.q.put('checks/new.json', {})
        self.assertEqual(jitter.call_count, 2)
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [0.6, 1.4])


class GitRepository:
    """Model GitHub's snapshot reads and non-forced fast-forward ref updates."""
    def __init__(self, race_count=0, status=422, change_index=False):
        self.head = '1'*40
        self.snapshots = {self.head: {BROKER_INDEX: ({'pages': [], 'statePages': []}, 'initial-index')}}
        self.trees, self.parents, self.calls, self.blobs = {}, {}, [], {}
        self.race_count, self.status, self.change_index = race_count, status, change_index
        self.sequence = 10

    def oid(self):
        self.sequence += 1
        return f'{self.sequence:040x}'

    def request(self, suffix, method='GET', data=None):
        self.calls.append((method, suffix, copy.deepcopy(data)))
        if method == 'GET' and suffix == '/git/ref/heads/main':
            return {'object': {'sha': self.head}}
        if method == 'POST' and suffix == '/git/blobs':
            import hashlib
            raw = data['content'].encode()
            sha = hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
            self.blobs[sha] = raw
            return {'sha': sha}
        if method == 'GET' and suffix.startswith('/git/blobs/'):
            import base64
            raw = self.blobs[suffix.rsplit('/', 1)[1]]
            return {'encoding': 'base64', 'content': base64.b64encode(raw).decode()}
        if method == 'GET' and suffix.startswith('/contents/'):
            import base64
            path = unquote(urlsplit(suffix).path.split('/contents/' + PREFIX + '/')[1])
            ref = parse_qs(urlsplit(suffix).query)['ref'][0]
            files = self.snapshots[self.head if ref == 'main' else ref]
            if path not in files:
                return None
            value, sha = files[path]
            return {'type': 'file', 'sha': sha, 'content': base64.b64encode(json.dumps(value).encode()).decode()}
        if method == 'GET' and suffix.startswith('/git/commits/'):
            return {'tree': {'sha': suffix.rsplit('/', 1)[1]}}
        if method == 'POST' and suffix == '/git/trees':
            files = copy.deepcopy(self.snapshots[data['base_tree']])
            for entry in data['tree']:
                path = entry['path'].removeprefix(PREFIX + '/')
                files[path] = (json.loads(entry['content']), self.oid())
            oid = self.oid()
            self.trees[oid] = files
            return {'sha': oid}
        if method == 'POST' and suffix == '/git/commits':
            oid = self.oid()
            self.snapshots[oid] = self.trees[data['tree']]
            self.parents[oid] = data['parents'][0]
            return {'sha': oid}
        if method == 'PATCH' and suffix == '/git/refs/heads/main':
            assert data['force'] is False
            if self.race_count:
                self.race_count -= 1
                files = copy.deepcopy(self.snapshots[self.head])
                files['jobs/unrelated.json'] = ({'writer': 'monitor'}, self.oid())
                if self.change_index:
                    value, _ = files[BROKER_INDEX]
                    files[BROKER_INDEX] = (value, 'different-index-sha')
                self.head = self.oid()
                self.snapshots[self.head] = files
                raise QueueHTTPError('PATCH', self.status)
            if self.parents[data['sha']] != self.head:
                raise QueueHTTPError('PATCH', 422)
            self.head = data['sha']
            return {'object': {'sha': self.head}}
        raise AssertionError((method, suffix))


class AtomicBrokerSnapshotTests(unittest.TestCase):
    def setUp(self):
        sleeper = patch('negative_queue.time.sleep')
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)
        jitter = patch('negative_queue.random.uniform', return_value=0.25)
        jitter.start()
        self.addCleanup(jitter.stop)

    def publish(self, server, count=2):
        self.q = Queue.__new__(Queue)
        self.q.request = server.request
        batches = {batch_path([{'sourceId': str(i)}]): [{'sourceId': str(i)}] for i in range(count)}
        index = {'pages': [p.rsplit('/', 1)[1][:-5] for p in batches], 'statePages': []}
        self.q.put_broker_snapshot(batches, index, 'initial-index')
        return batches, index

    def test_95_batches_and_index_have_one_tree_commit_and_ref_update(self):
        server = GitRepository()
        batches, index = self.publish(server, 95)
        writes = [(m, p) for m, p, d in server.calls if m != 'GET']
        self.assertEqual(writes, [('POST', '/git/trees'), ('POST', '/git/commits'), ('PATCH', '/git/refs/heads/main')])
        files = server.snapshots[server.head]
        self.assertEqual(files[BROKER_INDEX][0], index)
        self.assertTrue(set(batches) <= set(files))

    def test_409_or_422_head_move_rebases_and_preserves_monitor_commit(self):
        for status in (409, 422):
            with self.subTest(status=status):
                server = GitRepository(race_count=3, status=status)
                batches, index = self.publish(server)
                files = server.snapshots[server.head]
                self.assertEqual(files['jobs/unrelated.json'][0], {'writer': 'monitor'})
                self.assertEqual(files[BROKER_INDEX][0], index)
                self.assertTrue(set(batches) <= set(files))
                self.assertEqual(sum(m == 'PATCH' for m, p, d in server.calls), 4)

    def test_index_cas_loss_leaves_all_new_batch_paths_unpublished(self):
        server = GitRepository(race_count=1, change_index=True)
        with self.assertRaisesRegex(RuntimeError, 'index CAS changed'):
            self.publish(server, 95)
        self.assertFalse(any(p.startswith('broker-voice/batches/') for p in server.snapshots[server.head]))
        self.assertEqual(sum(m == 'PATCH' for m, p, d in server.calls), 1)
        self.assertEqual(server.snapshots[server.head][BROKER_INDEX][1], 'different-index-sha')

    def test_snapshot_reuses_preexisting_orphan_batch(self):
        server = GitRepository()
        value = [{'sourceId': '0'}]
        server.snapshots[server.head][batch_path(value)] = (value, 'old-batch')
        self.publish(server, 1)
        tree = next(d['tree'] for m, p, d in server.calls if m == 'POST' and p == '/git/trees')
        self.assertEqual([t['path'] for t in tree], [PREFIX + '/' + BROKER_INDEX])

    def test_mismatched_immutable_batch_aborts_before_git_mutations(self):
        server = GitRepository()
        server.snapshots[server.head][batch_path([{'sourceId': '0'}])] = ([{'corrupt': True}], 'bad')
        with self.assertRaisesRegex(RuntimeError, 'immutable'):
            self.publish(server, 1)
        self.assertFalse(any(m != 'GET' for m, p, d in server.calls))

    def test_unchanged_head_validation_error_is_not_retried(self):
        server = GitRepository()
        original = server.request
        def request(suffix, method='GET', data=None):
            if method == 'PATCH':
                server.calls.append((method, suffix, data))
                raise QueueHTTPError('PATCH', 422)
            return original(suffix, method, data)
        server.request = request
        with self.assertRaises(QueueHTTPError):
            self.publish(server)
        self.assertEqual(sum(m == 'PATCH' for m, p, d in server.calls), 1)
        self.sleep.assert_not_called()

    def test_ref_network_uncertainty_is_not_replayed(self):
        server = GitRepository()
        original = server.request
        def request(suffix, method='GET', data=None):
            if method == 'PATCH':
                server.calls.append((method, suffix, data))
                raise RuntimeError('network outcome unknown')
            return original(suffix, method, data)
        server.request = request
        with self.assertRaisesRegex(RuntimeError, 'unknown'):
            self.publish(server)
        self.assertEqual(sum(m == 'PATCH' for m, p, d in server.calls), 1)
        self.sleep.assert_not_called()

    def test_ref_conflicts_exhaust_without_publishing_batches_or_index(self):
        server = GitRepository(race_count=CONFLICT_ATTEMPTS, status=409)
        with self.assertRaises(QueueHTTPError):
            self.publish(server)
        self.assertEqual(sum(m == 'PATCH' for m, p, d in server.calls), CONFLICT_ATTEMPTS)
        self.assertFalse(any(p.startswith('broker-voice/batches/') for p in server.snapshots[server.head]))
        self.assertEqual(server.snapshots[server.head][BROKER_INDEX][1], 'initial-index')

    def test_dangling_index_reference_rejected_before_network(self):
        q = Queue.__new__(Queue)
        q.request = MagicMock()
        with self.assertRaisesRegex(ValueError, 'batch set'):
            q.put_broker_snapshot({}, {'pages': ['0'*64], 'statePages': []})
        q.request.assert_not_called()

    def test_workflows_share_private_writer_lock(self):
        import pathlib
        import re
        root = pathlib.Path(__file__).parent / '.github/workflows'
        groups = []
        for name in ('broker-voice.yml', 'monitor.yml', 'negative_subscription_consume.yml'):
            text = (root / name).read_text()
            groups.append(set(re.findall(r'^\s+group: (.+)$', text, re.MULTILINE)))
        shared = set.intersection(*groups)
        self.assertEqual(len(shared), 1)
        broker = (root / 'broker-voice.yml').read_text()
        # The long collection keeps its own lock; only its publisher shares it.
        self.assertNotIn(re.search(r'^  group: (.+)$', broker, re.MULTILINE)[1], shared)
        self.assertIn('--stage-only', broker)
        self.assertIn('--publish-blob', broker)

    def test_private_staging_moves_no_ref_and_publish_checks_original_cas(self):
        server = GitRepository()
        q = Queue.__new__(Queue)
        q.request = server.request
        value = [{'sourceId': 'article'}]
        state = [('article', {'checked': '2026-12-06'})]
        batches = {batch_path(value): value, batch_path(state): state}
        index = {'pages': [batch_signature(value)], 'statePages': [batch_signature(state)]}
        original_head = server.head
        sha = q.stage_broker_snapshot(batches, index, 'initial-index')
        self.assertRegex(sha, r'^[0-9a-f]{40}$')
        self.assertEqual(server.head, original_head)
        self.assertEqual([(m, p) for m, p, d in server.calls], [('POST', '/git/blobs')])
        q.publish_broker_snapshot_blob(sha)
        self.assertEqual(server.snapshots[server.head][BROKER_INDEX][0], index)
        self.assertIn(batch_path(value), server.snapshots[server.head])

    def test_staged_blob_corruption_and_unsafe_sha_cannot_publish(self):
        server = GitRepository()
        q = Queue.__new__(Queue)
        q.request = server.request
        sha = q.stage_broker_snapshot({}, {'pages': [], 'statePages': []}, 'initial-index')
        server.blobs[sha] = b'changed'
        with self.assertRaisesRegex(RuntimeError, 'blob hash mismatch'):
            q.publish_broker_snapshot_blob(sha)
        with self.assertRaises(ValueError):
            q.publish_broker_snapshot_blob('../main')
        self.assertFalse(any(m == 'PATCH' for m, p, d in server.calls))

    def test_staged_snapshot_loses_index_cas_after_another_broker_publishes(self):
        server = GitRepository()
        q = Queue.__new__(Queue)
        q.request = server.request
        sha = q.stage_broker_snapshot({}, {'pages': [], 'statePages': []}, 'initial-index')
        server.snapshots[server.head][BROKER_INDEX] = ({'pages': [], 'statePages': []}, 'other-index')
        with self.assertRaisesRegex(RuntimeError, 'index CAS changed'):
            q.publish_broker_snapshot_blob(sha)
        self.assertFalse(any(m == 'PATCH' for m, p, d in server.calls))

    def test_staged_publish_does_not_use_stale_symbolic_main_readback(self):
        server = GitRepository()
        q = Queue.__new__(Queue)
        original = server.request
        old_head = server.head
        def request(suffix, method='GET', data=None):
            if method == 'GET' and suffix.startswith('/contents/') and suffix.endswith('?ref=main'):
                # Contents/main may still serve the pre-publication snapshot.
                return original(suffix.replace('?ref=main', '?ref=' + old_head), method, data)
            return original(suffix, method, data)
        q.request = request
        index = {'pages': [], 'statePages': [], 'checkedAt': 'new scan'}
        sha = q.stage_broker_snapshot({}, index, 'initial-index')
        q.publish_broker_snapshot_blob(sha)
        self.assertEqual(server.snapshots[server.head][BROKER_INDEX][0], index)
        self.assertEqual(sum(m == 'PATCH' for m, p, d in server.calls), 1)

    def test_default_broker_index_read_pins_head_but_other_paths_do_not(self):
        server = GitRepository()
        q = Queue.__new__(Queue)
        q.request = server.request
        self.assertEqual(q.get(BROKER_INDEX)[1], 'initial-index')
        self.assertEqual([p for m, p, d in server.calls], [
            '/git/ref/heads/main', '/contents/' + PREFIX + '/' + BROKER_INDEX + '?ref=' + server.head])
        server.calls.clear()
        self.assertEqual(q.get('jobs/unknown.json'), (None, None))
        self.assertEqual([p for m, p, d in server.calls], ['/contents/' + PREFIX + '/jobs/unknown.json?ref=main'])

    def test_committed_readback_mismatch_or_failure_never_replays_write(self):
        for failure in ('mismatch', 'HTTP', 'network'):
            with self.subTest(failure=failure):
                server = GitRepository()
                q = Queue.__new__(Queue)
                original = server.request
                def request(suffix, method='GET', data=None):
                    if method == 'GET' and suffix.startswith('/contents/') and server.head in server.parents:
                        if failure == 'HTTP':
                            raise QueueHTTPError('GET', 409)
                        if failure == 'network':
                            raise RuntimeError('read network outcome unknown')
                        import base64
                        return {'type': 'file', 'sha': 'corrupt',
                                'content': base64.b64encode(b'{"corrupt":true}').decode()}
                    return original(suffix, method, data)
                q.request = request
                with self.assertRaises(RuntimeError):
                    q.put_broker_snapshot({}, {'pages': [], 'statePages': []}, 'initial-index')
                self.assertEqual(sum(m == 'PATCH' for m, p, d in server.calls), 1)
                self.sleep.assert_not_called()

    def test_unexpected_ref_response_cannot_report_publication_verified(self):
        server = GitRepository()
        q = Queue.__new__(Queue)
        original = server.request
        def request(suffix, method='GET', data=None):
            result = original(suffix, method, data)
            return {'object': {'sha': '0'*40}} if method == 'PATCH' else result
        q.request = request
        with self.assertRaisesRegex(RuntimeError, 'ref response mismatch at commit'):
            q.put_broker_snapshot({}, {'pages': [], 'statePages': []}, 'initial-index')
        self.assertEqual(sum(m == 'PATCH' for m, p, d in server.calls), 1)

    def test_two_staged_collectors_never_merge_or_overwrite_changed_index(self):
        server = GitRepository()
        q = Queue.__new__(Queue)
        q.request = server.request
        first = {'pages': [], 'statePages': [], 'checkedAt': 'first'}
        second = {'pages': [], 'statePages': [], 'checkedAt': 'second'}
        one = q.stage_broker_snapshot({}, first, 'initial-index')
        two = q.stage_broker_snapshot({}, second, 'initial-index')
        q.publish_broker_snapshot_blob(one)
        head = server.head
        with self.assertRaisesRegex(RuntimeError, 'index CAS changed'):
            q.publish_broker_snapshot_blob(two)
        self.assertEqual(server.head, head)
        self.assertEqual(server.snapshots[head][BROKER_INDEX][0], first)
        self.assertEqual(sum(m == 'PATCH' for m, p, d in server.calls), 1)

    def test_successor_broker_publish_does_not_invalidate_our_commit_readback(self):
        server = GitRepository()
        q = Queue.__new__(Queue)
        original = server.request
        published = []
        def request(suffix, method='GET', data=None):
            result = original(suffix, method, data)
            if method == 'PATCH':
                published.append(server.head)
                successor = server.oid()
                files = copy.deepcopy(server.snapshots[server.head])
                files[BROKER_INDEX] = ({'pages': [], 'statePages': [], 'checkedAt': 'next scan'}, 'successor-index')
                server.snapshots[successor] = files
                server.head = successor
            return result
        q.request = request
        index = {'pages': [], 'statePages': [], 'checkedAt': 'our scan'}
        sha = q.stage_broker_snapshot({}, index, 'initial-index')
        q.publish_broker_snapshot_blob(sha)
        self.assertEqual(server.snapshots[published[0]][BROKER_INDEX][0], index)
        self.assertEqual(server.snapshots[server.head][BROKER_INDEX][1], 'successor-index')
        self.assertEqual(sum(m == 'PATCH' for m, p, d in server.calls), 1)

    def test_collector_main_stages_only_sha_then_publishes_one_complete_snapshot(self):
        self.collector_main(stage_only=True)

    def test_direct_collector_main_uses_commit_readback_with_stale_main(self):
        self.collector_main(stage_only=False)

    def collector_main(self, *, stage_only):
        import broker_voice_collect as collector
        import contextlib
        import io
        import pathlib
        import tempfile
        from datetime import timezone
        from types import SimpleNamespace
        server = GitRepository()
        q = Queue.__new__(Queue)
        original = server.request
        old_head = server.head
        def request(suffix, method='GET', data=None):
            if method == 'GET' and suffix.startswith('/contents/') and suffix.endswith('?ref=main'):
                return original(suffix.replace('?ref=main', '?ref=' + old_head), method, data)
            return original(suffix, method, data)
        q.request = request
        q.preflight = MagicMock()
        boards = [{'id': 'one', 'num_id': '1'}, {'id': 'two', 'num_id': '2'}]
        boards.append({'id': 'negative-only', 'num_id': '3', 'negative_only': True})
        bot = SimpleNamespace(KST=timezone.utc, CAFES=boards)
        driver = SimpleNamespace(chromium=SimpleNamespace(launch=MagicMock(
            side_effect=lambda **kwargs: SimpleNamespace(close=lambda: None))))
        def collect(browser, bot, state, now, session, since, *, board, deadline):
            key = 'cafe:' + board['num_id'] + ':123' if board else 'blog:test:123'
            state[key] = {'checked': now.date().isoformat()}
            record = {'sourceId': key, 'on': now.date().isoformat()}
            channel = 'KIS/cafe' if board else 'KIS/blog'
            stats = {channel: {'from': now.isoformat(), 'read': 1, 'cached': 0,
                               'listed': 1, 'failed': 0, 'unverifiedSearch': 0}}
            return {key: record}, stats
        with tempfile.TemporaryDirectory() as directory:
            output = pathlib.Path(directory) / 'output'
            with patch.dict('sys.modules', {'monitor': bot}), \
                 patch.dict('os.environ', {'VOICE_NAVER_STATE': '', 'GITHUB_OUTPUT': str(output)}), \
                 patch.object(collector, 'Queue', return_value=q), \
                 patch.object(collector, 'candidates', side_effect=collect), \
                 patch('playwright.sync_api.sync_playwright', return_value=contextlib.nullcontext(driver)), \
                 contextlib.redirect_stdout(io.StringIO()):
                collector.main(stage_only=stage_only)
            if stage_only:
                metadata = output.read_text()
                self.assertRegex(metadata, r'^snapshot_blob=[0-9a-f]{40}\n$')
                self.assertFalse(any(m == 'PATCH' for m, p, d in server.calls))
                q.publish_broker_snapshot_blob(metadata.strip().split('=')[1])
            else:
                self.assertFalse(output.exists())
        files = server.snapshots[server.head]
        index = files[BROKER_INDEX][0]
        self.assertEqual(set(index['sourceSuccess']), {'blog', 'one', 'two'})
        self.assertEqual(sum(m == 'PATCH' for m, p, d in server.calls), 1)
        self.assertFalse(any(m == 'PUT' for m, p, d in server.calls))
        rows = [r for signature in index['pages']
                for r in files['broker-voice/batches/' + signature + '.json'][0]]
        self.assertEqual(len(rows), 3)


if __name__ == '__main__':
    unittest.main()
