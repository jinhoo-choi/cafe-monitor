"""Offline Korean store fixtures. No real browser, network, SMTP or history."""
from datetime import datetime, timedelta
from email import message_from_string
from email.header import decode_header, make_header
from io import BytesIO
import json
import os
import ssl
import sys
import unittest
from unittest.mock import MagicMock, patch

import negative_app_reviews as apps
import negative_subscription as bot
import test_negative_subscription as production
import negative_verification as common
from test_negative_verification import fixture

CUTOFF = datetime(2026, 12, 24, 8, tzinfo=apps.KST)
IOS = '1621986905'
AOS = 'com.truefriend.neosmartarenewal'
UI = '앱 화면에서 글자 크기가 너무 작아서 불편합니다.'
ORDER = '주문이 계속 실패해서 불편합니다. 실제 체결 여부를 확인할 수 없습니다.'


def raw(index, body=UI, rating=2, age=1):
    return dict(id=str(index), at=(CUTOFF-timedelta(hours=age)).isoformat(),
                rating=rating, version='2.31.00', body=body, title='사용 소감 <태그>')


class StoreFetch(unittest.TestCase):
    def test_official_rss_and_masking(self):
        entry = {k: {'label': v} for k, v in {
            'id': '14944594042', 'updated': '2026-12-23T09:00:00-07:00', 'im:rating': '2',
            'im:version': '2.31.00', 'title': 'test@example.com', 'content': '출금 오류 010-1234-5678'}.items()}
        with patch.object(apps, 'urlopen', return_value=BytesIO(json.dumps({'feed': {'entry': [entry]}}).encode())) as get:
            item = apps.review_item('app_ios', IOS, next(apps.apple(IOS)), CUTOFF)
        self.assertIn('kr/rss/customerreviews/id=1621986905/sortBy=mostRecent/json', get.call_args.args[0])
        self.assertEqual(item['post_id'], 'app_ios:14944594042')
        self.assertEqual(item['title'], '[이메일]')
        self.assertEqual(item['body_excerpt'], '출금 오류 [연락처]')
        self.assertEqual(item['published_at'], '2026-12-24T01:00:00+09:00')

    def test_play_uses_newest_ko_and_contains_failures(self):
        fake = MagicMock()
        fake.reviews.return_value = ([], None)
        original = ssl._create_default_https_context
        with patch.dict(sys.modules, {'google_play_scraper': fake}):
            with self.assertRaises(ValueError):
                list(apps.play_worker(AOS))
            fake.reviews.assert_called_once_with(AOS, lang='ko', country='kr', sort=fake.Sort.NEWEST, count=100)
        self.assertIs(ssl._create_default_https_context, original)
        with patch.object(apps.subprocess, 'run') as run, patch.dict(os.environ, {'NAVER_COOKIES_JSON': 'offline'}):
            run.return_value.stdout = b'[]'
            apps.google(AOS)
            self.assertNotIn('NAVER_COOKIES_JSON', run.call_args.kwargs['env'])
            self.assertEqual(run.call_args.kwargs['env']['TZ'], 'UTC')

    def test_source_errors_do_not_drop_other_reviews(self):
        coverage = []
        rows = [raw(1), raw(1), raw(2), raw(3, age=24), raw(4, age=-1), raw(5, rating=4),
                raw(6, '강제 종료', 5), raw(7, '로그인', 4), raw(8, rating=3), raw(9, rating=0)]
        with patch.object(apps, 'apple', side_effect=[rows, TimeoutError()]), patch.object(apps, 'google', return_value=[]):
            items = apps.collect({'app_ios:2'}, coverage, CUTOFF)
        self.assertEqual([i['post_id'] for i in items], ['app_ios:1', 'app_ios:6', 'app_ios:7', 'app_ios:8'])
        self.assertEqual([c['status'] for c in coverage], ['error'] * 4)
        self.assertEqual(coverage[0]['invalid'], 1)

    def test_aos_review_id_and_time(self):
        row = dict(raw(1), id='fd316c23-0800-4210-83ab-c417fc12e870', version=None)
        item = apps.review_item('app_aos', AOS, row, CUTOFF)
        self.assertEqual(item['post_id'], 'app_aos:' + row['id'])
        self.assertIn('reviewId=' + row['id'], item['url'])
        self.assertFalse(item['version'])
        for kwargs in (dict(id='../x'), dict(at='2026-12-24T01:00:00')):
            with self.assertRaises(ValueError):
                apps.review_item('app_aos', AOS, dict(row, **kwargs), CUTOFF)


