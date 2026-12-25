"""Fault injection with fake cookies/SMTP/queue/browser. No network or real credentials."""
import copy
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import cookie_auth as auth
import refresh_cookies as renewal

URLS = ['https://cafe.naver.com/f-e/cafes/100/articles/101',
        'https://cafe.naver.com/f-e/cafes/200/articles/201']
STATE = {'cookies': [{'name': name, 'value': 'FAKE-' + name, 'domain': '.naver.com',
                     'path': '/', 'expires': -1} for name in auth.CORE], 'origins': []}


class FakeQueue:
    def __init__(self, value=None):
        self.value = copy.deepcopy(value)
        self.sha = 'initial' if value else None
        self.writes = 0

    def get(self, path):
        return copy.deepcopy(self.value), self.sha

    def put(self, path, value, sha):
        if sha != self.sha:
            raise RuntimeError('SHA conflict')
        self.value, self.sha = copy.deepcopy(value), 'next-' + str(self.writes)
        self.writes += 1


class CookieTests(unittest.TestCase):
    def test_validated_state_is_captured_before_context_close_and_never_in_diagnostics(self):
        browser, captured, checks = MagicMock(), {}, {}
        updated = copy.deepcopy(STATE)
        updated['cookies'][0]['value'] = 'FAKE-ROTATED-SECRET'
        context = browser.new_context.return_value
        context.storage_state.return_value = updated
        context.close.side_effect = lambda: self.assertTrue(captured or not context.storage_state.called)
        with patch.object(auth, 'page_status', side_effect=['auth_required','member_required','body','body']):
            self.assertEqual(auth.access_status(browser, STATE, URLS, checks, captured), 'healthy')
        self.assertEqual(captured, updated)
        context.storage_state.assert_called_once()
        self.assertNotIn('FAKE', json.dumps(checks))

    def test_failed_probe_cannot_export_stale_or_unverified_storage(self):
        for result in ['unknown', 'permission_denied', 'human_required', 'auth_required']:
            browser, captured = MagicMock(), {'stale': 'FAKE'}
            with patch.object(auth, 'page_status', side_effect=['auth_required','member_required',result,result]):
                self.assertNotEqual(auth.access_status(browser, STATE, URLS, refreshed_state=captured), 'healthy')
            self.assertEqual(captured, {})
            browser.new_context.return_value.storage_state.assert_not_called()

    def test_invalid_captured_state_does_not_authorize_session_save(self):
        browser, captured = MagicMock(), {}
        browser.new_context.return_value.storage_state.return_value = {'cookies': []}
        with patch.object(auth, 'page_status', side_effect=['auth_required','member_required','body','body']):
            self.assertEqual(auth.access_status(browser, STATE, URLS, refreshed_state=captured), 'unknown')
        self.assertEqual(captured, {})

    def test_login_timeout_diagnostic_cannot_leak_exception_message(self):
        browser, checks = MagicMock(), {}
        page = browser.new_context.return_value.new_page.return_value
        page.inner_text.return_value = ''
        page.click.side_effect = TimeoutError('FAKE_PASSWORD_COOKIE_PAGE_CONTENT')
        with patch.dict(os.environ, NAVER_ID='FAKE', NAVER_PW='FAKE'):
            with self.assertRaisesRegex(renewal.RenewalError, '^login_submit_unknown$'):
                renewal.login_once(browser, checks=checks)
        self.assertEqual(checks, {'login_error_type': 'timeout'})

    def test_login_failure_reports_only_fixed_phase_and_closes_context(self):
        stages = [('new_context', 'login_context_unknown'),
                  ('goto', 'login_navigation_unknown'), ('fill', 'login_form_unknown'),
                  ('click', 'login_submit_unknown'), ('wait_for_function', 'login_result_unknown'),
                  ('storage_state', 'login_storage_unknown')]
        for operation, expected in stages:
            browser, context, page = MagicMock(), MagicMock(), MagicMock()
            browser.new_context.return_value = context
            context.new_page.return_value = page
            page.inner_text.return_value = ''
            page.url = 'https://www.naver.com/'
            page.wait_for_function.return_value.json_value.return_value = 'redirected'
            context.storage_state.return_value = STATE
            error = RuntimeError('FAKE_PASSWORD_COOKIE_PAGE_CONTENT')
            if operation == 'new_context':
                browser.new_context.side_effect = error
            elif operation == 'storage_state':
                context.storage_state.side_effect = error
            else:
                getattr(page, operation).side_effect = error
            with self.subTest(operation=operation), patch.dict(os.environ, NAVER_ID='FAKE', NAVER_PW='FAKE'):
                with self.assertRaises(renewal.RenewalError) as raised:
                    renewal.login_once(browser)
                self.assertEqual(str(raised.exception), expected)
                if operation != 'new_context':
                    context.close.assert_called_once()

    def test_login_challenge_still_stops_before_credentials(self):
        browser, page = MagicMock(), MagicMock()
        browser.new_context.return_value.new_page.return_value = page
        page.inner_text.return_value = auth.CHALLENGES[0]
        with self.assertRaisesRegex(renewal.RenewalError, 'human_required'):
            renewal.login_once(browser)
        page.fill.assert_not_called()
        page.click.assert_not_called()

    def test_login_terminal_outcomes_are_distinct_and_sanitized(self):
        for outcome in ['human_required', 'credentials_rejected', 'login_form_rejected', 'redirected']:
            browser, checks = MagicMock(), {}
            page = browser.new_context.return_value.new_page.return_value
            page.inner_text.return_value = ''
            page.wait_for_function.return_value.json_value.return_value = outcome
            browser.new_context.return_value.storage_state.return_value = STATE
            with self.subTest(outcome=outcome), patch.dict(os.environ, NAVER_ID='FAKE', NAVER_PW='FAKE'):
                if outcome == 'redirected':
                    self.assertEqual(renewal.login_once(browser, checks), STATE)
                else:
                    with self.assertRaisesRegex(renewal.RenewalError, '^'+outcome+'$'):
                        renewal.login_once(browser, checks)
                    browser.new_context.return_value.storage_state.assert_not_called()
            self.assertEqual(checks, {'login_outcome': outcome})
            page.wait_for_timeout.assert_not_called()
            self.assertEqual(page.wait_for_function.call_args.kwargs['timeout'], 20000)
            browser.new_context.return_value.close.assert_called_once()

    def test_login_redirect_without_cookie_and_result_timeout_are_separate(self):
        for timeout in [False, True]:
            browser, checks = MagicMock(), {}
            page = browser.new_context.return_value.new_page.return_value
            page.inner_text.return_value = ''
            page.wait_for_function.return_value.json_value.return_value = 'redirected'
            browser.new_context.return_value.storage_state.return_value = {'cookies': []}
            if timeout:
                page.wait_for_function.side_effect = TimeoutError('SECRET-EXCEPTION-TEXT')
            with self.subTest(timeout=timeout), patch.dict(os.environ, NAVER_ID='FAKE', NAVER_PW='FAKE'):
                with self.assertRaisesRegex(renewal.RenewalError,
                        '^login_result_timeout$' if timeout else '^login_cookie_missing$'):
                    renewal.login_once(browser, checks)
            self.assertNotIn('SECRET', str(checks))

    def test_structural_scope_diagnostic_does_not_claim_cookie_delivery(self):
        for domain, path in [('nid.naver.com','/'),('.naver.com','/nidlogin'),('.naver.com','/')]:
            state, diagnostic = copy.deepcopy(STATE), {}
            for cookie in state['cookies']:
                cookie.update(domain=domain, path=path)
            self.assertEqual(auth.storage_status(state, diagnostic=diagnostic), 'present')
            expected = 'root' if domain == '.naver.com' and path == '/' else 'restricted'
            self.assertEqual(set(diagnostic['auth_cookie_scope'].values()), {expected})
            self.assertNotIn('FAKE', json.dumps(diagnostic))

    def test_key_service_failure_is_bounded_and_not_mislabeled_permission(self):
        with patch.dict(os.environ,{'ADMIN_GITHUB_TOKEN':'FAKE_SECRET','GITHUB_REPOSITORY':renewal.REPO}), \
             patch('requests.get',return_value=MagicMock(status_code=500)) as get, \
             patch.object(renewal.time,'sleep'):
            with self.assertRaises(renewal.RenewalError) as raised:
                renewal.secret_key()
            self.assertEqual(str(raised.exception),'secret_preflight_failed')
            self.assertEqual(raised.exception.http_status,500); self.assertEqual(get.call_count,3)

    def test_secret_access_denial_has_safe_http_code_and_no_retry(self):
        for code in [401,403,404]:
            response=MagicMock(status_code=code)
            with patch.dict(os.environ,{'ADMIN_GITHUB_TOKEN':'FAKE_SECRET','GITHUB_REPOSITORY':renewal.REPO}), \
                 patch('requests.get',return_value=response) as get:
                with self.assertRaises(renewal.RenewalError) as raised:
                    renewal.secret_key()
                self.assertEqual(raised.exception.http_status,code)
                self.assertNotIn('FAKE_SECRET',str(raised.exception))
                self.assertEqual(get.call_count,1)
                self.assertEqual(get.call_args.kwargs['timeout'],20)

    def test_transient_public_key_get_is_retried_without_login(self):
        ok=MagicMock(status_code=200)
        ok.json.return_value={'key':'FAKE_PUBLIC','key_id':'FAKE_ID'}
        with patch.dict(os.environ,{'ADMIN_GITHUB_TOKEN':'FAKE_SECRET','GITHUB_REPOSITORY':renewal.REPO}), \
             patch('requests.get',side_effect=[MagicMock(status_code=500),ok]) as get, \
             patch.object(renewal.time,'sleep'), patch.object(renewal,'login_once') as login:
            headers,key=renewal.secret_key()
            self.assertEqual(key['key_id'],'FAKE_ID'); self.assertEqual(get.call_count,2)
            login.assert_not_called()

    def setUp(self):
        self.network = patch.object(socket, 'create_connection', side_effect=AssertionError('network forbidden'))
        self.network.start()
        self.addCleanup(self.network.stop)

    def test_session_and_tracking_expiry(self):
        state = copy.deepcopy(STATE)
        state['cookies'].append({'name': 'nid_inf', 'value': 'FAKE', 'expires': 1})
        self.assertEqual(auth.storage_status(state, 100), 'present')

    def test_invalid_auth_cookie_variants(self):
        for mutation in [{'expires': 0}, {'expires': 99}, {'expires': float('nan')},
                         {'expires': True}, {'value': ''}, {'domain': 'naver.com.evil.example'}]:
            state = copy.deepcopy(STATE)
            state['cookies'][0].update(mutation)
            with self.subTest(mutation=mutation):
                self.assertEqual(auth.storage_status(state, 100), 'invalid')
        self.assertEqual(auth.storage_status({'cookies': []}), 'invalid')

    def test_storage_diagnostics_distinguish_expiry_and_missing_without_secret_values(self):
        cases = [(None, 'invalid', 'missing'), ({'cookies': []}, 'valid', 'missing')]
        for mutation, expected in [({'expires': 1}, 'expired'), ({'value': ''}, 'empty'),
                                   ({'domain': 'example.test'}, 'domain_mismatch'),
                                   ({'expires': True}, 'invalid_expiry')]:
            state = copy.deepcopy(STATE)
            next(c for c in state['cookies'] if c['name'] == 'NID_AUT').update(mutation)
            cases.append((state, 'valid', expected))
        for state, form, status in cases:
            checks = {}
            with self.subTest(form=form, status=status):
                self.assertEqual(auth.storage_status(state, 100, checks), 'invalid')
                self.assertEqual(checks['state_format'], form)
                self.assertEqual(checks['auth_cookies']['NID_AUT'], status)
                self.assertNotIn('FAKE', json.dumps(checks))
        checks = {}
        self.assertEqual(auth.storage_status(STATE, 100, checks), 'present')
        self.assertEqual(set(checks['auth_cookies'].values()), {'present'})

    def test_invalid_storage_diagnostic_keeps_authenticated_access_and_login_unattempted(self):
        browser, checks = MagicMock(), {}
        state = copy.deepcopy(STATE)
        next(c for c in state['cookies'] if c['name'] == 'NID_SES')['expires'] = 1
        with patch.object(auth, 'page_status', side_effect=['auth_required', 'auth_required']):
            self.assertEqual(auth.access_status(browser, state, URLS, checks), 'invalid')
        self.assertEqual(checks['storage']['auth_cookies']['NID_SES'], 'expired')
        self.assertEqual(browser.new_context.call_count, 1)
        self.assertNotIn('authenticated', checks)

    def test_url_allowlist(self):
        self.assertEqual(auth.probe_urls(json.dumps(URLS)), URLS)
        for value in [URLS[:1], [URLS[0], URLS[0]], [URLS[0], 'https://evil.test/1'],
                      [URLS[0], URLS[1]+'?art=secret'], [URLS[0], 1]]:
            self.assertEqual(auth.probe_urls(json.dumps(value)), [])

    def test_blank_masked_and_punctuation_not_readable(self):
        for text in ['\u200b'*100, '!!!'*100, '[외부주소]'*100, 'https://example.test/'*100]:
            self.assertFalse(auth.readable(text))

    def test_protected_cookie_validation_outcomes(self):
        scenarios = [(['auth_required','member_required','body','body'], 'healthy'),
                     (['auth_required','member_required','auth_required','auth_required'], 'invalid'),
                     (['auth_required','member_required','body','permission_denied'], 'permission_denied'),
                     (['auth_required','member_required','human_required','auth_required'], 'human_required'),
                     (['auth_required','member_required','unknown','unknown'], 'unknown')]
        for values, expected in scenarios:
            browser = MagicMock()
            with self.subTest(expected=expected), patch.object(auth, 'page_status', side_effect=values):
                self.assertEqual(auth.access_status(browser, STATE, URLS), expected)
                self.assertEqual(browser.new_context.call_count, 2)
                self.assertEqual(browser.new_context.return_value.close.call_count, 2)

    def test_public_or_unknown_probe_never_authenticates(self):
        for values in [['body','auth_required'], ['unknown','auth_required'], ['permission_denied','auth_required']]:
            browser = MagicMock()
            with patch.object(auth, 'page_status', side_effect=values):
                self.assertEqual(auth.access_status(browser, STATE, URLS), 'probe_unconfirmed')
                self.assertEqual(browser.new_context.call_count, 1)

    def test_http_500_and_public_home_not_healthy(self):
        page = MagicMock()
        page.goto.return_value.status = 500
        self.assertEqual(auth.page_status(page, URLS[0]), 'unknown')
        page.goto.return_value.status = 200
        page.url = 'https://www.naver.com/'
        page.frames = []
        self.assertEqual(auth.page_status(page, URLS[0]), 'unknown')

    def test_unknown_does_not_remove_existing_cookie_or_claim_verified(self):
        self.assertEqual(auth.collector_auth(STATE, {'status': 'not_configured'}), (True,'not_configured',False))
        self.assertEqual(auth.collector_auth(STATE, {'status': 'healthy'}), (True,'healthy',True))
        self.assertFalse(auth.collector_auth(STATE, {'status': 'cooldown','access_status':'invalid'})[0])

    def test_durable_cooldown_survives_failed_or_cancelled_attempt(self):
        queue = FakeQueue()
        instant = datetime(2026,10,15,tzinfo=timezone.utc)
        self.assertTrue(renewal.reserve_attempt(queue, instant, 'attempt-1'))
        self.assertFalse(renewal.reserve_attempt(queue, instant+timedelta(hours=23), 'attempt-2'))
        self.assertEqual(queue.writes, 1)
        self.assertTrue(renewal.reserve_attempt(queue, instant+timedelta(hours=24), 'attempt-3'))

    def test_cooldown_control_missing_timezone_fails_closed(self):
        queue = FakeQueue({'last_attempt_at': '2026-10-15T00:00:00'})
        self.assertFalse(renewal.reserve_attempt(queue, datetime.now(timezone.utc), 'attempt'))
        self.assertEqual(queue.writes, 0)

    def test_sha_conflict_or_unconfirmed_reservation_prevents_login(self):
        queue = FakeQueue()
        with patch.object(queue, 'put', side_effect=RuntimeError('conflict')):
            with self.assertRaises(RuntimeError):
                renewal.reserve_attempt(queue, datetime.now(timezone.utc), 'attempt')
        with patch.object(queue, 'get', side_effect=[(None,None),(None,None)]):
            with self.assertRaises(renewal.RenewalError):
                renewal.reserve_attempt(queue, datetime.now(timezone.utc), 'attempt')


