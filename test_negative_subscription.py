"""운영 수신자·전송 잠금·만료·이력 ACK를 실제 SMTP/API 없이 검증한다."""
import copy
from contextlib import ExitStack, redirect_stdout
from datetime import timedelta
from io import StringIO
import json
import os
from pathlib import Path
import smtplib
import tempfile
import unittest
from unittest.mock import MagicMock, call, patch

from negative_queue import digest, now
import negative_subscription as bot
import negative_verification as common
from test_negative_verification import fixture, MemoryQueue


class ProductionRegression(unittest.TestCase):
    def test_partial_public_401_holds_only_denied_post_and_keeps_delivery(self):
        cafe = next(c for c in common.collector().CAFES if c['id'] == 'stocktraining')
        cid = cafe['num_id']
        module = MagicMock()
        module.CAFES = [cafe]
        sample = self.job['input']['items'][0]
        module.get_post_list.return_value = [
            {'post_id':str(pid), 'title':title, 'url':f'https://cafe.naver.com/f-e/cafes/{cid}/articles/{pid}'}
            for pid, title in [(101, '한투 가입인사'), (102, sample['title'])]]
        module.get_blog_post_list.return_value = []
        denied = MagicMock(status_code=401)
        denied.json.return_value = {'result': {'errorCode':'0004', 'reason':'로그인하지 않았습니다.'}}
        ok = MagicMock(status_code=200)
        article = dict(id=102, subject=sample['title'], isReadable=True, isOpen=True, isBlind=False,
                       writeDate=int((now()-timedelta(minutes=3)).timestamp()*1000),
                       contentHtml='<p>'+sample['body_excerpt']+'</p>')
        ok.json.return_value = {'result': dict(cafeId=int(cid), articleId=102, article=article)}
        with patch.object(common, 'collector', return_value=module), \
             patch.object(common, 'collector_auth', return_value=(False, 'absent', False)), \
             patch.object(common.apps, 'collect', return_value=[]), \
             patch('playwright.sync_api.sync_playwright'), \
             patch('negative_sources.requests.get', side_effect=[denied, ok]) as get, \
             patch.dict(os.environ, {'GITHUB_RUN_ID':'123456789'}):
            common.collect(self.queue, production=True)
        self.assertEqual(get.call_args_list, [
            call(f'https://article.cafe.naver.com/gw/v4/cafes/{cid}/articles/{pid}',
                 timeout=(3, 6), allow_redirects=False) for pid in (101, 102)])
        page = module.get_post_list.call_args.args[0]
        page.wait_for_timeout.assert_called_once_with(1000)
        module.get_post_detail.assert_not_called()
        job_id = 'negative-production-123456789'
        job = self.queue.get('jobs/'+job_id+'.json')[0]
        collection = job['input']['collection']
        record = collection['coverage'][0]
        self.assertEqual(record['status'], 'ok')
        self.assertEqual(record['public_unavailable'], {'http_401':1})
        self.assertEqual(record['public_recovered'], 1)
        self.assertNotIn('auth_cookie_issue', collection)
        self.assertEqual([p['body_status'] for p in job['input']['items']], ['missing', 'collected'])

        held, valid = 'stocktraining:101', 'stocktraining:102'
        _, result = fixture(2)
        result.update(job_id=job_id, input_hash=job['input_hash'])
        result['posts'][0]['post_id'] = held
        result['posts'][1]['post_id'] = valid
        for group, pid in zip(result['groups'], (held, valid)):
            group.update(member_post_ids=[pid], representative_post_id=pid)
        with self.assertRaisesRegex(ValueError, '본문 미확보'):
            common.validate(job, result, allow_production=True)
        result['posts'][0].update(verdict='needs_review', score=None, category='unresolved',
            reason='가입인사 본문 열람 제한', urgency='watch', evidence_quotes=[],
            company_attribution='ambiguous', claim_status='unverified',
            summary='가입인사 글의 본문을 확인할 수 없습니다. 제목만으로 회사 관련 불만을 판단하기 어렵습니다.',
            internal_action='본문 공개 여부를 확인한다. 다음 수집에서 본문을 확보하면 다시 검토한다.',
            reply_draft='내용을 좀 더 알려 주시면 좋겠습니다.')
        result['groups'] = result['groups'][1:]
        self.queue.put('results/'+job_id+'.json', result)
        self.assertTrue(bot.consume(self.queue, job_id))
        self.assertEqual(self.server.sendmail.call_count, 3)
        self.assertEqual(set(json.loads(self.path.read_text())), {valid})
        bot.repair_auxiliary(self.queue, job_id)
        self.assertEqual(self.queue.get('reviews/'+job_id+'.json')[0]['post_ids'], [held])

    def test_optional_followup_never_rewrites_legacy_or_active_rounds(self):
        for status in ('pending','sending','uncertain','delivery_complete','completed'):
            with self.subTest(status=status):
                row, sha = self.queue.get(self.queue.path)
                row['status'] = status
                if status != 'completed':
                    row['auxiliary_pending'] = {'previews/'+self.job['job_id']+'.json':{'hash':'unused'}}
                else:
                    row.pop('auxiliary_pending', None)
                self.queue.put(self.queue.path, row, sha)
                with patch.object(self.queue, 'put') as writes:
                    bot.repair_pending(self.queue, self.job['job_id'])
                writes.assert_not_called()
        self.smtp.assert_not_called()

    def test_optional_409_after_mail_keeps_ack_and_repairs_without_smtp(self):
        from negative_queue import QueueHTTPError
        path = 'previews/'+self.job['job_id']+'.json'
        original = self.queue.put
        def failing_put(target, value, sha=None):
            if target == path:
                self.assertEqual(self.server.sendmail.call_count, 3)
                raise QueueHTTPError('PUT', 409)
            return original(target, value, sha)
        self.assertTrue(bot.consume(self.queue, self.job['job_id']))
        self.remote_history = self.path.read_bytes()
        bot.ack(self.queue, self.job['job_id'])
        with patch.object(self.queue, 'put', side_effect=failing_put):
            bot.repair_pending(self.queue, self.job['job_id'])
        row = self.queue.get(self.queue.path)[0]
        self.assertEqual(set(row['auxiliary_pending']), {path})
        self.assertEqual(row['status'], 'completed')
        self.assertTrue(all(v == 'accepted' for v in row['receipts'].values()))
        # Optional artifact repair is valid after TTL: no analysis, history rewrite or SMTP.
        row, sha = self.queue.get(self.queue.path)
        row['expires_at'] = (now()-timedelta(hours=1)).isoformat()
        original(self.queue.path, row, sha)
        original('index.json', {'bot_id':bot.BOT_ID, 'jobs':[self.job['job_id']]})
        with patch.object(bot, 'write_history', side_effect=AssertionError('history replay')):
            bot.repair_pending(self.queue)
        repaired = self.queue.get(self.queue.path)[0]
        self.assertEqual(repaired['auxiliary_pending'], {})
        self.assertEqual(repaired['status'], 'completed')
        self.assertTrue(repaired['history_ack'])
        self.assertEqual(repaired['receipts'], row['receipts'])
        self.assertEqual(digest(self.queue.get(path)[0]), row['auxiliary_pending'][path]['hash'])
        self.assertEqual(self.server.sendmail.call_count, 3)

    def test_optional_existing_different_artifact_is_never_overwritten(self):
        path = 'reviews/'+self.job['job_id']+'.json'
        existing = {'post_ids':['foreign'], 'retry_next_collection':True}
        self.queue.put(path, existing)
        self.assertTrue(bot.consume(self.queue, self.job['job_id']))
        bot.repair_auxiliary(self.queue, self.job['job_id'])
        self.assertEqual(self.queue.get(path)[0], existing)
        self.assertEqual(set(self.queue.get(self.queue.path)[0]['auxiliary_pending']), {path})
        self.assertEqual(self.server.sendmail.call_count, 3)

    def test_optional_progress_cas_failure_preserves_pending_intent_and_receipts(self):
        original = self.queue.put
        def failing_progress(path, value, sha=None):
            if path == self.queue.path and value.get('status') == 'delivery_complete' and not value.get('auxiliary_pending'):
                raise RuntimeError('auxiliary metadata CAS conflict')
            return original(path, value, sha)
        with patch.object(self.queue, 'put', side_effect=failing_progress):
            self.assertTrue(bot.consume(self.queue, self.job['job_id']))
            bot.repair_auxiliary(self.queue, self.job['job_id'])
        row = self.queue.get(self.queue.path)[0]
        self.assertEqual(len(row['auxiliary_pending']), 3)
        self.assertTrue(all(v == 'accepted' for v in row['receipts'].values()))
        bot.repair_auxiliary(self.queue, self.job['job_id'])
        self.assertEqual(self.queue.get(self.queue.path)[0]['auxiliary_pending'], {})
        self.assertEqual(self.server.sendmail.call_count, 3)

    def test_optional_repair_rejects_changed_result_without_overwrite_or_resend(self):
        original = self.queue.put
        def fail_artifacts(path, value, sha=None):
            if not path.startswith('jobs/'):
                raise RuntimeError('optional store unavailable')
            return original(path, value, sha)
        with patch.object(self.queue, 'put', side_effect=fail_artifacts):
            bot.consume(self.queue, self.job['job_id'])
        path = 'results/'+self.job['job_id']+'.json'
        changed, sha = self.queue.get(path)
        changed['posts'][0]['summary'] += ' changed'
        original(path, changed, sha)
        with patch.object(self.queue, 'put', wraps=original) as writes:
            bot.repair_auxiliary(self.queue, self.job['job_id'])
        writes.assert_not_called()
        self.assertEqual(self.server.sendmail.call_count, 3)

    def test_partial_missing_body_sends_verified_issue_and_excludes_hold_from_seen(self):
        self.job, self.result = fixture(2)
        self.job.update(mode='production', self_test=False)
        self.job['input']['seen_hash'] = common.seen_snapshot()[1]
        for source in self.job['input']['items']:
            source['dataset'] = 'live'
        held = self.job['input']['items'][1]
        held.update(body_status='missing', body_excerpt='')
        self.result['posts'][1].update(verdict='needs_review', score=None,
            category='unresolved', urgency='watch', evidence_quotes=[])
        self.result['groups'] = self.result['groups'][:1]
        self.rehash(); self.reload_queue()
        bot.consume(self.queue, self.job['job_id'])
        self.assertEqual(self.server.sendmail.call_count, 3)
        self.assertEqual(set(json.loads(self.path.read_text())), {'blog:offline0'})
        bot.repair_auxiliary(self.queue, self.job['job_id'])
        self.assertEqual(self.queue.get('reviews/'+self.job['job_id']+'.json')[0]['post_ids'], ['blog:offline1'])

    def test_long_contextual_summary_reaches_existing_mail_without_truncation(self):
        from email import message_from_string
        summary=('작성자는 한국투자증권 앱에서 주문을 시도했지만 계속 실패했고, 실제 체결 여부도 확인할 수 없었다고 주장했다. '
                 '문제 제기는 주가 하락이나 단순한 화면 선호가 아니라 주문 접수 상태를 알 수 없다는 이용 불편에 관한 것이다. '
                 '작성자는 주문 화면을 다시 확인하고 안내를 구했으나 원문에 장애 원인이나 회사의 공식 확인 내용은 제시하지 않았으며, '
                 '오류 때문에 실제 자산 손실이 발생했다는 주장도 하지 않았다. '
                 '따라서 주문 시도와 접수·체결 내역의 일치 여부를 확인해야 하며, 현재 자료만으로 실제 미체결이나 금전 피해를 확정할 수 없다.')
        self.assertGreater(len(summary),240)
        self.assertLessEqual(len(summary),700)
        source=self.job['input']['items'][0]
        source['body_excerpt']+='\n'+summary
        source['body_original_chars']=source['body_excerpt_chars']=len(source['body_excerpt'])
        self.result['posts'][0]['summary']=summary
        self.rehash();self.reload_queue()
        bot.consume(self.queue,self.job['job_id'])
        for call in self.server.sendmail.call_args_list:
            mail=message_from_string(call.args[2])
            body=mail.get_payload(0).get_payload(decode=True).decode()
            self.assertIn(summary,body)
            self.assertIn('실제 미체결이나 금전 피해를 확정할 수 없다.',body)

    def test_truncated_blog_with_evidence_keeps_delivery_and_history(self):
        self.job['input']['items'][0]['body_truncated']=True
        self.rehash();self.reload_queue()
        bot.consume(self.queue,self.job['job_id'])
        self.assertGreater(self.server.sendmail.call_count,0)
        state=self.queue.get(self.queue.path)[0]
        self.assertTrue(all(value=='accepted' for value in state['receipts'].values()))
        self.assertEqual(state['status'],'delivery_complete')
        self.assertIn(self.result['posts'][0]['post_id'],json.loads(self.path.read_text()))
        self.remote_history=self.path.read_bytes()
        bot.ack(self.queue,self.job['job_id'])
        self.assertTrue(self.queue.get(self.queue.path)[0]['history_ack'])

    def test_executive_to_group_cc_preserves_receipts_and_private_low_score_copy(self):
        from email import message_from_string
        from email.utils import getaddresses
        executive = 'kwakjin@koreainvestment.com'
        group = 'risk_aigent@googlegroups.com'
        with patch.dict(os.environ, {'NOTIFY_EMAIL': executive, 'EMAIL_CC': group+','+executive}):
            bot.consume(self.queue, self.job['job_id'])
        calls = self.server.sendmail.call_args_list
        self.assertEqual([c.args[1] for c in calls], [[executive], [group]])
        for call in calls:
            mail = message_from_string(call.args[2])
            self.assertEqual([a for _, a in getaddresses(mail.get_all('To'))], [executive])
            self.assertEqual(mail['Cc'], group)
            self.assertIsNone(mail['Bcc'])
        state = self.queue.get(self.queue.path)[0]
        self.assertEqual(list(state['receipts'].values()), ['accepted', 'accepted'])
        self.path.write_text('{}\n')
        self.result['posts'][0].update(score=1, urgency='normal')
        self.reload_queue()
        self.server.sendmail.reset_mock()
        with patch.dict(os.environ, {'NOTIFY_EMAIL': executive, 'EMAIL_CC': group}):
            bot.consume(self.queue, self.job['job_id'])
        call = self.server.sendmail.call_args
        self.assertEqual(call.args[1], [bot.ERROR_EMAIL])
        mail = message_from_string(call.args[2])
        self.assertEqual(mail['To'], bot.ERROR_EMAIL)
        self.assertIsNone(mail['Cc'])

    def test_two_point_boundary_controls_actual_envelopes_and_history(self):
        from email import message_from_string
        for score in (1,1.99,2,2.01):
            with self.subTest(score=score):
                self.path.write_text('{}\n')
                self.result['posts'][0].update(score=score,urgency='normal',reviewed=True)
                self.reload_queue()
                self.server.sendmail.reset_mock()
                bot.consume(self.queue,self.job['job_id'])
                envelopes=[c.args[1][0] for c in self.server.sendmail.call_args_list]
                expected=[bot.OWNER_EMAIL,'ops@example.invalid','cc@example.invalid'] if score>=2 else [bot.ERROR_EMAIL]
                self.assertEqual(envelopes,expected)
                mail=message_from_string(self.server.sendmail.call_args.args[2])
                self.assertIn('부정 강도 : '+str(score)+'/10',mail.get_payload(0).get_payload(decode=True).decode())
                state=self.queue.get(self.queue.path)[0]
                self.assertEqual(state['processed_ids'],['blog:offline0'])
                self.assertEqual(list(state['receipts'].values()),['accepted']*len(expected))
                self.remote_history=self.path.read_bytes()
                bot.ack(self.queue,self.job['job_id'])
                self.assertTrue(self.queue.get(self.queue.path)[0]['history_ack'])

    def test_mixed_low_score_is_only_in_separate_owner_mail(self):
        from email import message_from_string
        self.job,self.result=fixture(2)
        self.job.update(mode='production',self_test=False)
        self.job['input']['seen_hash']=common.seen_snapshot()[1]
        self.notice_path.write_text(json.dumps(ExecutiveNoticeRegression.seed))
        self.stack.enter_context(patch.dict(os.environ, {'GITHUB_OUTPUT': str(Path(self.tmp)/'outputs')}))
        for i,source in enumerate(self.job['input']['items']):
            source.update(dataset='live',title='한국투자증권 경계 사례 '+str(i))
        self.result['posts'][0].update(score=1,urgency='high')
        self.result['posts'][1].update(score=2,urgency='normal')
        self.rehash();self.reload_queue()
        with patch.dict(os.environ,{'NOTIFY_EMAIL':'risk_aigent@googlegroups.com','EMAIL_CC':''}):
            bot.consume(self.queue,self.job['job_id'])
        self.assertEqual([c.args[1] for c in self.server.sendmail.call_args_list],
                         [['risk_aigent@googlegroups.com'],[bot.ERROR_EMAIL]])
        for call in self.server.sendmail.call_args_list:
            body=message_from_string(call.args[2]).get_payload(0).get_payload(decode=True).decode()
            owner=call.args[1]==[bot.ERROR_EMAIL]
            self.assertEqual('경계 사례 0' in body,owner)
            self.assertEqual('경계 사례 1' in body,not owner)
            self.assertEqual('시스템 업데이트' in body, not owner)
        self.remote_history=self.path.read_bytes()
        bot.ack(self.queue,self.job['job_id'])
        self.assertEqual(len(self.queue.get(self.queue.path)[0]['processed_ids']),2)
        count=self.server.sendmail.call_count
        self.assertFalse(bot.consume(self.queue,self.job['job_id']))
        self.assertEqual(self.server.sendmail.call_count,count)

    def test_low_score_urgency_never_bypasses_two_point_broadcast_threshold(self):
        from email import message_from_string
        from email.header import decode_header
        self.result['posts'][0].update(score=1,urgency='high',reviewed=True)
        self.reload_queue()
        bot.consume(self.queue,self.job['job_id'])
        self.assertEqual([c.args[1] for c in self.server.sendmail.call_args_list],[[bot.ERROR_EMAIL]])
        mail=message_from_string(self.server.sendmail.call_args.args[2])
        subject=''.join(v.decode(enc or 'utf-8') if isinstance(v,bytes) else v for v,enc in decode_header(mail['Subject']))
        self.assertIn('우선 확인 · 본인 전용',subject)
        self.assertIn('우선 확인 · 피해 확정 아님',mail.get_payload(0).get_payload(decode=True).decode())

    def test_low_score_owner_refusal_blocks_history_and_ack(self):
        self.result['posts'][0].update(score=1,urgency='normal')
        self.reload_queue()
        self.server.sendmail.side_effect=smtplib.SMTPRecipientsRefused({bot.ERROR_EMAIL:(550,b'refused')})
        before=self.path.read_bytes()
        with self.assertRaisesRegex(RuntimeError,'SMTP 거부'):
            bot.consume(self.queue,self.job['job_id'])
        self.assertEqual(self.path.read_bytes(),before)
        self.assertEqual(self.queue.get(self.queue.path)[0]['status'],'uncertain')
        with self.assertRaisesRegex(RuntimeError,'ACK'):
            bot.ack(self.queue,self.job['job_id'])

    def test_group_maximum_controls_broadcast_ranking_and_display(self):
        import negative_mail
        self.job,self.result=fixture(32)
        self.result['posts'][0].update(score=1,urgency='normal')
        self.result['posts'][31].update(score=8,urgency='high')
        group=self.result['groups'][0]
        group['member_post_ids'].append('blog:offline31')
        self.result['groups'].pop()
        selected,deferred=common.selected_groups(self.result)
        self.assertEqual(selected[0]['group_id'],group['group_id'])
        self.assertEqual(len(deferred),1)
        self.assertIn(group,common.broadcast_groups(self.result,selected))
        inputs={p['post_id']:p for p in self.job['input']['items']}
        posts={p['post_id']:p for p in self.result['posts']}
        body=negative_mail.render(self.job,self.result,inputs,posts,[group],[],executive=True)
        self.assertIn('부정 강도 : 8/10',body)
        self.assertNotIn('부정 강도 : 1/10',body)

    def test_executive_renderer_independently_excludes_low_score_cards(self):
        import negative_mail
        self.result['posts'][0].update(score=1,urgency='normal')
        inputs,posts=common.validate(self.job,self.result,allow_production=True)
        with self.assertRaisesRegex(ValueError,'임원용'):
            negative_mail.render(self.job,self.result,inputs,posts,self.result['groups'],[],executive=True)

    def test_band_colors_and_maximum_banner_are_distinct(self):
        import negative_mail
        for score,color in ((1,'#2e7d32'),(2,'#2e7d32'),(5,'#9a6700'),(8,'#c05600'),(9,'#c62828')):
            value={'title':'한국투자증권 표시 검수','url':'https://example.invalid/item',
                   'matched_kw':'한투','score':score,'summary':'표시 검수','source':'blog'}
            body=negative_mail.render_email([value],1,1)
            self.assertIn('background:'+color+';padding:20px',body)
            self.assertIn('color:'+color,body)
            self.assertIn('부정 강도 : '+str(score)+'/10',body)

    def test_known_owner_group_removes_direct_company_copy_and_preserves_ack(self):
        from email import message_from_string
        group='risk_aigent@googlegroups.com'
        self.job['input']['collection']={'coverage':[{'status':'cookie_required'}]}
        self.rehash()
        self.reload_queue()
        with patch.dict(os.environ,{'GMAIL_USER':bot.ERROR_EMAIL,
                                   'NOTIFY_EMAIL':group+','+bot.OWNER_EMAIL,
                                   'EMAIL_CC':bot.OWNER_EMAIL+',exec@example.invalid,'+group}):
            bot.consume(self.queue,self.job['job_id'])
            self.assertEqual([c.args[1] for c in self.server.sendmail.call_args_list],
                             [[group],['exec@example.invalid']])
            for call in self.server.sendmail.call_args_list:
                mail=message_from_string(call.args[2])
                self.assertEqual(mail['To'],call.args[1][0])
                self.assertIsNone(mail['Cc'])
                self.assertIsNone(mail['Bcc'])
                body=mail.get_payload(0).get_payload(decode=True).decode('utf-8')
                self.assertIn('주문이 계속 실패',body)
                self.assertNotIn('NAVER_COOKIES_JSON',body)
            bot.repair_auxiliary(self.queue,self.job['job_id'])
            self.assertIn('NAVER_COOKIES_JSON',self.queue.get('previews/'+self.job['job_id']+'.json')[0]['html'])
            state=self.queue.get(self.queue.path)[0]
            import hashlib
            self.assertNotIn(hashlib.sha256(bot.OWNER_EMAIL.encode()).hexdigest(),state['receipts'])
            self.assertEqual(list(state['receipts'].values()),['accepted']*2)
            self.remote_history=self.path.read_bytes()
            bot.ack(self.queue,self.job['job_id'])
            self.assertEqual(self.queue.get(self.queue.path)[0]['status'],'completed')
            self.assertTrue(self.queue.get(self.queue.path)[0]['history_ack'])
            self.assertFalse(bot.consume(self.queue,self.job['job_id']))
            self.assertEqual(self.server.sendmail.call_count,2)

    def test_known_group_in_cc_also_removes_case_variant_owner_copy(self):
        group='RISK_AIGENT@GOOGLEGROUPS.COM'
        with patch.dict(os.environ,{'NOTIFY_EMAIL':bot.OWNER_EMAIL.upper()+',exec@example.invalid',
                                   'EMAIL_CC':group+','+bot.OWNER_EMAIL+',risk_aigent@googlegroups.com'}):
            self.assertEqual(bot.recipients(1)[1],['exec@example.invalid',group.lower()])
            self.assertEqual(bot.recipients(0)[1],[bot.ERROR_EMAIL])

    def test_group_refusal_never_falls_back_to_direct_owner_or_marks_history(self):
        group='risk_aigent@googlegroups.com'
        self.server.sendmail.side_effect=smtplib.SMTPRecipientsRefused({group:(550,b'refused')})
        before=self.path.read_bytes()
        with patch.dict(os.environ,{'NOTIFY_EMAIL':group,'EMAIL_CC':bot.OWNER_EMAIL}):
            with self.assertRaisesRegex(RuntimeError,'SMTP 거부'):
                bot.consume(self.queue,self.job['job_id'])
        self.assertEqual([c.args[1] for c in self.server.sendmail.call_args_list],[[group]])
        state=self.queue.get(self.queue.path)[0]
        self.assertEqual(state['status'],'uncertain')
        self.assertEqual(list(state['receipts'].values()),['rejected'])
        self.assertEqual(self.path.read_bytes(),before)

    def test_legacy_known_group_has_one_report_and_status_still_uses_gmail(self):
        import ast, html
        from datetime import datetime
        from email import message_from_string
        import negative_mail
        group='risk_aigent@googlegroups.com'
        node=next(n for n in ast.parse(Path('monitor.py').read_text()).body
                  if isinstance(n,ast.FunctionDef) and n.name=='send_alert_batch')
        namespace=dict(vars(bot),DRY_RUN=False,API_STATS={},datetime=datetime,KST=common.KST,
                       html=html,build_card=negative_mail.build_card,GMAIL_USER=bot.ERROR_EMAIL,
                       GMAIL_APP_PW='offline',RECIPIENTS=[group.upper(),bot.OWNER_EMAIL],CC_RECIPIENTS=[bot.OWNER_EMAIL],
                       log=lambda *args:None,_from_header=lambda:bot.ERROR_EMAIL,
                       _addr_header=lambda value:value,_notify_send_failure=lambda *args:None)
        exec(compile(ast.Module(body=[node],type_ignores=[]),'legacy-group-report','exec'),namespace)
        post={'title':'한국투자증권 주문 오류','url':'https://example.invalid/finding',
              'matched_kw':'한국투자증권','score':3,'summary':'주문 오류 신고','reply':'주문 내역 확인',
              'source':'blog','cafe_name':'블로그'}
        namespace['send_alert_batch']([post],1,1,[])
        self.server.sendmail.assert_called_once()
        call=self.server.sendmail.call_args
        self.assertEqual(call.args[1],[group])
        self.assertEqual(message_from_string(call.args[2])['To'],group)
        self.server.sendmail.reset_mock()
        self.server.sendmail.return_value={group:(550,b'refused')}
        with self.assertRaisesRegex(RuntimeError,'SMTP 전원 거부'):
            namespace['send_alert_batch']([post],1,1,[])
        self.assertEqual(self.server.sendmail.call_args.args[1],[group])
        self.server.sendmail.return_value={}
        self.server.sendmail.reset_mock()
        namespace['send_alert_batch']([],1,1,[{'title':'검토 대상','url':'https://example.invalid/review'}])
        self.server.sendmail.assert_called_once()
        self.assertEqual(self.server.sendmail.call_args.args[1],[bot.ERROR_EMAIL])

    def test_smtp_sender_is_not_implicitly_copied_and_owner_gets_diagnostics(self):
        from email import message_from_string
        self.job['input']['collection']={'coverage':[{'status':'cookie_required'}]}
        self.rehash()
        self.reload_queue()
        with patch.dict(os.environ,{'GMAIL_USER':'sender@example.invalid',
                                   'NOTIFY_EMAIL':'exec@example.invalid','EMAIL_CC':''}):
            bot.consume(self.queue,self.job['job_id'])
        self.assertEqual([call.args[1] for call in self.server.sendmail.call_args_list],
                         [[bot.OWNER_EMAIL],['exec@example.invalid']])
        self.server.login.assert_called_with('sender@example.invalid','offline')
        for call in self.server.sendmail.call_args_list:
            self.assertEqual(call.args[0],'sender@example.invalid')
            mail=message_from_string(call.args[2])
            self.assertEqual(mail['To'],call.args[1][0])
            body=mail.get_payload(0).get_payload(decode=True).decode('utf-8')
            self.assertEqual('NAVER_COOKIES_JSON' in body,call.args[1]==[bot.OWNER_EMAIL])

    def test_group_report_does_not_copy_gmail_sender_and_ack_still_completes(self):
        group='report@example.googlegroups.com'
        with patch.dict(os.environ,{'GMAIL_USER':bot.ERROR_EMAIL,
                                   'NOTIFY_EMAIL':group,'EMAIL_CC':group}):
            bot.consume(self.queue,self.job['job_id'])
        self.assertEqual([call.args[1] for call in self.server.sendmail.call_args_list],
                         [[bot.OWNER_EMAIL],[group]])
        state=self.queue.get(self.queue.path)[0]
        self.assertEqual(state['smtp_accepted'],2)
        self.assertEqual(list(state['receipts'].values()),['accepted']*2)
        self.remote_history=self.path.read_bytes()
        bot.ack(self.queue,self.job['job_id'])
        self.assertEqual(self.queue.get(self.queue.path)[0]['status'],'completed')

    def test_explicit_sender_recipient_is_preserved(self):
        with patch.dict(os.environ,{'GMAIL_USER':bot.ERROR_EMAIL,
                                   'NOTIFY_EMAIL':bot.ERROR_EMAIL,'EMAIL_CC':''}):
            self.assertEqual(bot.recipients(1),
                             (bot.ERROR_EMAIL,[bot.OWNER_EMAIL,bot.ERROR_EMAIL]))

    def test_status_only_never_goes_to_distinct_sender_or_executives(self):
        with patch.dict(os.environ,{'GMAIL_USER':'sender@example.invalid'}):
            self.assertEqual(bot.recipients(0),('sender@example.invalid',[bot.ERROR_EMAIL]))

    def test_error_cookie_notices_and_verification_use_only_gmail(self):
        import refresh_cookies
        from email import message_from_string
        with patch.dict(os.environ,{'GMAIL_USER':'sender@example.invalid',
                                   'NOTIFY_EMAIL':bot.ERROR_EMAIL,'EMAIL_CC':'','TEST_MODE':'1'}):
            self.server.__enter__.return_value=self.server
            bot.notify_error()
            queue=MagicMock()
            queue.get.return_value=(None,None)
            self.assertEqual(refresh_cookies.owner_notice(queue,'cookie_required'),'accepted')
            common.send_owner('owner diagnostic','diagnostic body',common.owner())
        self.assertEqual(self.server.sendmail.call_count,3)
        for call, recipient in zip(self.server.sendmail.call_args_list,
                                   [bot.ERROR_EMAIL, bot.ERROR_EMAIL, bot.ERROR_EMAIL]):
            self.assertEqual(call.args[:2],('sender@example.invalid',[recipient]))
            mail=message_from_string(call.args[2])
            self.assertEqual(mail['To'],recipient)
            self.assertIsNone(mail['Cc'])
            self.assertIsNone(mail['Bcc'])

    def test_error_notice_does_not_prescribe_cookie_renewal_for_preflight_denial(self):
        from email import message_from_string
        report = {'status':'probe_unconfirmed', 'probe_checks':{
            'block_reason':'article_preflight_403', 'anonymous_details':['PRIVATE']}}
        self.server.__enter__.return_value = self.server
        with patch.object(bot.Path, 'read_text', return_value=json.dumps(report)):
            bot.notify_error()
        call = self.server.sendmail.call_args
        self.assertEqual(call.args[1], [bot.ERROR_EMAIL])
        body = message_from_string(call.args[2]).get_payload(0).get_payload(decode=True).decode('utf-8')
        self.assertIn('HTTP 403', body)
        self.assertNotIn('갱신이 필요', body)
        self.assertNotIn('PRIVATE', body)

    def test_cookie_failure_notice_never_claims_no_negative_and_preserves_recipient(self):
        self.server.__enter__.return_value=self.server
        from email import message_from_string
        from email.header import decode_header
        with patch.dict(os.environ,{'GMAIL_USER':'sender@example.invalid'}), patch.object(bot.Path,'read_text',return_value=json.dumps({'status':'invalid','untrusted':'PRIVATE-NOT-TO-LOG'})):
            bot.notify_error()
        call=self.server.sendmail.call_args
        self.assertEqual(call.args[:2],('sender@example.invalid',[bot.ERROR_EMAIL]))
        mail=message_from_string(call.args[2])
        subject=''.join(v.decode(enc or 'utf-8') if isinstance(v,bytes) else v for v,enc in decode_header(mail['Subject']))
        self.assertIn('인증 확인 필요',subject)
        self.assertNotIn('탐지 없음',subject)
        body=mail.get_payload(0).get_payload(decode=True).decode('utf-8')
        self.assertIn('노트북을 켜서',body)
        self.assertIn('부정 없음으로 판정한 결과가 아닙니다',body)
        self.assertNotIn('PRIVATE-NOT-TO-LOG',body)

    def test_legacy_operational_statuses_use_only_gmail(self):
        import ast, html
        from datetime import datetime
        from email import message_from_string
        names={'send_status_email','_notify_send_failure'}
        nodes=[node for node in ast.parse(Path('monitor.py').read_text()).body
               if isinstance(node,ast.FunctionDef) and node.name in names]
        namespace=dict(vars(bot),DRY_RUN=False,datetime=datetime,KST=common.KST,html=html,
                       GMAIL_USER='sender@example.invalid',GMAIL_APP_PW='offline',
                       log=lambda *args:None,_from_header=lambda:'sender@example.invalid',
                       _addr_header=lambda value:value)
        exec(compile(ast.Module(body=nodes,type_ignores=[]),'legacy-status','exec'),namespace)
        self.server.__enter__.return_value=self.server
        namespace['send_status_email']('error','offline diagnostic')
        namespace['_notify_send_failure']('offline test',{'exec@example.invalid':(550,b'refused')})
        namespace['send_status_email']('warning','offline cookie warning')
        namespace['send_status_email']('no_result')
        self.assertEqual(self.server.sendmail.call_count,4)
        for call, recipient in zip(self.server.sendmail.call_args_list,
                                   [bot.ERROR_EMAIL] * 4):
            self.assertEqual(call.args[:2],('sender@example.invalid',[recipient]))
            mail=message_from_string(call.args[2])
            self.assertEqual(mail['To'],recipient)
            self.assertIsNone(mail['Cc'])
            self.assertIsNone(mail['Bcc'])

    def test_mixed_diagnostics_only_reach_owner_envelope(self):
        from email import message_from_string
        self.job,self.result=fixture(2)
        self.job.update(mode='production',self_test=False)
        for entry in self.job['input']['items']:entry['dataset']='live'
        self.job['input']['seen_hash']=common.seen_snapshot()[1]
        self.job['input']['collection']={'coverage':[{'status':'cookie_required'}],
                                       'cookie_auth_status':'unverified','cookie_auth_verified':False}
        self.job['input']['items'][1].update(body_status='missing',body_excerpt='')
        self.result['posts'][1].update(verdict='needs_review',score=None,evidence_quotes=[])
        self.result['groups']=self.result['groups'][:1]
        self.rehash()
        self.reload_queue()
        self.assertTrue(bot.consume(self.queue,self.job['job_id']))
        for call in self.server.sendmail.call_args_list:
            mail=message_from_string(call.args[2])
            body=mail.get_payload(0).get_payload(decode=True).decode('utf-8')
            self.assertIn('주문이 계속 실패',body)
            self.assertIn('224000000001',body)
            self.assertNotIn('확인필요',mail['Subject'])
            for diagnostic in ('NAVER_COOKIES_JSON','본문 미수집','회원 전용 본문 인증 미확인','224000000002'):
                if call.args[1]==['111715@koreainvestment.com']:
                    self.assertIn(diagnostic,body)
                else:
                    self.assertNotIn(diagnostic,body)
            self.assertIsNone(mail['Cc'])
            self.assertIsNone(mail['Bcc'])

    def test_executive_renderer_rejects_status_only_and_omits_deferred_notice(self):
        import negative_mail
        inputs,posts=common.validate(self.job,self.result,allow_production=True)
        selected,_=common.selected_groups(self.result)
        body=negative_mail.render(self.job,self.result,inputs,posts,selected,[{}],production=True,executive=True)
        self.assertNotIn('이월 이슈',body)
        with self.assertRaises(ValueError):
            negative_mail.render(self.job,self.result,inputs,posts,[],[],production=True,executive=True)

    def test_legacy_batch_isolates_review_panel_by_envelope(self):
        import ast, html
        from datetime import datetime
        from email import message_from_string
        import negative_mail
        node=next(n for n in ast.parse(Path('monitor.py').read_text()).body
                  if isinstance(n,ast.FunctionDef) and n.name=='send_alert_batch')
        namespace=dict(vars(bot),DRY_RUN=False,API_STATS={},datetime=datetime,KST=common.KST,
                       html=html,build_card=negative_mail.build_card,GMAIL_USER='sender@example.invalid',
                       GMAIL_APP_PW='offline',RECIPIENTS=['ops@example.invalid'],CC_RECIPIENTS=[],
                       log=lambda *args:None,_from_header=lambda:'sender@example.invalid',
                       _addr_header=lambda value:value,_warn_refused=lambda *args:None)
        exec(compile(ast.Module(body=[node],type_ignores=[]),'legacy-batch','exec'),namespace)
        post={'title':'한국투자증권 주문 오류','url':'https://example.invalid/finding',
              'matched_kw':'한국투자증권','score':3,'summary':'주문 오류 신고','reply':'주문 내역 확인',
              'source':'blog','cafe_name':'블로그'}
        unresolved={'title':'검토 대상','url':'https://example.invalid/review'}
        namespace['send_alert_batch']([post],2,2,[unresolved])
        self.assertEqual([call.args[1] for call in self.server.sendmail.call_args_list],
                         [[bot.OWNER_EMAIL],['ops@example.invalid']])
        for call in self.server.sendmail.call_args_list:
            mail=message_from_string(call.args[2])
            body=mail.get_payload(0).get_payload(decode=True).decode('utf-8')
            self.assertIn('주문 오류 신고',body)
            if call.args[1]==['111715@koreainvestment.com']:
                self.assertIn('본문 미수집',body)
                self.assertIn('https://example.invalid/review',body)
            else:
                self.assertNotIn('본문 미수집',body)
                self.assertNotIn('https://example.invalid/review',body)

        self.server.sendmail.reset_mock()
        namespace['send_alert_batch']([],1,1,[unresolved])
        self.server.sendmail.assert_called_once()
        call=self.server.sendmail.call_args
        self.assertEqual(call.args[1],[bot.ERROR_EMAIL])
        mail=message_from_string(call.args[2])
        self.assertEqual(mail['To'],bot.ERROR_EMAIL)
        self.assertIsNone(mail['Cc'])
        self.assertIsNone(mail['Bcc'])
        body=mail.get_payload(0).get_payload(decode=True).decode('utf-8')
        self.assertIn('https://example.invalid/review',body)

    def setUp(self):
        self.stack=ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(redirect_stdout(StringIO()))
        self.tmp=self.stack.enter_context(tempfile.TemporaryDirectory())
        self.notice_path = Path(self.tmp) / 'executive_update_notice.json'
        self.stack.enter_context(patch.object(bot.notice, 'PATH', self.notice_path))
        self.path=Path(self.tmp)/'seen.json'
        self.path.write_text('{}\n')
        self.stack.enter_context(patch.dict(os.environ,{'NEGATIVE_SEEN_PATH':str(self.path),
            'GMAIL_USER':'111715@koreainvestment.com','GMAIL_APP_PW':'offline',
            'NOTIFY_EMAIL':'ops@example.invalid,111715@koreainvestment.com',
            'EMAIL_CC':'cc@example.invalid,ops@example.invalid','GITHUB_REF':'refs/heads/main'}))
        self.job,self.result=fixture()
        self.job.update(mode='production',self_test=False)
        self.job['input']['items'][0]['dataset']='live'
        self.job['input']['seen_hash']=common.seen_snapshot()[1]
        self.rehash()
        self.queue=MemoryQueue(self.job,self.result)
        self.remote_history=self.path.read_bytes()
        self.queue.source=lambda path:(Path(bot.CONFIG_PATH).read_bytes(),'config') if path==bot.CONFIG_PATH else ((Path('negative_policy.json').read_bytes(),'policy') if path=='negative_policy.json' else (self.remote_history,'history-blob'))
        self.server=MagicMock()
        self.server.sendmail.return_value={}
        self.smtp=self.stack.enter_context(patch.object(bot.smtplib,'SMTP_SSL',return_value=self.server))

    def rehash(self):
        self.job['input_hash']=digest(self.job['input'])
        self.result['input_hash']=self.job['input_hash']

    def reload_queue(self):
        self.queue.files[self.queue.path]=copy.deepcopy(self.job)
        self.queue.files['results/'+self.job['job_id']+'.json']=copy.deepcopy(self.result)

    def test_live_policy_change_blocks_mail_and_keeps_pending_history(self):
        original = self.queue.source
        self.queue.source = lambda path: (b'{"policy_version":"negative-subscription-v1","changed":true}', 'changed') if path == 'negative_policy.json' else original(path)
        before = self.path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, '정책 원문 변경'):
            bot.consume(self.queue, self.job['job_id'])
        self.server.sendmail.assert_not_called()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.queue.get(self.queue.path)[0]['status'], 'pending')

    def test_recipient_receipts_history_push_and_ack_required_for_completed(self):
        self.assertTrue(bot.consume(self.queue,self.job['job_id']))
        state=self.queue.get(self.queue.path)[0]
        self.assertEqual(state['status'],'delivery_complete')
        self.assertEqual(list(state['receipts'].values()),['accepted']*3)
        self.assertEqual(self.server.sendmail.call_count,3)
        self.assertEqual([c.args[1] for c in self.server.sendmail.call_args_list],
                         [['111715@koreainvestment.com'],['ops@example.invalid'],['cc@example.invalid']])
        self.assertIn(self.job['input']['items'][0]['post_id'],json.loads(self.path.read_text()))
        with self.assertRaisesRegex(RuntimeError,'이력 불일치'):bot.ack(self.queue,self.job['job_id'])
        self.remote_history=self.path.read_bytes()
        bot.ack(self.queue,self.job['job_id'])
        state=self.queue.get(self.queue.path)[0]
        self.assertEqual(state['status'],'completed')
        self.assertTrue(state['history_ack'])
        self.assertEqual(state['paid_ai_calls'],0)
        self.assertFalse(bot.consume(self.queue,self.job['job_id']))
        self.assertEqual(self.server.sendmail.call_count,3)

    def test_smtp_login_failure_is_pending_and_no_history_change(self):
        self.server.login.side_effect=smtplib.SMTPAuthenticationError(535,b'no')
        with self.assertRaises(smtplib.SMTPAuthenticationError):bot.consume(self.queue,self.job['job_id'])
        self.assertEqual(self.queue.get(self.queue.path)[0]['status'],'pending')
        self.assertEqual(self.queue.get(self.queue.path)[0]['receipts'],{})
        self.assertEqual(self.path.read_bytes(),self.remote_history)
        self.server.sendmail.assert_not_called()

    def test_existing_thirty_day_history_retention_is_preserved(self):
        old={'old':(now()-timedelta(days=31)).isoformat(),'recent':now().isoformat()}
        self.path.write_bytes(bot.history_bytes(old))
        self.remote_history=self.path.read_bytes()
        self.job['input']['seen_hash']=common.seen_snapshot()[1]
        self.rehash();self.reload_queue()
        bot.consume(self.queue,self.job['job_id'])
        saved=json.loads(self.path.read_text())
        self.assertNotIn('old',saved)
        self.assertEqual(saved['recent'],old['recent'])
        self.assertIn(self.result['posts'][0]['post_id'],saved)

    def test_history_write_failure_after_acceptance_never_resends(self):
        with patch.object(bot,'write_history',side_effect=OSError('disk')):
            with self.assertRaises(OSError):bot.consume(self.queue,self.job['job_id'])
        self.assertEqual(self.queue.get(self.queue.path)[0]['status'],'delivery_complete')
        self.assertEqual(list(self.queue.get(self.queue.path)[0]['receipts'].values()),['accepted']*3)
        with self.assertRaisesRegex(RuntimeError,'잠금'):bot.consume(self.queue,self.job['job_id'])
        self.assertEqual(self.server.sendmail.call_count,3)
        with self.assertRaisesRegex(RuntimeError,'이력 불일치'):bot.ack(self.queue,self.job['job_id'])

    def test_disconnect_after_data_is_uncertain_and_cannot_retry(self):
        self.server.sendmail.side_effect=ConnectionResetError('unknown after DATA')
        with self.assertRaises(ConnectionResetError):bot.consume(self.queue,self.job['job_id'])
        self.assertEqual(self.queue.get(self.queue.path)[0]['status'],'uncertain')
        with self.assertRaisesRegex(RuntimeError,'잠금'):bot.consume(self.queue,self.job['job_id'])
        self.server.sendmail.assert_called_once()
        self.assertEqual(self.path.read_bytes(),self.remote_history)

    def test_partial_rejection_preserves_accepted_without_completing_or_resending(self):
        self.server.sendmail.side_effect=[{},smtplib.SMTPRecipientsRefused({'ops@example.invalid':(550,b'no')})]
        with self.assertRaisesRegex(RuntimeError,'SMTP 거부'):bot.consume(self.queue,self.job['job_id'])
        state=self.queue.get(self.queue.path)[0]
        self.assertEqual(state['status'],'uncertain')
        self.assertEqual(list(state['receipts'].values()),['accepted','rejected','planned'])
        self.assertEqual(self.path.read_bytes(),self.remote_history)
        with self.assertRaises(RuntimeError):bot.consume(self.queue,self.job['job_id'])
        self.assertEqual(self.server.sendmail.call_count,2)

    def test_cookie_notice_uses_kst_collection_not_delivery_hour(self):
        import negative_mail as mail
        for hour in (8, 15, 22):
            job = dict(created_at=f'2026-12-24T{hour:02d}:01:00+09:00',
                       mail_rendered_at='2026-12-24T09:12:00+09:00', input={})
            for coverage in ([], [{'status':'cookie_required'}]):
                collection = dict(coverage=coverage, cookie_expiring=['NID_AUT'])
                job['input']['collection'] = collection
                body = mail.render(job, {}, {}, {}, [], [], production=True)
                self.assertEqual('재등록' in body, hour == 8)
                self.assertIn('담당자 : 최진후 차장', body)
                if coverage:
                    self.assertIn('접근 보류 1곳', body)
                    self.assertEqual(mail.status_suffix(collection, {}, {}), ' | 수집 제한')

    def test_promo_is_owner_reference_only_and_never_seen(self):
        from email import message_from_string
        from email.policy import default
        import negative_mail as mail
        src = self.job['input']['items'][0]
        src.update(body_status='missing', body_excerpt='', source='cafe')
        row = self.result['posts'][0]
        row.update(verdict='needs_review', score=None, category='unresolved',
                   urgency='normal', evidence_quotes=[])
        self.result['groups'] = []
        inputs, posts = {row['post_id']:src}, {row['post_id']:row}
        for title in ('한국투자증권 특판 발행어음 연 5.1%, 1년 만기 이자 계산해 봤습니다',
                      '한국투자증권 해외주식 WELCOME PACK 미국주식 수수료 0.06% 우대 이벤트'):
            for suffix in (' 미지급', ' 로그인 오류', ' 먹통', ' 왜 안되나요?', ' 불만', ''):
                src['title'] = title + suffix
                self.assertEqual(bool(mail.split_reviews(inputs, posts)[0]), bool(suffix))
        self.rehash()
        self.reload_queue()
        bot.consume(self.queue, self.job['job_id'])
        call = self.server.sendmail.call_args
        self.assertEqual(call.args[1], [bot.ERROR_EMAIL])
        msg = message_from_string(call.args[2], policy=default)
        self.assertIn('저위험 보류', msg['Subject'])
        body = msg.get_payload(0).get_content()
        self.assertIn(src['title'], body)
        self.assertNotIn('확인필요', body)
        self.assertEqual(json.loads(self.path.read_text()), {})
        self.assertEqual(self.queue.get(self.queue.path)[0]['processed_ids'], [])

    def test_no_negative_sends_only_gmail_and_holds_missing_body(self):
        self.job['input']['items'][0]['body_status']='missing'
        self.result['posts'][0].update(verdict='needs_review',score=None,category='unresolved',urgency='watch',evidence_quotes=[])
        self.result['groups']=[]
        self.rehash();self.reload_queue()
        bot.consume(self.queue,self.job['job_id'])
        self.server.sendmail.assert_called_once()
        self.assertEqual(self.server.sendmail.call_args.args[1],[bot.ERROR_EMAIL])
        self.assertEqual(json.loads(self.path.read_text()),{})
        self.assertEqual(self.queue.get(self.queue.path)[0]['processed_ids'],[])
        bot.repair_auxiliary(self.queue,self.job['job_id'])
        self.assertTrue(self.queue.get('reviews/'+self.job['job_id']+'.json')[0]['retry_next_collection'])

    def test_non_negative_is_saved_after_gmail_status_mail(self):
        self.result['posts'][0].update(verdict='non_negative',score=0,urgency='watch',category='neutral_other')
        self.result['groups']=[]
        self.reload_queue()
        bot.consume(self.queue,self.job['job_id'])
        self.server.sendmail.assert_called_once()
        self.assertEqual(self.server.sendmail.call_args.args[1],[bot.ERROR_EMAIL])
        self.assertIn(self.result['posts'][0]['post_id'],json.loads(self.path.read_text()))

    def test_status_receipt_transition_survives_stale_main_read(self):
        self.result['posts'][0].update(verdict='non_negative',score=0,urgency='watch',category='neutral_other')
        self.result['groups']=[]
        self.reload_queue()
        real_get=self.queue.get
        def stale_get(path):
            row,sha=real_get(path)
            if path==self.queue.path and row['status']=='sending' and set(row['receipts'].values())=={'accepted'}:
                row['receipts']={k:'sending' for k in row['receipts']}
                return row,str(int(sha)-1)
            return row,sha
        with patch.object(self.queue,'get',side_effect=stale_get):
            self.assertTrue(bot.consume(self.queue,self.job['job_id']))
        state=real_get(self.queue.path)[0]
        self.assertEqual(state['status'],'delivery_complete')
        self.assertEqual(list(state['receipts'].values()),['accepted'])
        self.server.sendmail.assert_called_once()
        self.assertEqual(self.server.sendmail.call_args.args[1],[bot.ERROR_EMAIL])
        self.remote_history=self.path.read_bytes()
        bot.ack(self.queue,self.job['job_id'])
        self.assertEqual(real_get(self.queue.path)[0]['status'],'completed')
        self.assertEqual(self.server.sendmail.call_count,1)

    def test_concurrent_job_change_after_acceptance_is_never_overwritten(self):
        self.result['posts'][0].update(verdict='non_negative',score=0,urgency='watch',category='neutral_other')
        self.result['groups']=[]
        self.reload_queue()
        real_put=self.queue.put
        def concurrent_put(path,value,sha=None):
            response=real_put(path,value,sha)
            if path==self.queue.path and value['status']=='sending' and set(value['receipts'].values())=={'accepted'}:
                self.queue.files[path].update(status='uncertain',other_writer_hold=True)
                self.queue.revisions[path]=str(int(self.queue.revisions[path])+1)
            return response
        with patch.object(self.queue,'put',side_effect=concurrent_put):
            with self.assertRaisesRegex(RuntimeError,'CAS mismatch'):
                bot.consume(self.queue,self.job['job_id'])
        state=self.queue.get(self.queue.path)[0]
        self.assertEqual(state['status'],'uncertain')
        self.assertTrue(state['other_writer_hold'])
        self.assertEqual(list(state['receipts'].values()),['accepted'])
        self.assertEqual(self.path.read_bytes(),self.remote_history)
        with self.assertRaisesRegex(RuntimeError,'잠금'):
            bot.consume(self.queue,self.job['job_id'])
        self.assertEqual(self.server.sendmail.call_count,1)

    def test_exact_history_is_durable_before_smtp_and_can_ack_without_resend(self):
        import hashlib
        original_expiry=self.job['expires_at']
        def accepted(sender,targets,payload):
            state=self.queue.get(self.queue.path)[0]
            raw=state['expected_seen_after_snapshot'].encode('utf-8')
            self.assertEqual(hashlib.sha256(raw).hexdigest(),state['expected_seen_after_hash'])
            self.assertEqual(state['expires_at'],original_expiry)
            return {}
        self.server.sendmail.side_effect=accepted
        with patch.object(bot,'write_history',side_effect=OSError('offline history failure')):
            with self.assertRaisesRegex(OSError,'offline history failure'):
                bot.consume(self.queue,self.job['job_id'])
        state=self.queue.get(self.queue.path)[0]
        self.assertEqual(state['status'],'delivery_complete')
        self.remote_history=state['expected_seen_after_snapshot'].encode('utf-8')
        calls=self.server.sendmail.call_count
        with patch.object(bot.smtplib,'SMTP_SSL',side_effect=AssertionError('ACK must not send')):
            bot.ack(self.queue,self.job['job_id'])
        self.assertEqual(self.queue.get(self.queue.path)[0]['status'],'completed')
        self.assertEqual(self.server.sendmail.call_count,calls)

    def test_missing_reservation_write_sha_stops_before_smtp(self):
        real_put=self.queue.put
        def missing_sha(path,value,sha=None):
            response=real_put(path,value,sha)
            return {} if path==self.queue.path and value.get('status')=='sending' else response
        with patch.object(self.queue,'put',side_effect=missing_sha):
            with self.assertRaisesRegex(RuntimeError,'쓰기 확인 SHA'):
                bot.consume(self.queue,self.job['job_id'])
        self.server.sendmail.assert_not_called()
        self.assertEqual(self.path.read_bytes(),self.remote_history)

    def test_verified_or_historical_inputs_never_use_operating_recipients(self):
        for kind in ('verification','historical'):
            with self.subTest(kind=kind):
                if kind=='verification':self.job.update(mode='verification',self_test=True)
                else:
                    self.job.update(mode='production',self_test=False)
                    self.job['input']['items'][0]['dataset']='historical'
                self.rehash();self.reload_queue()
                with self.assertRaises(ValueError):bot.consume(self.queue,self.job['job_id'])
        self.smtp.assert_not_called()

    def test_changed_seen_refuses_mail(self):
        self.path.write_text('{"already":"2026-10-14T00:00:00+00:00"}')
        with self.assertRaisesRegex(RuntimeError,'이력 변경'):bot.consume(self.queue,self.job['job_id'])
        self.smtp.assert_not_called()

    def test_locked_or_expired_job_cannot_send(self):
        for state in ('sending','uncertain','delivery_complete','expired'):
            self.queue.files[self.queue.path]['status']=state
            with self.subTest(state=state),self.assertRaises(RuntimeError):bot.consume(self.queue,self.job['job_id'])
        self.smtp.assert_not_called()

    def test_unstarted_expired_job_cleans_but_any_receipt_stays_locked(self):
        self.queue.files['index.json']={'bot_id':'negative_monitor','jobs':[self.job['job_id']]}
        self.queue.revisions['index.json']='1'
        self.queue.files[self.queue.path]['expires_at']=(now()-timedelta(seconds=1)).isoformat()
        bot.outstanding(self.queue)
        self.assertEqual(self.queue.get(self.queue.path)[0]['status'],'expired')
        for status in ('pending','sending','uncertain','delivery_complete'):
            self.queue.files[self.queue.path].update(status=status,receipts={'hashed':'sending'})
            with self.subTest(status=status),self.assertRaisesRegex(RuntimeError,'미종결'):bot.outstanding(self.queue)
        self.smtp.assert_not_called()

    def test_paused_mode_does_not_read_queue_or_send(self):
        paused={**bot.settings(),'engine':'paused'}
        with patch.object(bot,'settings',return_value=paused):
            self.assertFalse(bot.consume(self.queue,self.job['job_id']))
            bot.collect(self.queue)
        self.smtp.assert_not_called()

    def test_expiry_records_missing_analysis_without_inventing_platform_error(self):
        self.queue.files['index.json']={'bot_id':'negative_monitor','jobs':[self.job['job_id']]}
        self.queue.revisions['index.json']='1'
        self.queue.files[self.queue.path]['expires_at']=(now()-timedelta(seconds=1)).isoformat()
        self.queue.files.pop('results/'+self.job['job_id']+'.json')
        before=copy.deepcopy(self.queue.files[self.queue.path])
        bot.outstanding(self.queue)
        evidence=self.queue.files['failures/'+self.job['job_id']+'-unstarted-timeout.json']
        self.assertEqual(evidence['code'],'analysis_evidence_missing')
        self.assertFalse(evidence['cause_confirmed'])
        self.assertIsNone(evidence['processed_count'])
        self.assertEqual(evidence['input_hash'],before['input_hash'])
        self.assertEqual(self.queue.files[self.queue.path]['input'],before['input'])
        self.assertEqual(self.queue.files[self.queue.path]['receipts'],{})
        self.smtp.assert_not_called()

    def test_expiry_preserves_checkpoint_stage_and_delivery_handoff_distinction(self):
        for saved_result,code in ((False,'analysis_blocked'),(True,'delivery_not_started')):
            with self.subTest(saved_result=saved_result):
                self.queue=MemoryQueue(self.job,self.result)
                self.queue.files['index.json']={'bot_id':'negative_monitor','jobs':[self.job['job_id']]}
                self.queue.files[self.queue.path]['expires_at']=(now()-timedelta(seconds=1)).isoformat()
                self.queue.files['analysis-attempts/'+self.job['job_id']+'.json']={
                    'state':'blocked','stage':'analyzing','processed_count':25}
                if not saved_result:self.queue.files.pop('results/'+self.job['job_id']+'.json')
                bot.outstanding(self.queue)
                evidence=self.queue.files['failures/'+self.job['job_id']+'-unstarted-timeout.json']
                self.assertEqual((evidence['code'],evidence['processed_count']),(code,25))
                self.assertFalse(evidence['cause_confirmed'])
                self.assertEqual(evidence['result_present'],saved_result)
        self.smtp.assert_not_called()

    def test_expiry_never_discards_missing_receipts_or_delivery_markers(self):
        for change in ({'receipts':None},{'receipts':[]},{'sending_at':'recorded'},
                       {'delivery_at':'recorded'},{'delivery_evidence':{'r':'accepted'}},
                       {'expected_seen_after_hash':'planned'},{'processed_ids':['post']}):
            with self.subTest(change=change):
                self.reload_queue()
                self.queue.files['index.json']={'bot_id':'negative_monitor','jobs':[self.job['job_id']]}
                self.queue.files[self.queue.path].update(change,expires_at=(now()-timedelta(seconds=1)).isoformat())
                before=copy.deepcopy(self.queue.files)
                with self.assertRaisesRegex(RuntimeError,'미종결'):bot.outstanding(self.queue)
                self.assertEqual(self.queue.files,before)
        self.smtp.assert_not_called()

    def test_expiry_evidence_write_failure_keeps_original_pending(self):
        self.queue.files['index.json']={'bot_id':'negative_monitor','jobs':[self.job['job_id']]}
        self.queue.files[self.queue.path]['expires_at']=(now()-timedelta(seconds=1)).isoformat()
        with patch.object(self.queue,'put',side_effect=RuntimeError('evidence unavailable')):
            with self.assertRaisesRegex(RuntimeError,'evidence'):bot.outstanding(self.queue)
        self.assertEqual(self.queue.files[self.queue.path]['status'],'pending')
        self.smtp.assert_not_called()

    def test_pause_between_login_and_state_record_preserves_pending(self):
        active=bot.settings()
        with patch.object(bot,'settings',side_effect=[active,active,RuntimeError('구독 운영 중지')]):
            with self.assertRaisesRegex(RuntimeError,'구독 운영 중지'):bot.consume(self.queue,self.job['job_id'])
        self.assertEqual(self.queue.get(self.queue.path)[0]['status'],'pending')
        self.server.sendmail.assert_not_called()

    def test_deferred_groups_never_enter_sent_history(self):
        job,result=fixture(35)
        job.update(mode='production',self_test=False)
        for source in job['input']['items']:source['dataset']='live'
        job['input']['seen_hash']=common.seen_snapshot()[1]
        job['input_hash']=digest(job['input']);result['input_hash']=job['input_hash']
        queue=MemoryQueue(job,result);queue.source=self.queue.source
        bot.consume(queue,job['job_id'])
        saved=json.loads(self.path.read_text())
        self.assertEqual(len(saved),30)
        bot.repair_auxiliary(queue,job['job_id'])
        held=queue.get('deferred/'+job['job_id']+'.json')[0]['member_post_ids']
        self.assertEqual(len(held),5)
        self.assertFalse(set(held)&set(saved))

    def test_public_request_requires_main_and_exact_metadata(self):
        valid={'operation':'consume','job_id':'negative-production-123','request_id':'run-123','self_test':False,'dry_run':False}
        self.assertEqual(bot.request_arguments(valid),valid['job_id'])
        for edit in ({'self_test':True},{'dry_run':True},{'job_id':'$(whoami)'},{'body':'private source'}):
            with self.subTest(edit=edit),self.assertRaises(ValueError):bot.request_arguments({**valid,**edit})
        with patch.dict(os.environ,{'GITHUB_REF':'refs/heads/test'}),self.assertRaises(ValueError):bot.request_arguments(valid)

    def test_original_mail_layout_replaces_compact_review_layout(self):
        rendered=common.render(self.job,self.result,production=True)
        self.assertIn('AI 요약',rendered)
        self.assertIn('AI 추천 대응',rendered)
        self.assertIn('background:#9a6700',rendered)
        self.assertIn('부정 강도 :',rendered)
        self.assertNotIn('내부 확인·대응',rendered)
        self.assertNotIn('부정여론 모니터링 결과',rendered)
        self.assertNotIn('비부정·보류 판정 근거',rendered)
        self.assertNotIn('unconfirmed',rendered)
        self.assertNotIn('[TEST]',rendered)
        self.smtp.assert_not_called()

    def test_pending_after_login_failure_can_be_consumed_again(self):
        self.server.login.side_effect=smtplib.SMTPAuthenticationError(535,b'no')
        with self.assertRaises(smtplib.SMTPAuthenticationError):bot.consume(self.queue,self.job['job_id'])
        self.server.login.side_effect=None
        self.assertTrue(bot.consume(self.queue,self.job['job_id']))
        self.assertEqual(self.queue.get(self.queue.path)[0]['status'],'delivery_complete')

    def test_preflight_message_stays_owner_only_and_separates_storage_issue(self):
        import negative_mail
        collection = self.job['input']['collection'] = {
            'coverage':[{'status':'cookie_required'}], 'cookie_auth_status':'probe_unconfirmed',
            'cookie_auth_verified':False, 'article_preflight_denied':True}
        for hour, issue in [(8,False), (8,True), (15,True)]:
            self.job['created_at'] = f'2026-12-25T{hour:02}:00:00+09:00'
            collection['auth_cookie_issue'] = issue
            self.rehash()
            body = common.render(self.job, self.result, production=True)
            self.assertIn('OPTIONS', body)
            self.assertIn('HTTP 403', body)
            self.assertIn('회원 전용 본문 인증 미확인', body)
            self.assertNotIn('재등록 필요', body)
            self.assertEqual('저장된 쿠키도 별도 확인' in body, issue and hour == 8)
            inputs, posts = common.validate(self.job, self.result, allow_production=True)
            executive = negative_mail.render(self.job, self.result, inputs, posts,
                                              self.result['groups'], [], production=True, executive=True)
            self.assertNotIn('OPTIONS', executive)
        self.smtp.assert_not_called()

    def test_group_member_links_and_cookie_warning_in_mail(self):
        self.job,self.result=fixture(2)
        self.job.update(mode='production',self_test=False)
        for entry in self.job['input']['items']:entry['dataset']='live'
        self.job['input']['collection']={'coverage':[{'status':'cookie_required'}]}
        self.result['groups']=[{'group_id':'g','issue_key':'k','member_post_ids':['blog:offline0','blog:offline1'],
                                'representative_post_id':'blog:offline0','group_reason':'같은 주문 실패'}]
        self.rehash()
        rendered=common.render(self.job,self.result,production=True)
        self.assertIn('유사 이슈',rendered)
        self.assertIn('224000000002',rendered)
        self.assertIn('NAVER_COOKIES_JSON 재등록 필요',rendered)
        self.assertLess(rendered.index('NAVER_COOKIES_JSON'),rendered.index('AI 요약'))
        self.job['input']['collection']={'coverage':[], 'cookie_expiring':['NID_AUT']}
        self.rehash()
        self.assertIn('7일 내 만료 예정(NID_AUT)',common.render(self.job,self.result,production=True))
        self.job['input']['collection']={'coverage':[]}
        self.rehash()
        self.assertNotIn('재등록',common.render(self.job,self.result,production=True))

    def test_paid_model_paths_require_explicit_api_setting(self):
        module=common.collector()
        with self.assertRaisesRegex(RuntimeError,'유료 API'):module._require_paid_engine()
        self.assertEqual(module.API_STATS['calls'],0)

    def test_original_card_is_reused_without_a_paid_client(self):
        import ast,html
        import negative_mail
        source=Path('monitor.py').read_text()
        node=next(n for n in ast.parse(source).body if isinstance(n,ast.FunctionDef) and n.name=='build_card')
        namespace={'html':html,'KST':common.KST}
        exec(compile(ast.Module(body=[node],type_ignores=[]),'original-card','exec'),namespace)
        value={'title':'한국투자증권 주문 문의','url':'https://m.blog.naver.com/offline/224000000001',
               'matched_kw':'한국투자증권','score':2,'summary':'원문 요약','reply':'검토용 답변','source':'blog'}
        original=namespace['build_card'](value,1,1)
        expected=original.replace('#c62828','#2e7d32').replace('#fdecea','#edf7ed')
        self.assertEqual(expected,negative_mail.build_card(value,1,1))
        self.smtp.assert_not_called()

    def test_owner_preview_uses_restored_layout_without_becoming_production(self):
        self.job.update(mode='verification',self_test=True,production_preview=True)
        rendered=common.render(self.job,self.result)
        self.assertIn('background:#9a6700',rendered)
        self.assertIn('AI 추천 대응',rendered)
        self.assertIn('[TEST] 본인 전용',rendered)
        self.assertEqual(self.job['mode'],'verification')
        self.smtp.assert_not_called()

    def test_no_negative_status_keeps_original_green_layout(self):
        self.result['posts'][0].update(verdict='non_negative',score=0)
        self.result['groups']=[]
        rendered=common.render(self.job,self.result,production=True)
        self.assertIn('background:#2e7d32',rendered)
        self.assertIn('탐지 없음 - 정상 실행',rendered)
        self.assertNotIn('AI 추천 대응',rendered)
        self.job['input']['collection']={'coverage':[{'status':'error','listed':0}]}
        self.rehash()
        degraded=common.render(self.job,self.result,production=True)
        self.assertIn('수집 상태 확인 필요',degraded)
        self.assertNotIn('탐지 없음 - 정상 실행',degraded)

    def test_review_only_keeps_original_review_panel(self):
        self.job['input']['items'][0].update(body_status='missing',body_excerpt='')
        self.result['posts'][0].update(verdict='needs_review',score=None,evidence_quotes=[])
        self.result['groups']=[]
        self.rehash()
        rendered=common.render(self.job,self.result,production=True)
        self.assertIn('확인필요',rendered)
        self.assertIn('본문 미수집 1건',rendered)
        self.assertIn('224000000001',rendered)
        self.assertNotIn('탐지 없음 - 정상 실행',rendered)

    def test_original_layout_escapes_untrusted_title_and_date(self):
        self.job['input']['items'][0].update(title='<script>한국투자증권</script>',date_raw='<img src=x>')
        self.rehash()
        rendered=common.render(self.job,self.result,production=True)
        self.assertIn('&lt;script&gt;',rendered)
        self.assertIn('&lt;img src=x&gt;',rendered)
        self.assertNotIn('<script>',rendered)
        self.assertNotIn('<img src=x>',rendered)

    def test_restored_body_is_sent_as_html_mime(self):
        from email import message_from_string
        rendered=common.render(self.job,self.result,production=True)
        mail=message_from_string(bot.message('test',rendered,'111715@koreainvestment.com','ops@example.invalid'))
        part=next(p for p in mail.walk() if p.get_content_type()=='text/html')
        self.assertEqual(part.get_payload(decode=True).decode('utf-8'),rendered)
        self.assertIn('background:#9a6700',part.get_payload(decode=True).decode('utf-8'))
        self.smtp.assert_not_called()



