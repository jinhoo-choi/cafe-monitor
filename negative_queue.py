"""부정여론 검수·운영 비공개 큐. 원문·분석·주소·쿠키의 공개 저장을 금지한다."""
import base64
import hashlib
import http.client
import json
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

REPOSITORY = 'jinhoo-choi/insight-bot-data'
PREFIX = 'subscription/negative'
BOT_ID = 'negative_monitor'
POLICY = 'negative-subscription-v1'
JOB_ID = re.compile(r'^[A-Za-z0-9_-]{1,80}$')
CONFLICT_ATTEMPTS = 5
BROKER_BATCH = re.compile(r'broker-voice/batches/([0-9a-f]{64})\.json\Z')
BROKER_INDEX = 'broker-voice/latest.json'


def batch_signature(value):
    # Preserve the existing batch names, including the original JSON spacing.
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def conflict_backoff(attempt):
    time.sleep(min(0.5 * 2 ** attempt, 4) + random.uniform(0, 0.5))


def immutable_batch(path, value):
    match = BROKER_BATCH.fullmatch(path)
    if match and (not isinstance(value, list) or batch_signature(value) != match[1]):
        raise ValueError('content-addressed broker batch hash mismatch')
    return bool(match)


def validate_broker_snapshot(batches, index):
    for path, value in batches.items():
        if not immutable_batch(path, value):
            raise ValueError('only content-addressed broker batches allowed')
    referenced = {'broker-voice/batches/' + signature + '.json'
                  for kind in ('pages', 'statePages') for signature in index[kind]}
    if referenced != set(batches):
        raise ValueError('broker index and batch set differ')


def now():
    return datetime.now(timezone.utc)


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


class QueueHTTPError(RuntimeError):
    def __init__(self, method, status, request_id=None):
        super().__init__(f'비공개 큐 {method} HTTP {status}')
        self.method, self.status = method, status
        self.request_id = request_id if request_id and re.fullmatch(r'[A-Za-z0-9:-]+', request_id) else None