class RunTests(unittest.TestCase):
    def test_server_rotated_session_is_revalidated_saved_once_without_password_login(self):
        updated = copy.deepcopy(STATE)
        updated['cookies'][0]['value'] = 'FAKE-ROTATED-SECRET'
        calls = []
        def access(browser, state, urls, checks=None, refreshed_state=None):
            calls.append(copy.deepcopy(state))
            if refreshed_state is not None:
                refreshed_state.update(updated)
            return 'healthy'
        with patch.object(renewal, 'access_status', side_effect=access), \
             patch.object(renewal, 'live_queue', return_value=FakeQueue()), \
             patch.object(renewal, 'secret_key', return_value='FAKE'), \
             patch.object(renewal, 'store_secret') as secret, patch.object(renewal, 'login_once') as login, \
             patch.object(renewal, 'reserve_attempt') as reserve, patch.object(renewal, 'owner_notice') as smtp:
            self.assertEqual(renewal.run('auto'), 0)
            self.assertEqual(calls, [STATE, updated])
            secret.assert_called_once_with(updated, 'FAKE')
            login.assert_not_called(); reserve.assert_not_called(); smtp.assert_not_called()
        self.assertEqual(renewal.load_storage(), updated)
        self.assertEqual(Path('naver_cookies.json').stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.reporter.call_args.kwargs['renewal_action'], 'session_updated')
        self.assertNotIn('FAKE', str(self.reporter.call_args))

    def test_tracking_only_changes_or_cookie_order_do_not_write_secrets(self):
        for extra in [False, True]:
            updated = copy.deepcopy(STATE)
            updated['cookies'].reverse()
            if extra:
                updated['cookies'].append({'name':'tracking', 'value':'FAKE', 'domain':'.naver.com'})
            def access(browser, state, urls, checks=None, refreshed_state=None):
                refreshed_state.update(updated)
                return 'healthy'
            with patch.object(renewal, 'access_status', side_effect=access), \
                 patch.object(renewal, 'live_queue') as queue, patch.object(renewal, 'store_secret') as secret:
                self.assertEqual(renewal.run('auto'), 0)
                queue.assert_not_called(); secret.assert_not_called()

    def test_session_candidate_failure_preserves_cookie_and_never_attempts_login(self):
        updated = copy.deepcopy(STATE)
        updated['cookies'][0]['expires'] = 4_000_000_000
        for outcome in ['unknown','permission_denied','human_required','key_failed','storage_uncertain']:
            before = Path('naver_cookies.json').read_bytes()
            def access(browser, state, urls, checks=None, refreshed_state=None):
                if refreshed_state is not None:
                    refreshed_state.update(updated)
                    return 'healthy'
                return 'healthy' if outcome in {'key_failed','storage_uncertain'} else outcome
            with self.subTest(outcome=outcome), \
                 patch.object(renewal, 'access_status', side_effect=access), \
                 patch.object(renewal, 'live_queue', return_value=FakeQueue()), \
                 patch.object(renewal, 'secret_key', side_effect=renewal.RenewalError('secret_permission_failed')
                              if outcome == 'key_failed' else None), \
                 patch.object(renewal, 'store_secret', side_effect=renewal.RenewalError('storage_uncertain')
                              if outcome == 'storage_uncertain' else None) as secret, \
                 patch.object(renewal, 'login_once') as login, patch.object(renewal, 'owner_notice'):
                self.assertEqual(renewal.run('auto'), 2)
                self.assertEqual(secret.call_count, 1 if outcome == 'storage_uncertain' else 0)
                self.assertEqual(Path('naver_cookies.json').read_bytes(), before)
                login.assert_not_called()
                self.assertFalse(self.reporter.call_args.kwargs['secret_updated'])

    def test_check_mode_never_captures_or_saves_server_updates(self):
        def access(browser, state, urls, checks=None, refreshed_state=None, *, compare_unknown=False):
            self.assertTrue(compare_unknown)
            self.assertIsNone(refreshed_state)
            return 'healthy'
        with patch.object(renewal, 'access_status', side_effect=access), \
             patch.object(renewal, 'live_queue') as queue, patch.object(renewal, 'write_storage') as local:
            self.assertEqual(renewal.run('check'), 0)
            queue.assert_not_called(); local.assert_not_called()

    def test_access_diagnostic_cannot_login_store_or_notify_even_with_valid_key(self):
        for error in [None,renewal.RenewalError('secret_permission_failed',403)]:
            with patch.object(renewal,'secret_key',side_effect=error), \
                 patch.object(renewal,'load_storage') as storage, \
                 patch.object(renewal,'login_once') as login, patch.object(renewal,'store_secret') as secret, \
                 patch.object(renewal,'owner_notice') as smtp, patch.object(renewal,'live_queue') as queue:
                self.assertEqual(renewal.run('check_access'),2 if error else 0)
                storage.assert_not_called(); login.assert_not_called(); secret.assert_not_called()
                smtp.assert_not_called(); queue.assert_not_called()

    def setUp(self):
        self.previous = os.getcwd()
        self.directory = tempfile.TemporaryDirectory()
        os.chdir(self.directory.name)
        self.addCleanup(os.chdir, self.previous)
        self.addCleanup(self.directory.cleanup)
        Path('negative_subscription_config.json').write_text(json.dumps({'engine':'subscription'}))
        renewal.write_storage(STATE)
        self.env = patch.dict(os.environ, {'NAVER_COOKIE_PROBES_JSON':json.dumps(URLS),
            'NAVER_ID':'FAKE','NAVER_PW':'FAKE','GITHUB_REPOSITORY':renewal.REPO,'GITHUB_RUN_ID':'fake-run'}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.browser = patch('playwright.sync_api.sync_playwright')
        self.browser.start()
        self.addCleanup(self.browser.stop)
        self.report = patch.object(renewal, 'report')
        self.reporter = self.report.start()
        self.addCleanup(self.report.stop)
        self.net = patch.object(socket, 'create_connection', side_effect=AssertionError('network forbidden'))
        self.net.start()
        self.addCleanup(self.net.stop)

    def test_healthy_check_and_auto_login_secret_smtp_all_zero(self):
        for mode in ['check','auto','renew']:
            with patch.object(renewal,'access_status',return_value='healthy'), \
                 patch.object(renewal,'login_once') as login, patch.object(renewal,'store_secret') as secret, \
                 patch.object(renewal,'owner_notice') as smtp:
                self.assertEqual(renewal.run(mode), 0)
                login.assert_not_called(); secret.assert_not_called(); smtp.assert_not_called()

    def test_unknown_controls_with_both_authenticated_bodies_are_diagnostic_only(self):
        def probe(page, url, diagnostic):
            diagnostic.update(http_status=200, target_frame=True, final_host='cafe.naver.com',
                              article_network={'observer': 'active'})
            return 'unknown' if probe_mock.call_count <= 2 else 'body'

        with patch.object(auth, 'page_status', side_effect=probe) as probe_mock, \
             patch.object(renewal, 'login_once') as login, patch.object(renewal, 'live_queue') as queue, \
             patch.object(renewal, 'store_secret') as secret, patch.object(renewal, 'owner_notice') as smtp, \
             patch.object(renewal, 'write_storage') as local:
            self.assertEqual(renewal.run('check'), 2)
            self.assertEqual(self.reporter.call_args.args[0], 'probe_unconfirmed')
            checks = self.reporter.call_args.kwargs['probe_checks']
            self.assertEqual(checks['partial_authenticated'], {'1': 'body', '2': 'body'})
            self.assertNotIn('authenticated', checks)
            self.assertNotIn('FAKE', json.dumps(checks))
            for action in (login, queue, secret, smtp, local):
                action.assert_not_called()

    def test_preflight_403_blocks_cookie_use_then_next_clean_check_recovers(self):
        def denied(page, url, diagnostic):
            diagnostic.update(http_status=200, target_frame=True, article_http_statuses=[],
                              article_wait='timeout', article_network={
                                  'observer': 'active', 'preflight_observed': True, 'xhr_observed': True,
                                  'preflight_wire_statuses': [403], 'xhr_failure': 'preflight_missing_allow_origin'})
            return 'unknown'

        with patch.object(auth, 'page_status', side_effect=denied) as probe, \
             patch.object(renewal, 'login_once') as login, patch.object(renewal, 'live_queue') as queue, \
             patch.object(renewal, 'store_secret') as secret, patch.object(renewal, 'owner_notice') as smtp:
            self.assertEqual(renewal.run('check'), 2)
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(self.reporter.call_args.args[0], 'probe_unconfirmed')
            checks = self.reporter.call_args.kwargs['probe_checks']
            self.assertEqual(checks['block_reason'], 'article_preflight_403')
            self.assertFalse(checks['auth_cookie_issue'])
            self.assertNotIn('FAKE', json.dumps(checks))
            report = {'status': 'probe_unconfirmed', 'probe_checks': checks}
            self.assertEqual(auth.collector_auth(STATE, report), (False, 'probe_unconfirmed', False))
            probe.side_effect = ['auth_required', 'member_required', 'body', 'body']
            self.assertEqual(renewal.run('check'), 0)
            self.assertEqual(self.reporter.call_args.args[0], 'healthy')
            self.assertNotIn('block_reason', self.reporter.call_args.kwargs['probe_checks'])
            for action in (login, queue, secret, smtp):
                action.assert_not_called()

    def test_preflight_denial_overrides_login_text_in_either_context(self):
        for blocked_call in (1, 3):
            def wall(page, url, diagnostic):
                if probe.call_count == blocked_call:
                    diagnostic['article_network'] = {'observer': 'active', 'preflight_wire_statuses': [403],
                                                     'xhr_failure': 'preflight_missing_allow_origin'}
                return 'auth_required'
            with self.subTest(blocked_call=blocked_call), patch.object(auth, 'page_status', side_effect=wall) as probe, \
                 patch.object(renewal, 'login_once') as login, patch.object(renewal, 'live_queue') as queue:
                self.assertEqual(renewal.run('auto'), 2)
                self.assertEqual(probe.call_count, blocked_call + 1)
                self.assertEqual(self.reporter.call_args.args[0], 'probe_unconfirmed')
                login.assert_not_called()
                queue.assert_not_called()

    def test_timeout_alone_and_late_article_response_do_not_confirm_preflight_denial(self):
        network = {'observer': 'active', 'preflight_wire_statuses': [403],
                   'xhr_failure': 'preflight_missing_allow_origin'}
        for status, net in [([], {}), ([], {'observer':'active', 'preflight_wire_statuses':[403]}),
                            ([401], network), ([403], network)]:
            def probe(page, url, diagnostic):
                diagnostic.update(article_wait='timeout', article_network=net, article_http_statuses=status)
                return 'unknown'
            checks = {}
            with patch.object(auth, 'page_status', probe):
                self.assertEqual(auth.access_status(MagicMock(), STATE, URLS, checks), 'probe_unconfirmed')
                self.assertNotIn('block_reason', checks)

    def test_blocked_or_invalid_control_never_sends_extra_cookie_probe(self):
        for network, state, compare in [
                ({'preflight_wire_statuses': [403]}, STATE, True),
                ({'xhr_failure': 'preflight_missing_allow_origin'}, STATE, True),
                ({'xhr_wire_statuses': [429]}, STATE, True),
                ({'other_article_origin': True}, STATE, True),
                ({}, {}, True), ({}, STATE, False)]:
            def unknown(page, url, diagnostic):
                diagnostic.update(http_status=200, target_frame=True, final_host='cafe.naver.com',
                                  article_network={'observer': 'active', **network})
                return 'unknown'
            browser = MagicMock()
            with self.subTest(network=network, compare=compare), patch.object(auth, 'page_status', unknown):
                self.assertEqual(auth.access_status(browser, state, URLS, checks={}, compare_unknown=compare),
                                 'probe_unconfirmed')
                browser.new_context.assert_called_once_with()

    def test_partial_browser_error_does_not_hide_the_anonymous_verdict(self):
        browser, checks = MagicMock(), {}
        browser.new_context.side_effect = [MagicMock(), RuntimeError('PRIVATE')]
        with patch.object(auth, 'page_status', side_effect=['auth_required', 'body']):
            self.assertEqual(auth.access_status(browser, STATE, URLS, checks=checks, compare_unknown=True),
                             'probe_unconfirmed')
        self.assertEqual(checks['partial_error'], 'error')
        self.assertNotIn('PRIVATE', str(checks))

    def test_challenge_stops_partial_comparison(self):
        browser = MagicMock()
        with patch.object(auth, 'page_status', side_effect=['auth_required', 'human_required']):
            self.assertEqual(auth.access_status(browser, STATE, URLS, checks={}, compare_unknown=True),
                             'probe_unconfirmed')
            browser.new_context.assert_called_once_with()

    def test_check_invalid_cookie_does_not_login_or_write_private_state(self):
        with patch.object(renewal,'access_status',return_value='invalid'), \
             patch.object(renewal,'live_queue') as queue, patch.object(renewal,'login_once') as login:
            self.assertEqual(renewal.run('check'), 2)
            queue.assert_not_called(); login.assert_not_called()

    def test_unknown_permission_or_public_probe_never_logs_in(self):
        for status in ['unknown','permission_denied','human_required','probe_unconfirmed']:
            with patch.object(renewal,'access_status',return_value=status), \
                 patch.object(renewal,'login_once') as login, patch.object(renewal,'store_secret') as secret:
                self.assertEqual(renewal.run('auto'), 2)
                login.assert_not_called(); secret.assert_not_called()

    def successful_mocks(self):
        return [patch.object(renewal,'access_status',side_effect=['invalid','healthy']),
                patch.object(renewal,'live_queue',return_value=FakeQueue()),
                patch.object(renewal,'secret_key',return_value='FAKE'),
                patch.object(renewal,'login_once',return_value=STATE),
                patch.object(renewal,'store_secret'), patch.object(renewal,'owner_notice',return_value='failed')]

    def test_renewal_success_is_independent_of_notice_failure(self):
        from contextlib import ExitStack
        with ExitStack() as stack:
            mocks=[stack.enter_context(p) for p in self.successful_mocks()]
            self.assertEqual(renewal.run('auto'), 0)
            self.assertEqual(mocks[3].call_count, 1); self.assertEqual(mocks[4].call_count, 1)
            self.reporter.assert_called_with('renewed',login_attempted=True,secret_updated=True,notification='failed')
            self.assertEqual(Path('naver_cookies.json').stat().st_mode & 0o777, 0o600)

    def test_captcha_no_secret_write_and_cooldown_remains(self):
        queue = FakeQueue()
        with patch.object(renewal,'access_status',return_value='invalid'), \
             patch.object(renewal,'live_queue',return_value=queue), patch.object(renewal,'secret_key'), \
             patch.object(renewal,'login_once',side_effect=renewal.RenewalError('human_required')) as login, \
             patch.object(renewal,'store_secret') as secret, patch.object(renewal,'owner_notice'):
            self.assertEqual(renewal.run('renew'), 2)
            self.assertEqual(renewal.run('auto'), 2)
            self.assertEqual(login.call_count, 1); secret.assert_not_called()
            self.assertEqual(queue.writes, 1)

    def test_unverified_fresh_cookie_does_not_replace_old_cookie(self):
        before=Path('naver_cookies.json').read_bytes()
        with patch.object(renewal,'access_status',side_effect=['invalid','unknown']), \
             patch.object(renewal,'live_queue',return_value=FakeQueue()), patch.object(renewal,'secret_key'), \
             patch.object(renewal,'login_once',return_value=STATE), patch.object(renewal,'store_secret') as secret, \
             patch.object(renewal,'owner_notice'):
            self.assertEqual(renewal.run('renew'), 2)
            secret.assert_not_called(); self.assertEqual(before, Path('naver_cookies.json').read_bytes())

    def test_secret_permission_failure_stops_before_login(self):
        with patch.object(renewal,'access_status',return_value='invalid'), \
             patch.object(renewal,'live_queue',return_value=FakeQueue()), \
             patch.object(renewal,'secret_key',side_effect=renewal.RenewalError('secret_permission_failed')), \
             patch.object(renewal,'login_once') as login, patch.object(renewal,'owner_notice'):
            renewal.run('auto'); login.assert_not_called()

    def test_storage_timeout_never_retries_or_changes_local_cookie(self):
        from contextlib import ExitStack
        before=Path('naver_cookies.json').read_bytes()
        with ExitStack() as stack:
            mocks=[stack.enter_context(p) for p in self.successful_mocks()]
            mocks[4].side_effect=renewal.RenewalError('storage_uncertain')
            renewal.run('auto')
            self.assertEqual(mocks[3].call_count,1); self.assertEqual(mocks[4].call_count,1)
            self.assertEqual(before,Path('naver_cookies.json').read_bytes())
            self.assertEqual(self.reporter.call_args.args[0],'storage_uncertain')

    def test_engine_paused_and_dry_run_are_inert(self):
        for engine, dry in [('paused',''),('api',''),('subscription','1')]:
            Path('negative_subscription_config.json').write_text(json.dumps({'engine':engine}))
            with patch.dict(os.environ,{'DRY_RUN':dry}), patch.object(renewal,'access_status') as access, \
                 patch.object(renewal,'live_queue') as queue:
                self.assertEqual(renewal.run('auto'),0)
                access.assert_not_called(); queue.assert_not_called()


if __name__ == '__main__':
    unittest.main()