class QueueWriteConflictRegression(unittest.TestCase):
    def setUp(self):
        sleeper = patch('negative_queue.time.sleep')
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def queue(self):
        from negative_queue import Queue
        return Queue.__new__(Queue)

    def test_unrelated_branch_conflict_retries_only_unchanged_target(self):
        from negative_queue import QueueHTTPError
        q=self.queue()
        q.get=MagicMock(return_value=({'receipts':{'r':'planned'}},'old-blob'))
        q.request=MagicMock(side_effect=[QueueHTTPError('PUT',409,'REQ:1'),{'content':{'sha':'new-blob'}}])
        value={'receipts':{'r':'sending'}}
        q.put('jobs/job.json',value,'old-blob')
        self.assertEqual(q.request.call_count,2)
        self.assertEqual(q.request.call_args_list[0],q.request.call_args_list[1])
        q.get.assert_called_once_with('jobs/job.json')

    def test_changed_target_even_identical_value_never_retries(self):
        from negative_queue import QueueHTTPError
        q=self.queue();value={'receipts':{'r':'sending'}}
        q.get=MagicMock(return_value=(value,'other-blob'))
        q.request=MagicMock(side_effect=QueueHTTPError('PUT',409,'REQ:2'))
        with self.assertRaises(QueueHTTPError):q.put('jobs/job.json',value,'old-blob')
        self.assertEqual(q.request.call_count,1)

    def test_conflicts_are_bounded_and_nonconflict_errors_are_not_retried(self):
        from negative_queue import QueueHTTPError
        for status in [409,422,403]:
            q=self.queue();q.get=MagicMock(return_value=({},'old-blob'))
            q.request=MagicMock(side_effect=QueueHTTPError('PUT',status,'REQ:3'))
            with self.assertRaises(QueueHTTPError):q.put('jobs/job.json',{},'old-blob')
            self.assertEqual(q.request.call_count,5 if status==409 else 1)
        q=self.queue();q.request=MagicMock(side_effect=RuntimeError('network unknown'))
        with self.assertRaises(RuntimeError):q.put('jobs/job.json',{},'old-blob')
        self.assertEqual(q.request.call_count,1)

    def test_conflicting_create_requires_path_still_absent(self):
        from negative_queue import QueueHTTPError
        for current,sha,retries in [(None,None,2),({},'existing',1)]:
            q=self.queue();q.get=MagicMock(return_value=(current,sha))
            q.request=MagicMock(side_effect=[QueueHTTPError('PUT',409,'REQ:4'),{}])
            if retries==2:q.put('checks/new.json',{})
            else:
                with self.assertRaises(QueueHTTPError):q.put('checks/new.json',{})
            self.assertEqual(q.request.call_count,retries)

    def test_http_error_preserves_only_status_method_and_request_id(self):
        import urllib.error
        from negative_queue import QueueHTTPError
        q=self.queue();q.token='private-test-token'
        error=urllib.error.HTTPError('https://api.github.com/private',409,'conflict',
                                    {'X-GitHub-Request-Id':'ABCD:1234'},None)
        with patch('negative_queue.urllib.request.urlopen',side_effect=error):
            with self.assertRaises(QueueHTTPError) as caught:q.request('/contents/test','PUT',{})
        self.assertEqual((caught.exception.method,caught.exception.status,caught.exception.request_id),
                         ('PUT',409,'ABCD:1234'))
        self.assertNotIn('private-test-token',str(caught.exception))