class Queue:
    def __init__(self):
        self.token = os.environ.get('NEGATIVE_QUEUE_TOKEN', '')
        if not self.token:
            raise RuntimeError('NEGATIVE_QUEUE_TOKEN 미설정 — 비공개 자료 저장 중단')

    def request(self, suffix, method='GET', data=None, repository=REPOSITORY):
        if repository not in {REPOSITORY, 'jinhoo-choi/cafe-monitor'}:
            raise ValueError('허용된 큐·운영 저장소만 접근')
        request = urllib.request.Request('https://api.github.com/repos/' + repository + suffix,
            data=json.dumps(data).encode() if data is not None else None,
            method=method, headers={'Authorization': 'Bearer ' + self.token,
                'Accept': 'application/vnd.github+json', 'Content-Type': 'application/json',
                'X-GitHub-Api-Version': '2022-11-28'})
        attempts = 3 if method == 'GET' else 1
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    return json.load(response)
            except urllib.error.HTTPError as error:
                if error.code == 404 and method == 'GET':
                    return None
                if error.code in {429, 500, 502, 503, 504} and attempt+1 < attempts:
                    time.sleep(attempt+1)
                    continue
                raise QueueHTTPError(method, error.code,
                                     error.headers.get('X-GitHub-Request-Id') if error.headers else None) from None
            except (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError):
                if attempt+1 < attempts:
                    time.sleep(attempt+1)
                    continue
                raise RuntimeError('비공개 큐 네트워크 실패 — 쓰기 자동 재시도 없음') from None

    def preflight(self):
        repository = self.request('')
        if not repository or not repository.get('private'):
            raise RuntimeError('비공개 검수 저장소 접근 실패')
        if not self.request('/git/ref/heads/main'):
            raise RuntimeError('비공개 검수 main 브랜치 없음')

    def source(self, path):
        if path not in {'negative_subscription_config.json', 'seen_posts.json', 'negative_policy.json'}:
            raise ValueError('운영 설정·이력 읽기만 허용')
        obj = self.request('/contents/'+path+'?ref=main', repository='jinhoo-choi/cafe-monitor')
        if not obj or obj.get('type') != 'file':
            raise RuntimeError('운영 설정·이력 읽기 실패')
        return base64.b64decode(obj['content']), obj['sha']

    def get(self, path, *, ref='main'):
        if '..' in path or path.startswith('/'):
            raise ValueError('큐 경로 오류')
        if ref != 'main' and not re.fullmatch(r'[0-9a-f]{40}', ref):
            raise ValueError('큐 읽기 ref 오류')
        # Contents/main can lag a Git Data ref update. Resolve the broker index
        # once, then read an immutable revision (also for the collector's CAS).
        # Ordinary job/receipt reads keep their existing contract.
        if path == BROKER_INDEX and ref == 'main':
            ref = self.request('/git/ref/heads/main')['object']['sha']
        obj = self.request('/contents/' + PREFIX + '/' + urllib.parse.quote(path, safe='/') + '?ref=' + ref)
        if obj is None:
            return None, None
        if obj.get('type') != 'file':
            raise RuntimeError('큐 자료 형식 오류')
        return json.loads(base64.b64decode(obj['content'])), obj['sha']

    def put(self, path, value, sha=None):
        if '..' in path or path.startswith('/'):
            raise ValueError('큐 경로 오류')
        body = {'branch': 'main', 'message': 'chore: negative subscription state [skip ci]',
                'content': base64.b64encode(json.dumps(value, ensure_ascii=False, indent=2).encode()).decode()}
        if sha:
            body['sha'] = sha
        content_addressed = immutable_batch(path, value) and sha is None
        if content_addressed:
            current, current_sha = self.get(path)
            if current_sha is not None:
                if batch_signature(current) != batch_signature(value):
                    raise RuntimeError('immutable broker batch differs')
                return {'content': {'sha': current_sha}, 'already_exists': True}
        for attempt in range(CONFLICT_ATTEMPTS):
            try:
                return self.request('/contents/' + PREFIX + '/' + urllib.parse.quote(path, safe='/'), 'PUT', body)
            except QueueHTTPError as error:
                if error.status != 409 and not (content_addressed and error.status == 422):
                    raise
                current, current_sha = self.get(path)
                # Only hash-named, create-only batches are idempotent. In particular,
                # an identical receipt/index at a different SHA is still a CAS loss.
                if content_addressed and current_sha is not None and batch_signature(current) == batch_signature(value):
                    return {'content': {'sha': current_sha}, 'already_exists': True}
                if error.status == 422:
                    raise
                if current_sha != sha or (sha is None and current is not None):
                    raise
                if attempt + 1 == CONFLICT_ATTEMPTS:
                    raise
                conflict_backoff(attempt)

    def put_broker_snapshot(self, batches, index, sha=None):
        """Atomically publish immutable batches and their SHA-guarded broker index.

        A ref fast-forward rejection rebuilds the tree on the new head only while
        latest.json still has the caller's original blob SHA. Verify the index at
        the published commit, not a possibly stale or subsequently advanced main.
        No force push, index merge, or retry after an ambiguous write is permitted.
        """
        validate_broker_snapshot(batches, index)
        for attempt in range(CONFLICT_ATTEMPTS):
            head = self.request('/git/ref/heads/main')['object']['sha']
            current, current_sha = self.get(BROKER_INDEX, ref=head)
            if current_sha != sha:
                raise RuntimeError('broker index CAS changed; snapshot not published')
            tree = []
            for path, value in batches.items():
                existing, existing_sha = self.get(path, ref=head)
                if existing_sha is not None:
                    if batch_signature(existing) != batch_signature(value):
                        raise RuntimeError('immutable broker batch differs')
                    continue
                tree.append({'path': PREFIX + '/' + path, 'mode': '100644',
                             'type': 'blob', 'content': json.dumps(value, ensure_ascii=False, indent=2)})
            tree.append({'path': PREFIX + '/' + BROKER_INDEX, 'mode': '100644',
                         'type': 'blob', 'content': json.dumps(index, ensure_ascii=False, indent=2)})
            base = self.request('/git/commits/' + head)['tree']['sha']
            staged = self.request('/git/trees', 'POST', {'base_tree': base, 'tree': tree})
            commit = self.request('/git/commits', 'POST', {
                'message': 'chore: broker evidence snapshot [skip ci]',
                'tree': staged['sha'], 'parents': [head]})
            try:
                published = self.request('/git/refs/heads/main', 'PATCH', {
                    'sha': commit['sha'], 'force': False})
            except QueueHTTPError as error:
                # 422 means non-fast-forward only when main actually moved.
                # Other validation/permission errors must remain visible.
                if error.status not in {409, 422} or attempt + 1 == CONFLICT_ATTEMPTS:
                    raise
                if self.request('/git/ref/heads/main')['object']['sha'] == head:
                    raise
                conflict_backoff(attempt)
                continue
            # Keep post-publication checks outside the write retry handler:
            # a read failure must never replay a successful ref update.
            if published.get('object', {}).get('sha') != commit['sha']:
                raise RuntimeError('broker publication ref response mismatch at commit ' + commit['sha'])
            if self.get(BROKER_INDEX, ref=commit['sha'])[0] != index:
                raise RuntimeError('private index readback mismatch at commit ' + commit['sha'])
            return published

    def stage_broker_snapshot(self, batches, index, sha=None):
        """Keep payload private and off main; workflow outputs carry only its SHA."""
        validate_broker_snapshot(batches, index)
        payload = {'kind': 'broker_snapshot_v1', 'batches': batches,
                   'index': index, 'expected_index_sha': sha}
        raw = json.dumps(payload, ensure_ascii=False).encode()
        expected = hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
        blob = self.request('/git/blobs', 'POST', {'content': raw.decode(), 'encoding': 'utf-8'})
        if blob.get('sha') != expected:
            raise RuntimeError('private broker staging blob hash mismatch')
        return expected

    def publish_broker_snapshot_blob(self, sha):
        if not re.fullmatch(r'[0-9a-f]{40}', sha):
            raise ValueError('private broker staging blob SHA invalid')
        blob = self.request('/git/blobs/' + sha)
        if not blob or blob.get('encoding') != 'base64':
            raise RuntimeError('private broker staging blob unavailable')
        raw = base64.b64decode(blob['content'])
        actual = hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
        if actual != sha:
            raise RuntimeError('private broker staging blob hash mismatch')
        payload = json.loads(raw)
        if (set(payload) != {'kind', 'batches', 'index', 'expected_index_sha'}
                or payload['kind'] != 'broker_snapshot_v1'):
            raise ValueError('private broker staging payload invalid')
        return self.put_broker_snapshot(payload['batches'], payload['index'], payload['expected_index_sha'])


def connection(queue):
    queue.preflight()
    run_id = os.environ.get('GITHUB_RUN_ID', now().strftime('%Y%m%dT%H%M%S'))
    if not JOB_ID.fullmatch(run_id):
        raise ValueError('검수 회차 ID 오류')
    path = 'checks/' + run_id + '.json'
    probe = {'bot_id': BOT_ID, 'checked_at': now().isoformat(), 'read_write': True,
             'paid_ai_calls': 0, 'smtp_calls': 0}
    queue.put(path, probe)
    if queue.get(path)[0] != probe:
        raise RuntimeError('비공개 검수 쓰기 후 읽기 불일치')
    print('부정여론 비공개 검수 연결 완료; API0/SMTP0')