class StoreDelivery(unittest.TestCase):
    setUp = production.ProductionRegression.setUp
    rehash = production.ProductionRegression.rehash
    reload_queue = production.ProductionRegression.reload_queue

    def prepare(self, bodies, blog=False):
        self.job, self.result = fixture(len(bodies) + int(blog))
        self.job.update(mode='production', self_test=False)
        data = self.job['input']
        data['seen_hash'] = common.seen_snapshot()[1]
        data['collection']['app_cutoff'] = CUTOFF.isoformat()
        for item in data['items']:
            item['dataset'] = 'live'
        for index, body in enumerate(bodies):
            item = apps.review_item('app_ios', IOS, raw(index+1, body), CUTOFF)
            data['items'][index] = item
            key = item['post_id']
            self.result['posts'][index].update(post_id=key, urgency='normal', summary=body,
                category='order_execution' if body == ORDER else 'neutral_other',
                evidence_quotes=[{'field': 'body_excerpt', 'quote': body}])
            self.result['groups'][index].update(member_post_ids=[key], representative_post_id=key)
        self.rehash()
        self.reload_queue()
        return data['items']

    def messages(self):
        with patch.dict(os.environ, {'NOTIFY_EMAIL': 'ops@example.invalid', 'EMAIL_CC': ''}):
            bot.consume(self.queue, self.job['job_id'])
        for call in self.server.sendmail.call_args_list:
            msg = message_from_string(call.args[2])
            yield (call.args[1][0], str(make_header(decode_header(msg['Subject']))),
                   msg.get_payload(0).get_payload(decode=True).decode())

    def test_ui_owner_only_card_history_and_ack(self):
        self.prepare([UI, UI])
        [(address, subject, body)] = self.messages()
        self.assertEqual(address, bot.ERROR_EMAIL)
        self.assertNotIn('앱 장애 의심', subject)
        for phrase in ('[iOS · v2.31.00 · ★2] 사용 소감 &lt;태그&gt;', '동일 버전 부정 리뷰 2건',
                       '카페·블로그 0건 · 앱 리뷰 2건 (iOS 2 / AOS 0)', '원문 보기', '담당자 : 최진후 차장'):
            self.assertIn(phrase, body)
        self.assertNotIn('앱 리뷰 경보', body)
        self.assertEqual(set(json.loads(self.path.read_text())), {'app_ios:1', 'app_ios:2'})
        self.remote_history = self.path.read_bytes()
        bot.ack(self.queue, self.job['job_id'])
        self.queue.files['index.json'] = {'bot_id': bot.BOT_ID, 'jobs': [self.job['job_id']]}
        previous = bot.outstanding(self.queue)
        self.assertEqual(len(previous), 2)
        self.assertEqual(len(apps.history(previous, {'app_ios:2'}, CUTOFF)), 1)
        self.assertFalse(apps.history(previous, previous, CUTOFF + timedelta(days=1)))
        self.assertFalse(bot.consume(self.queue, self.job['job_id']))
        self.assertEqual(self.server.sendmail.call_count, 1)

    def test_cross_round_same_version(self):
        items = self.prepare([ORDER])
        trends = apps.Trends(self.job, self.result)
        self.assertTrue(trends.suspect(self.result['groups']))
        previous = dict(trends.rows['app_ios:1'], version='1.0')
        self.job['input']['collection']['app_history'] = {'app_ios:9': previous}
        allowed = lambda: common.broadcast_groups(self.result, self.result['groups'], self.job)
        self.assertFalse(allowed())
        previous['version'] = items[0]['version']
        self.assertTrue(allowed())
        previous['incident'] = '로그인'
        self.assertFalse(allowed())
        previous.update(incident='주문', store='1166032655')
        self.assertFalse(allowed())

    def test_broadcast_repeated_failure_and_mixed_isolation(self):
        self.prepare([ORDER, ORDER, UI])
        messages = list(self.messages())
        self.assertEqual({m[0] for m in messages}, {bot.OWNER_EMAIL, bot.ERROR_EMAIL, "ops@example.invalid"})
        for address, subject, body in messages:
            executive = address != bot.ERROR_EMAIL
            self.assertEqual('동일 버전 주문 오류 제보 2건' in body, executive)
            self.assertEqual(ORDER in body, executive)
            self.assertEqual(UI in body, not executive)
            self.assertIn('앱 장애 의심', subject)

    def test_owner_suspect_not_in_blog_subject_or_body(self):
        self.prepare([ORDER], blog=True)
        for address, subject, body in self.messages():
            self.assertEqual('앱 장애 의심' in subject, address == bot.ERROR_EMAIL)
            self.assertEqual('apps.apple.com' in body, address == bot.ERROR_EMAIL)

    def test_low_star_thresholds_kst_and_score_floor(self):
        for count in (2, 3, 4, 5):
            items = self.prepare([UI] * count)
            groups = self.result['groups']
            self.assertEqual(apps.Trends(self.job, self.result).suspect(groups), count >= 3)
            self.assertEqual(bool(common.broadcast_groups(self.result, groups, self.job)), count >= 5)
        self.result['posts'][0]['score'] = 1
        self.assertEqual(len(common.broadcast_groups(self.result, groups, self.job)), 4)
        items[0]['published_at'] = (CUTOFF - timedelta(hours=9)).isoformat()
        self.assertFalse(common.broadcast_groups(self.result, groups, self.job))

    def test_store_validation_and_group_separation(self):
        items = self.prepare([ORDER], blog=True)
        for change in (dict(url='https://example.org'), dict(store_id='1166032655'),
                       dict(source='blog'), dict(rating=6), dict(published_at=(CUTOFF-timedelta(days=1)).isoformat())):
            original = items[0].copy()
            items[0].update(change)
            self.job['input_hash'] = self.result['input_hash'] = bot.digest(self.job['input'])
            with self.assertRaises(ValueError):
                common.validate(self.job, self.result, allow_production=True)
            items[0].update(original)
        self.job['input_hash'] = self.result['input_hash'] = bot.digest(self.job['input'])
        self.result['groups'][0]['member_post_ids'].extend(self.result['groups'].pop()['member_post_ids'])
        with self.assertRaisesRegex(ValueError, '개별 판정'):
            common.validate(self.job, self.result, allow_production=True)

    def test_subscription_collects_four_feeds_without_naver_login(self):
        module = MagicMock()
        module.CAFES = []
        module.get_blog_post_list.return_value = []
        android = dict(raw(3), id='fd316c23-0800-4210-83ab-c417fc12e870')
        with patch.object(common, 'collector', return_value=module), \
             patch.object(common, 'collector_auth', return_value=(False, 'unknown', False)), \
             patch('playwright.sync_api.sync_playwright'), patch.object(common, 'now', return_value=CUTOFF), \
             patch.dict(os.environ, {'GITHUB_RUN_ID': 'offline-stores'}), \
             patch.object(apps, 'apple', side_effect=[[raw(1)], [raw(2)]]), \
             patch.object(apps, 'google', side_effect=[[android], TimeoutError()]):
            common.collect(self.queue, production=True)
        job, _ = self.queue.get('jobs/negative-production-offline-stores.json')
        data = job['input']
        self.assertEqual(job['input_hash'], bot.digest(data))
        self.assertEqual(job['paid_ai_calls'], 0)
        self.assertEqual([i['post_id'] for i in data['items']], ['app_ios:1', 'app_ios:2', 'app_aos:' + android['id']])
        self.assertEqual([c['status'] for c in data['collection']['coverage']], ['ok'] * 4 + ['error'])
        self.smtp.assert_not_called()
        self.assertEqual(json.loads(self.path.read_text()), {})

    def test_low_star_cluster_and_missing_versions(self):
        items = self.prepare([ORDER, ORDER])
        for item in items:
            item['version'] = ''
        self.assertFalse(common.broadcast_groups(self.result, self.result['groups'], self.job))
        self.prepare([UI] * 5)
        messages = list(self.messages())
        self.assertEqual(len(messages), 2)
        for address, subject, body in messages:
            self.assertIn('앱 장애 의심', subject)
            self.assertEqual(body.count('오늘 ★1~2 리뷰 5건'), 1)
            self.assertIn('json#:~:text=1', body)
            self.assertIn('리뷰 ID', body)
            self.assertNotEqual(address, bot.ERROR_EMAIL)

    def test_store_failure_no_normal_zero(self):
        self.prepare([])
        self.job['input']['collection']['coverage'] = [{'source':'app_aos', 'name':'AOS 한투', 'status':'error'}]
        self.rehash()
        self.reload_queue()
        [(address, subject, body)] = self.messages()
        self.assertNotIn('탐지 없음', subject)
        self.assertIn('수집원 오류 · AOS 한투', body)
        self.assertNotIn('정상 실행', body)