class ConsumeFailureEvidenceRegression(unittest.TestCase):
    # Reuse the existing all-mocked SMTP/private-queue fixture only.
    setUp = ProductionRegression.setUp
    rehash = ProductionRegression.rehash
    reload_queue = ProductionRegression.reload_queue
    def test_receipt_write_failure_keeps_planned_and_private_detail(self):
        from negative_queue import QueueHTTPError
        original=self.queue.put
        def put(path,value,sha=None):
            if path==self.queue.path and 'sending' in value.get('receipts',{}).values():
                raise QueueHTTPError('PUT',409,'REQ:RECEIPT')
            return original(path,value,sha)
        self.queue.put=put
        before=self.path.read_bytes()
        with self.assertRaises(QueueHTTPError):bot.consume(self.queue,self.job['job_id'])
        state=self.queue.get(self.queue.path)[0]
        self.assertEqual(state['status'],'uncertain')
        self.assertEqual(list(state['receipts'].values()),['planned']*3)
        self.server.sendmail.assert_not_called()
        self.assertEqual(self.path.read_bytes(),before)
        failures=[v for p,v in self.queue.files.items() if p.startswith('failures/')]
        self.assertEqual(len(failures),1)
        event=failures[0]
        self.assertEqual(event['stage'],'receipt_sending')
        self.assertEqual(event['error']['http_status'],409)
        self.assertEqual(event['error']['request_id'],'REQ:RECEIPT')
        self.assertEqual(list(event['receipts'].values()),['planned']*3)
        self.assertNotIn('input',event)
        with self.assertRaisesRegex(RuntimeError,'잠금'):bot.consume(self.queue,self.job['job_id'])
        self.server.sendmail.assert_not_called()

    def test_smtp_uncertainty_is_not_retried_and_sensitive_error_is_redacted(self):
        self.server.sendmail.side_effect=ConnectionResetError(
            'unknown after DATA secret-value exec@example.invalid Authorization: Bearer hidden')
        with patch.dict(os.environ,{'NEGATIVE_QUEUE_TOKEN':'secret-value'}):
            with self.assertRaises(ConnectionResetError):bot.consume(self.queue,self.job['job_id'])
        failures=[v for p,v in self.queue.files.items() if p.startswith('failures/')]
        text=json.dumps(failures)
        for forbidden in ['secret-value','exec@example.invalid','hidden']:
            self.assertNotIn(forbidden,text)
        self.assertEqual(failures[0]['stage'],'smtp_send')
        self.assertEqual(self.queue.get(self.queue.path)[0]['status'],'uncertain')
        self.server.sendmail.assert_called_once()

    def test_failure_record_error_preserves_primary_and_lock(self):
        original=self.queue.put
        def put(path,value,sha=None):
            if path.startswith('failures/'):raise RuntimeError('audit unavailable')
            return original(path,value,sha)
        self.queue.put=put;self.server.sendmail.side_effect=ConnectionResetError('after DATA')
        from contextlib import redirect_stderr
        output=StringIO()
        with redirect_stderr(output),self.assertRaises(ConnectionResetError):
            bot.consume(self.queue,self.job['job_id'])
        self.assertIn('비공개 오류 기록 저장 실패',output.getvalue())
        self.assertEqual(self.queue.get(self.queue.path)[0]['status'],'uncertain')
        self.server.sendmail.assert_called_once()


    def test_unrelated_commit_before_receipt_write_recovers_without_smtp_retry(self):
        import base64,urllib.parse
        from negative_queue import Queue,QueueHTTPError,PREFIX
        original=self.queue.put;adapter=Queue.__new__(Queue);adapter.get=self.queue.get
        conflicts=[]
        def request(suffix,method,data):
            path=urllib.parse.unquote(suffix.split('/contents/'+PREFIX+'/')[1])
            value=json.loads(base64.b64decode(data['content']))
            if path==self.queue.path and 'sending' in value.get('receipts',{}).values() and not conflicts:
                conflicts.append(path);raise QueueHTTPError('PUT',409,'REQ:BRANCH')
            return original(path,value,data.get('sha'))
        adapter.request=request
        self.queue.put=lambda path,value,sha=None:Queue.put(adapter,path,value,sha)
        self.assertTrue(bot.consume(self.queue,self.job['job_id']))
        self.assertEqual(len(conflicts),1)
        self.assertEqual(self.server.sendmail.call_count,3)
        self.assertEqual(list(self.queue.get(self.queue.path)[0]['receipts'].values()),['accepted']*3)

    def test_accepted_receipt_write_failure_keeps_ambiguous_lock_and_detail(self):
        original=self.queue.put
        def put(path,value,sha=None):
            if path==self.queue.path and 'accepted' in value.get('receipts',{}).values():
                raise RuntimeError('receipt persistence unavailable')
            return original(path,value,sha)
        self.queue.put=put
        with self.assertRaises(RuntimeError):bot.consume(self.queue,self.job['job_id'])
        state=self.queue.get(self.queue.path)[0]
        self.assertEqual(state['status'],'uncertain')
        self.assertIn('sending',state['receipts'].values())
        event=next(v for p,v in self.queue.files.items() if p.startswith('failures/'))
        self.assertEqual(event['stage'],'receipt_accepted')
        with self.assertRaisesRegex(RuntimeError,'잠금'):bot.consume(self.queue,self.job['job_id'])
        self.server.sendmail.assert_called_once()
        self.assertEqual(self.path.read_bytes(),self.remote_history)

    def test_cleanup_error_is_separate_and_never_replaces_original(self):
        original=self.queue.put
        def put(path,value,sha=None):
            if path==self.queue.path and value.get('status')=='uncertain':
                raise RuntimeError('cleanup unavailable')
            return original(path,value,sha)
        self.queue.put=put;self.server.sendmail.side_effect=ConnectionResetError('after DATA')
        with self.assertRaises(ConnectionResetError):bot.consume(self.queue,self.job['job_id'])
        event=next(v for p,v in self.queue.files.items() if p.startswith('failures/'))
        self.assertEqual(event['error']['error_type'],'ConnectionResetError')
        self.assertEqual(event['cleanup_error']['error_type'],'RuntimeError')
        self.assertEqual(self.queue.get(self.queue.path)[0]['status'],'sending')
        self.server.sendmail.assert_called_once()


