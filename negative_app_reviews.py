"""Read-only Korean store feeds. No credentials, cookies or persistent store client."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.request import urlopen

KST = timezone(timedelta(hours=9))
STORES = {
    'app_ios': {'1621986905': '한투', '1166032655': 'eFriend Smart'},
    'app_aos': {'com.truefriend.neosmartarenewal': '한투', 'com.truefriend.smartnewa': 'eFriend Smart'},
}
LABEL = {'app_ios': 'iOS', 'app_aos': 'AOS'}
REVIEW_ID = {'app_ios': r'[0-9]{1,30}',
             'app_aos': r'[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}'}
FAULT = r'오류|먹통|강제종료|튕|꺼짐|꺼져|실패|불가|장애|멈춤|안됨|안돼|안되|안됩|되지않|안열|접속불량'
ACTION = r'로그인|주문|출금'


def link(source, store, identifier):
    if store not in STORES[source] or not re.fullmatch(REVIEW_ID[source], identifier):
        raise ValueError('스토어 또는 리뷰 ID 오류')
    if source == 'app_ios':
        return f'https://apps.apple.com/kr/app/id{store}?see-all=reviews'
    return f'https://play.google.com/store/apps/details?id={store}&reviewId={identifier}&hl=ko&gl=KR'


def apple_feed(store):
    return f'https://itunes.apple.com/kr/rss/customerreviews/id={store}/sortBy=mostRecent/json'


def apple(store):
    with urlopen(apple_feed(store), timeout=12) as response:
        entries = json.load(response)['feed']['entry']
    if not isinstance(entries, list) or not entries:
        raise ValueError('빈 RSS 응답')
    for row in entries:
        yield {k: row.get(key, {}).get('label') for k, key in (
            ('id', 'id'), ('at', 'updated'), ('rating', 'im:rating'),
            ('version', 'im:version'), ('title', 'title'), ('body', 'content'))}


def play_worker(store):
    # 1.2.7 changes the default TLS context at import. Restore before any request.
    import ssl
    original = ssl._create_default_https_context
    try:
        from google_play_scraper import reviews, Sort
    finally:
        ssl._create_default_https_context = original
    rows, _ = reviews(store, lang='ko', country='kr', sort=Sort.NEWEST, count=100)
    # The scraper also returns [] on transport or parse failure.
    if not rows:
        raise ValueError('빈 Play 응답')
    for row in rows:
        yield {'id': row['reviewId'], 'at': row['at'].astimezone(timezone.utc).isoformat(),
               'rating': row['score'], 'version': row.get('reviewCreatedVersion'),
               'body': row.get('content')}


def google(store):
    # Bound retries, isolate naive fromtimestamp() in UTC, never inherit bot secrets.
    env = {k: os.environ[k] for k in ('HTTPS_PROXY', 'https_proxy', 'SSL_CERT_FILE') if k in os.environ}
    run = subprocess.run([sys.executable, '-I', str(Path(__file__).resolve()), store],
                         env=dict(env, TZ='UTC'), capture_output=True, timeout=25, check=True)
    return json.loads(run.stdout)


if __name__ == '__main__':
    if sys.argv[1] not in STORES['app_aos']:
        raise ValueError('등록되지 않은 앱')
    print(json.dumps(list(play_worker(sys.argv[1]))))


def in_window(stamp, cutoff):
    published = datetime.fromisoformat(stamp)
    if published.tzinfo is None:
        raise ValueError('리뷰 시간대 누락')
    return cutoff - timedelta(hours=24) < published <= cutoff


def eligible(rating, text):
    if type(rating) is not int or not 1 <= rating <= 5:
        raise ValueError('별점 범위 오류')
    return rating <= 3 or bool(re.search(FAULT + '|' + ACTION, re.sub(r'\s', '', text)))


def review_item(source, store, row, cutoff):
    from negative_verification import brand_present, mask, readable_body
    url = link(source, store, row['id'])
    if not in_window(row['at'], cutoff):
        return None
    title, body = mask(row.get('title') or ''), row.get('body') or ''
    text = mask(body)
    raw = row['rating']
    rating = int(raw) if isinstance(raw, str) and re.fullmatch('[1-5]', raw) else raw
    if not eligible(rating, title + ' ' + text):
        return None
    version = row.get('version') or ''
    if not re.fullmatch(r'[0-9][0-9A-Za-z.+_-]{0,39}', version):
        version = ''
    return {'post_id': source + ':' + row['id'], 'source': source, 'store_id': store,
            'app_name': STORES[source][store], 'version': version, 'rating': rating,
            'title': title, 'body_excerpt': text, 'url': url, 'dataset': 'live',
            'body_status': 'collected' if readable_body(text) else 'missing',
            'body_original_chars': len(body), 'body_excerpt_chars': len(text),
            'body_truncated': False, 'target_present': brand_present(title + ' ' + text),
            'published_at': datetime.fromisoformat(row['at']).astimezone(KST).isoformat()}


def validate_source(item, collection):
    source = item.get('source')
    prefix, _, identifier = item['post_id'].partition(':')
    if prefix not in STORES and source not in STORES:
        return False
    store = item.get('store_id')
    if (source != prefix or store not in STORES[source]
            or item.get('app_name') != STORES[source][store]
            or item['url'] != link(source, store, identifier)
            or not in_window(item['published_at'], datetime.fromisoformat(collection['app_cutoff']))
            or not eligible(item['rating'], item['title'] + ' ' + item['body_excerpt'])
            or not re.fullmatch(r'(?:[0-9][0-9A-Za-z.+_-]{0,39})?', item['version'])):
        raise ValueError('등록 앱 리뷰 출처·기간·별점 오류')
    return True


def collect(seen, coverage, cutoff):
    found = {}
    for source, stores in STORES.items():
        for store, name in stores.items():
            record = {'source': source, 'store_id': store, 'name': LABEL[source] + ' ' + name,
                      'status': 'ok', 'listed': 0, 'selected': 0, 'invalid': 0}
            coverage.append(record)
            try:
                for row in (apple if source == 'app_ios' else google)(store):
                    record['listed'] += 1
                    try:
                        item = review_item(source, store, row, cutoff)
                    except (KeyError, TypeError, ValueError, AttributeError):
                        record.update(status='error', invalid=record['invalid'] + 1)
                        continue
                    if item and item['post_id'] not in seen and item['post_id'] not in found:
                        found[item['post_id']] = item
                        record['selected'] += 1
                if not record['listed']:
                    raise ValueError('빈 스토어 응답')
            except Exception as error:
                record.update(status='error', error_type=type(error).__name__)
    return list(found.values())


def signals(inputs, posts, identifiers):
    """One row per confirmed review. No author or text in cross-round aggregates."""
    rows = {}
    for key in identifiers:
        item, post = inputs[key], posts[key]
        if item.get('source') not in STORES or post['verdict'] == 'needs_review':
            continue
        negative = post['verdict'] == 'negative'
        text = re.sub(r'\s', '', item['title'] + ' ' + item['body_excerpt'])
        category = {'app_access': '로그인', 'order_execution': '주문',
                    'withdrawal_settlement': '출금'}.get(post['category'])
        problem = (negative and post['claim_status'] != 'resolved_report'
                   and bool(re.search(FAULT, text)))
        repeated = (problem and category and item['version'] and post['reviewed']
                    and post['score'] >= 2
                    and re.search(category + r'[^.!?]{0,14}(?:' + FAULT + ')', text))
        rows[key] = {'store': item['store_id'], 'app': item['app_name'], 'at': item['published_at'],
                     'version': item['version'], 'low': item['rating'] <= 2, 'negative': negative,
                     'fault': problem, 'incident': category if repeated else ''}
    return rows


def history(completed, seen, cutoff):
    return {key: row for key, row in completed.items() if key in seen and in_window(row['at'], cutoff)}


class Trends:
    """Use the fixed collection cutoff, including on preview reconstruction."""
    def __init__(self, job, result):
        data = job['input']
        collection = data.get('collection', {})
        self.rows = {}
        if 'app_cutoff' not in collection:
            return
        self.day = datetime.fromisoformat(collection['app_cutoff']).astimezone(KST).date()
        self.rows.update(collection.get('app_history', {}))
        inputs = {p['post_id']: p for p in data['items']}
        posts = {p['post_id']: p for p in result['posts']}
        selected = {m for group in result['groups'] for m in group['member_post_ids']}
        self.rows.update(signals(inputs, posts, selected | {k for k, p in posts.items()
                                                           if p['verdict'] == 'non_negative'}))

    def daily(self, key):
        current = self.rows[key]
        if not current['low'] or datetime.fromisoformat(current['at']).astimezone(KST).date() != self.day:
            return 0
        return sum(row['low'] and row['app'] == current['app']
                   and datetime.fromisoformat(row['at']).astimezone(KST).date() == self.day
                   for row in self.rows.values())

    def concentration(self, key, incident=False):
        current = self.rows[key]
        if not current['version'] or (incident and not current['incident']):
            return 0
        return sum(row['negative'] and row['store'] == current['store']
                   and row['version'] == current['version']
                   and (not incident or row['incident'] == current['incident'])
                   for row in self.rows.values())

    def alert(self, key):
        if key not in self.rows:
            return ''
        count = self.concentration(key, incident=True)
        if count >= 2:
            return f"동일 버전 {self.rows[key]['incident']} 오류 제보 {count}건"
        count = self.daily(key)
        return f'오늘 ★1~2 리뷰 {count}건' if count >= 5 else ''

    def suspect(self, groups):
        return any(k in self.rows and (self.rows[k]['fault'] or self.daily(k) >= 3)
                   for g in groups for k in g['member_post_ids'])