class RecoveryEvidenceRegression(unittest.TestCase):
    setUp = ProductionRegression.setUp
    rehash = ProductionRegression.rehash
    reload_queue = ProductionRegression.reload_queue

    def test_expired_uncertain_collect_keeps_lock_and_records_exact_blocker(self):
        self.job.update(status='uncertain',expires_at=(now()-timedelta(hours=1)).isoformat(),
                        receipts={'recipient':'planned'})
        self.reload_queue()
        self.queue.files['index.json']={'bot_id':bot.BOT_ID,'jobs':[self.job['job_id']]}
        with patch.object(common,'collect') as collect,self.assertRaisesRegex(RuntimeError,'미종결'):
            bot.collect(self.queue)
        collect.assert_not_called();self.smtp.assert_not_called()
        self.assertEqual(self.queue.get(self.queue.path)[0]['status'],'uncertain')
        e=next(v for p,v in self.queue.files.items() if p.startswith('failures/'))
        self.assertEqual((e['operation'],e['stage']),('collect','outstanding'))
        self.assertEqual(e['blocking_job']['job_id'],self.job['job_id'])
        self.assertEqual(e['blocking_job']['status'],'uncertain')
        self.assertIn('미종결',e['error']['message']);self.assertTrue(e['stack'])
        self.assertNotIn('input',e)

    def test_collection_source_failure_is_recorded_without_an_empty_success(self):
        with patch.object(bot,'outstanding'),patch.object(common,'collect',side_effect=ValueError('source fetch failed')):
            with self.assertRaisesRegex(ValueError,'source fetch failed'):bot.collect(self.queue)
        e=next(v for p,v in self.queue.files.items() if p.startswith('failures/'))
        self.assertEqual((e['operation'],e['stage']),('collect','source_collection'))
        self.smtp.assert_not_called()

    def test_message_ids_are_persisted_before_smtp_and_match_exact_payload(self):
        from email import message_from_string
        mids=[]
        def send(sender,targets,payload):
            key=__import__('hashlib').sha256(targets[0].encode()).hexdigest()
            row=self.queue.get(self.queue.path)[0]
            self.assertEqual(row['receipts'][key],'sending')
            mid=message_from_string(payload)['Message-ID'];mids.append(mid)
            self.assertEqual(row['delivery_evidence'][key]['message_id'],mid)
            self.assertEqual(row['delivery_evidence'][key]['submission'],'may_have_started')
            return {}
        self.server.sendmail.side_effect=send
        bot.consume(self.queue,self.job['job_id'])
        row=self.queue.get(self.queue.path)[0]
        self.assertEqual(len(set(mids)),3)
        self.assertTrue(all(x['submission']=='accepted' for x in row['delivery_evidence'].values()))

    def test_smtp_returned_accepted_is_preserved_when_receipt_put_fails(self):
        original=self.queue.put
        def put(path,value,sha=None):
            if path==self.queue.path and 'accepted' in value.get('receipts',{}).values():
                raise RuntimeError('receipt persist failed')
            return original(path,value,sha)
        self.queue.put=put
        with self.assertRaisesRegex(RuntimeError,'receipt persist failed'):bot.consume(self.queue,self.job['job_id'])
        e=next(v for p,v in self.queue.files.items() if p.startswith('failures/'))
        observed=list(e['smtp_observations'].values())
        self.assertEqual(len(observed),1);self.assertEqual(observed[0]['submission'],'accepted')
        self.assertTrue(observed[0]['message_id'])
        self.assertEqual(self.queue.get(self.queue.path)[0]['status'],'uncertain')
        with self.assertRaisesRegex(RuntimeError,'잠금'):bot.consume(self.queue,self.job['job_id'])
        self.server.sendmail.assert_called_once()

    def test_history_failure_keeps_accepted_receipts_and_never_resends(self):
        with patch.object(bot,'write_history',side_effect=OSError('disk unavailable')):
            with self.assertRaises(OSError):bot.consume(self.queue,self.job['job_id'])
        row=self.queue.get(self.queue.path)[0]
        self.assertEqual(row['status'],'delivery_complete')
        self.assertEqual(list(row['receipts'].values()),['accepted']*3)
        e=next(v for p,v in self.queue.files.items() if p.startswith('failures/'))
        self.assertEqual(e['stage'],'history_write')
        self.assertEqual(len(e['smtp_observations']),3)
        with self.assertRaisesRegex(RuntimeError,'잠금'):bot.consume(self.queue,self.job['job_id'])
        self.assertEqual(self.server.sendmail.call_count,3)

    def test_ack_failure_is_recorded_without_downgrading_delivery(self):
        bot.consume(self.queue,self.job['job_id'])
        with self.assertRaisesRegex(RuntimeError,'main 처리 이력 불일치'):bot.ack(self.queue,self.job['job_id'])
        e=next(v for p,v in self.queue.files.items() if p.startswith('failures/'))
        self.assertEqual((e['operation'],e['stage']),('ack','history_ack'))
        self.assertEqual(self.queue.get(self.queue.path)[0]['status'],'delivery_complete')
        self.assertEqual(self.server.sendmail.call_count,3)

    def test_refusal_is_not_mislabeled_as_accepted_or_retried(self):
        self.server.sendmail.side_effect=smtplib.SMTPRecipientsRefused({'hidden@example.invalid':(550,b'blocked')})
        with self.assertRaisesRegex(RuntimeError,'SMTP 거부'):bot.consume(self.queue,self.job['job_id'])
        e=next(v for p,v in self.queue.files.items() if p.startswith('failures/'))
        o=next(iter(e['smtp_observations'].values()))
        self.assertEqual((o['submission'],o['smtp_codes']),('rejected',[550]))
        self.assertNotIn('hidden@example.invalid',json.dumps(e))
        self.server.sendmail.assert_called_once()

    def test_expired_pending_never_reaches_smtp(self):
        self.job['expires_at']=(now()-timedelta(seconds=1)).isoformat();self.reload_queue()
        with self.assertRaises(ValueError):bot.consume(self.queue,self.job['job_id'])
        self.smtp.assert_not_called()
        e=next(v for p,v in self.queue.files.items() if p.startswith('failures/'))
        self.assertEqual(e['stage'],'preflight_or_render')






class ExecutiveNoticeRegression(unittest.TestCase):
    rehash = ProductionRegression.rehash
    reload_queue = ProductionRegression.reload_queue
    seed = {'enabled': True, 'date': '12/28', 'category': '탐지 범위',
            'summary': '투자·증권 공개 카페 12곳 추가 및 앱 리뷰 수집 연동', 'consumed': False}

    def setUp(self):
        ProductionRegression.setUp(self)
        self.notice_path.write_text(json.dumps(self.seed, ensure_ascii=False))
        self.output = Path(self.tmp) / 'outputs'
        self.stack.enter_context(patch.dict(os.environ, {'GITHUB_OUTPUT': str(self.output)}))
        self.receipt = bot.notice.receipt_path(self.seed)

    def bodies(self):
        return {c.args[1][0]: bot.message_from_string(c.args[2]).get_payload(0)
                .get_payload(decode=True).decode() for c in self.server.sendmail.call_args_list}

    def assert_omitted(self):
        self.assertTrue(self.bodies())
        for body in self.bodies().values():
            self.assertNotIn('시스템 업데이트', body)
        self.assertFalse(self.output.exists())
        self.assertNotIn(self.receipt, self.queue.files)
        self.assertNotIn('executive_update', self.queue.files[self.queue.path])

    def test_fixed_banner_and_escape(self):
        import html
        notice = bot.notice
        with patch.object(html, 'escape', wraps=html.escape) as escape:
            row = notice.banner(self.seed)
        self.assertEqual(escape.call_args_list, [call(self.seed['summary']), call('12/28')])
        for style in ('background:#F3F6FB', 'border-left:4px solid #2563EB', 'border-radius:6px',
                      'padding:11px 14px', 'margin-bottom:16px', 'color:#1E293B', 'color:#64748B',
                      '<strong style="color:#1D4ED8;">시스템 업데이트</strong>'):
            self.assertIn(style, row)
        self.assertIn(self.seed['summary'], row)
        self.assertIn('(12/28)', row)
        self.assertNotIn(self.seed['category'], row)
        for category in ('탐지 범위', '탐지 정확도', '알림 체계', '운영 안정성', '수집 채널'):
            self.assertEqual(notice.banner(dict(self.seed, category=category)), row)
        for summary in ('가', '가'*45, '  6곳 → 18곳  ', '알림·탐지, 확대 (12/28).', '1401곳'):
            self.assertIn(summary.strip(), notice.banner(dict(self.seed, summary=summary)))

    def test_reject_internal_terms_symbols_and_line_breaks(self):
        terms = ('PR API CI HTTP CORS SMTP JSON GitHub Codex gw/v4 likeusstock '
                 '401 403 404 429 500 502 503 크롤링 정규식 파싱 배포 머지 브랜치 커밋 워크플로 '
                 '스크립트 로그 디버깅 예외 쿠키 세션 캐시 인덱스 서버 클라우드 파이프라인 엔드포인트 '
                 '응답코드 타임아웃 리팩터링 테스트 유닛 헤더 프리플라이트 재로그인 코드 버그 패치 '
                 '수정사항 오류코드 상태코드 쿼리 토큰 스토리지 백엔드 프론트').split()
        for token in terms + list('#_`{}<>😃&') + ['://', '\n', '\r', '\t', '\u200b']:
            with self.subTest(token=token):
                self.assertEqual(bot.notice.banner(dict(self.seed, summary='탐지 '+token+' 확대')), '')
        for summary in ('', '  ', '가'*46, '탐지\n', '\t탐지', '탐지\r', '오류(403)'):
            self.assertEqual(bot.notice.banner(dict(self.seed, summary=summary)), '')

    def test_exact_schema(self):
        for key in self.seed:
            partial = self.seed.copy()
            del partial[key]
            self.assertEqual(bot.notice.banner(partial), '')
        for change in ({'style': '변경'}, {'enabled': 1}, {'consumed': 0}, {'enabled': False},
                       {'consumed': True}, {'category': '기타'}, {'category': []}, {'date': 1228},
                       {'date': '1/28'}, {'date': '12/28\n'}, {'summary': None}):
            self.assertEqual(bot.notice.banner({**self.seed, **change}), '')

    def test_missing_invalid_or_failed_render_still_delivers(self):
        for data in (None, '{', '[]', '{"enabled":false,' + json.dumps(self.seed)[1:],
                     json.dumps(dict(self.seed, summary='API')), json.dumps(self.seed)):
            with self.subTest(data=data):
                self.path.write_text('{}\n')
                self.reload_queue()
                self.server.sendmail.reset_mock()
                if data is None:
                    self.notice_path.unlink()
                else:
                    self.notice_path.write_text(data)
                with patch.object(bot.notice, 'banner', side_effect=RuntimeError('render failed')) as render:
                    self.assertTrue(bot.consume(self.queue, self.job['job_id']))
                self.assertEqual(render.called, data == json.dumps(self.seed))
                self.assertEqual(self.server.sendmail.call_count, 3)
                self.assertIn('주문 오류 불편', self.bodies()['ops@example.invalid'])
                self.assert_omitted()

    def test_owner_only_and_status_rounds_leave_seed_pending(self):
        for verdict, score in (('negative', 1), ('non_negative', 0), ('needs_review', None)):
            with self.subTest(verdict=verdict):
                self.path.write_text('{}\n')
                self.server.sendmail.reset_mock()
                post = self.result['posts'][0]
                post.update(verdict=verdict, score=score)
                if verdict != 'negative':
                    post.update(category='neutral_other', urgency='watch')
                    self.result['groups'] = []
                if verdict == 'needs_review':
                    post.update(category='unresolved', evidence_quotes=[])
                    self.job['input']['items'][0]['body_status'] = 'missing'
                self.rehash()
                self.reload_queue()
                self.assertTrue(bot.consume(self.queue, self.job['job_id']))
                bot.repair_auxiliary(self.queue, self.job['job_id'])
                self.assertEqual(list(self.bodies()), [bot.ERROR_EMAIL])
                self.assert_omitted()
        self.assertEqual(json.loads(self.notice_path.read_text()), self.seed)

    def test_all_accepted_once_then_skip_even_with_stale_checkout(self):
        import base64
        import subprocess
        job_id = self.job['job_id']
        blob = subprocess.check_output(['git', 'hash-object', str(self.notice_path)], text=True).strip()
        def accepting(*args):
            self.assertFalse(self.output.exists())
            self.assertNotIn(self.receipt, self.queue.files)
            return {}
        self.server.sendmail.side_effect = accepting
        self.assertTrue(bot.consume(self.queue, job_id))
        self.server.sendmail.side_effect = None
        outputs = dict(row.split('=', 1) for row in self.output.read_text().splitlines())
        self.assertEqual(outputs['notice_sha'], blob)
        consumed = dict(self.seed, consumed=True)
        self.assertEqual(json.loads(base64.b64decode(outputs['notice_content'])), consumed)
        bodies = self.bodies()
        self.assertNotIn('시스템 업데이트', bodies[bot.OWNER_EMAIL])
        for address in ('ops@example.invalid', 'cc@example.invalid'):
            body = bodies[address]
            self.assertEqual(body.count('시스템 업데이트'), 1)
            self.assertLess(body.index('시스템 업데이트'), body.index('AI 부정여론 탐지'))
            self.assertIn('최진후 차장', body)
        self.remote_history = self.path.read_bytes()
        bot.ack(self.queue, job_id)
        self.notice_path.write_text(json.dumps(consumed))
        bot.repair_pending(self.queue, job_id)
        self.assertEqual(self.queue.files[self.receipt], consumed)
        self.assertEqual(self.queue.files['previews/'+job_id+'.json']['executive_html'],
                         bodies['ops@example.invalid'])
        self.assertEqual(self.queue.files[self.queue.path]['auxiliary_pending'], {})
        self.assertTrue(self.queue.files[self.queue.path]['history_ack'])
        # Next independent round uses different input and the original checkout.
        self.notice_path.write_text(json.dumps(self.seed))
        self.output.unlink()
        self.server.sendmail.reset_mock()
        self.job['job_id'] = self.result['job_id'] = 'negative-next'
        self.job['input']['seen_hash'] = common.seen_snapshot()[1]
        self.job['input']['items'][0]['post_id'] = self.result['posts'][0]['post_id'] = 'blog:offline1'
        self.result['groups'][0].update(member_post_ids=['blog:offline1'], representative_post_id='blog:offline1')
        self.queue.path = 'jobs/negative-next.json'
        self.rehash()
        self.reload_queue()
        self.assertTrue(bot.consume(self.queue, 'negative-next'))
        self.assertEqual(self.server.sendmail.call_count, 3)
        self.assertNotIn('시스템 업데이트', self.bodies()['ops@example.invalid'])
        self.assertFalse(self.output.exists())

    def test_partial_refusal_does_not_consume(self):
        self.server.sendmail.side_effect = [{}, {}, smtplib.SMTPRecipientsRefused(
            {'cc@example.invalid': (550, b'no')})]
        with self.assertRaisesRegex(RuntimeError, 'SMTP 거부'):
            bot.consume(self.queue, self.job['job_id'])
        bot.repair_auxiliary(self.queue, self.job['job_id'])
        self.assertEqual(self.queue.files[self.queue.path]['status'], 'uncertain')
        self.assertFalse(self.output.exists())
        self.assertNotIn(self.receipt, self.queue.files)

    def test_unknown_notice_receipt_skips_only_banner(self):
        get = self.queue.get
        def read(path):
            if path == self.receipt:
                raise TimeoutError('optional receipt unavailable')
            return get(path)
        with patch.object(self.queue, 'get', side_effect=read):
            self.assertTrue(bot.consume(self.queue, self.job['job_id']))
        self.assert_omitted()
        self.assertEqual(self.server.sendmail.call_count, 3)

    def test_workflow_sync_is_optional_and_uses_only_the_sent_blob(self):
        import yaml
        workflow = yaml.safe_load(Path('.github/workflows/negative_subscription_consume.yml').read_text())
        steps = workflow['jobs']['consume']['steps']
        sync = next(s for s in steps if 'executive_update_notice.json' in s.get('run', ''))
        ack = next(s for s in steps if 'negative_subscription.py ack ' in s.get('run', ''))
        self.assertGreater(steps.index(sync), steps.index(ack))
        self.assertTrue(sync['continue-on-error'])
        self.assertEqual(sync['timeout-minutes'], 1)
        self.assertIn("steps.consume.outputs.notice_sha != ''", sync['if'])
        self.assertIn("steps.consume.outputs.notice_content != ''", sync['if'])
        self.assertIn('-f sha="$NOTICE_SHA"', sync['run'])
        self.assertNotIn('GMAIL_APP_PW', sync['env'])

    def test_output_failure_preserves_history_ack_and_notice_receipt(self):
        with patch.object(bot.notice, 'publish_consumption', side_effect=OSError('output failed')):
            self.assertTrue(bot.consume(self.queue, self.job['job_id']))
        self.remote_history = self.path.read_bytes()
        bot.ack(self.queue, self.job['job_id'])
        bot.repair_pending(self.queue, self.job['job_id'])
        self.assertTrue(self.queue.files[self.receipt]['consumed'])
        self.assertTrue(self.queue.files[self.queue.path]['history_ack'])
        self.assertEqual(self.server.sendmail.call_count, 3)


if __name__=='__main__':unittest.main()
