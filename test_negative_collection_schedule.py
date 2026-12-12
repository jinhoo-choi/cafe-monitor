"""Offline checks: schedule boundaries and workflow side-effect gates."""
from contextlib import redirect_stdout
import errno
from http.client import IncompleteRead, RemoteDisconnected
import io
import json
from pathlib import Path
import socket
import ssl
import tempfile
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import yaml
import negative_collection_schedule as schedule


class CollectionScheduleTests(unittest.TestCase):
    def run_with_errors(self, errors, *, stamp='2026-12-12T13:00:28Z', mutate=None,
                        response=None, env_update=None, jitter_value=0):
        run = {'id': 48977217066, 'created_at': stamp, 'event': 'workflow_dispatch',
               'head_branch': 'main', 'path': schedule.WORKFLOW,
               'repository': {'full_name': schedule.REPOSITORY}}
        if mutate:
            run.update(mutate)
        opener = Mock(side_effect=[*errors, response or io.StringIO(json.dumps(run))])
        waits = []
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/'output'
            env = {'GITHUB_REPOSITORY': schedule.REPOSITORY, 'GITHUB_RUN_ID': '48977217066',
                   'GITHUB_TOKEN': 'offline-test-token', 'GITHUB_OUTPUT': str(output)}
            env.update(env_update or {})
            def sleep(delay):
                self.assertEqual(output.read_text(), 'allowed=false\n')
                waits.append(delay)
            log = io.StringIO()
            with redirect_stdout(log):
                code = schedule.main(env, opener, sleep=sleep,
                                     jitter=lambda a, b: jitter_value)
            outputs = output.read_text()
        self.assertNotIn('offline-test-token', log.getvalue())
        self.assertNotIn('private diagnostic', log.getvalue())
        for call in opener.call_args_list:
            request = call.args[0]
            self.assertEqual(request.get_method(), 'GET')
            self.assertEqual(request.full_url,
                             'https://api.github.com/repos/jinhoo-choi/cafe-monitor/actions/runs/48977217066')
            self.assertEqual(call.kwargs, {'timeout': 20})
        return code, outputs, log.getvalue(), opener, waits

    def test_transient_transport_failures_recover_using_the_same_get(self):
        for error in [TimeoutError('private diagnostic'), ConnectionResetError('private diagnostic'),
                      URLError(TimeoutError('private diagnostic')),
                      URLError(ConnectionResetError('private diagnostic')),
                      URLError(socket.gaierror(socket.EAI_AGAIN, 'private diagnostic')),
                      OSError(errno.ENETUNREACH, 'private diagnostic'),
                      IncompleteRead(b'private diagnostic', 30)]:
            with self.subTest(error=type(error).__name__):
                code, output, _, opener, waits = self.run_with_errors([error])
                self.assertEqual((code, output), (0, 'allowed=false\nallowed=true\n'))
                self.assertEqual(opener.call_count, 2)
                self.assertEqual(waits, [1])
                self.assertIs(opener.call_args_list[0].args[0], opener.call_args_list[1].args[0])

    def test_temporary_http_failures_recover(self):
        for status in [408, 429, 500, 502, 503, 504]:
            with self.subTest(status=status):
                code, output, _, opener, waits = self.run_with_errors([
                    HTTPError('https://api.github.com/private', status, 'private diagnostic', {}, None)])
                self.assertEqual((code, output), (0, 'allowed=false\nallowed=true\n'))
                self.assertEqual(opener.call_count, 2)
                self.assertEqual(waits, [1])

    def test_exhausted_retries_remain_blocked_and_do_not_sleep_after_final_attempt(self):
        code, output, log, opener, waits = self.run_with_errors([
            RemoteDisconnected('private diagnostic') for _ in range(3)], jitter_value=0.25)
        self.assertEqual((code, output), (1, 'allowed=false\n'))
        self.assertEqual(opener.call_count, 3)
        self.assertEqual(waits, [1.25, 2.25])
        events = [json.loads(line) for line in log.splitlines()]
        self.assertEqual([e['attempt'] for e in events[:-1]], [1, 2])
        self.assertEqual(events[-1], {'allowed': False, 'reason': 'schedule_check_failed',
                                     'error_type': 'RemoteDisconnected'})

    def test_third_attempt_can_recover_and_does_not_expand_schedule(self):
        for stamp, expected in [('2026-12-12T13:00:28Z', 'true'),
                                ('2026-12-12T09:00:28Z', 'false')]:
            with self.subTest(stamp=stamp):
                code, output, log, opener, waits = self.run_with_errors(
                    [RemoteDisconnected('private diagnostic'), TimeoutError('private diagnostic')],
                    stamp=stamp)
                self.assertEqual((code, output), (0, 'allowed=false\nallowed='+expected+'\n'))
                self.assertEqual(opener.call_count, 3)
                self.assertEqual(waits, [1, 2])
                self.assertEqual(json.loads(log.splitlines()[-1])['dispatch_created_at'],
                                 stamp.replace('Z', '+00:00'))

    def test_permanent_http_tls_dns_and_unknown_failures_are_not_retried(self):
        errors = [HTTPError('https://api.github.com/private', status, 'private diagnostic', {}, None)
                  for status in [400, 401, 403, 404, 422, 501]]
        errors += [ssl.SSLCertVerificationError('private diagnostic'),
                   URLError(ssl.SSLCertVerificationError('private diagnostic')),
                   URLError(socket.gaierror(socket.EAI_NONAME, 'private diagnostic')),
                   URLError('private diagnostic'), OSError('private diagnostic')]
        for error in errors:
            with self.subTest(error=type(error).__name__, code=getattr(error, 'code', None)):
                code, output, _, opener, waits = self.run_with_errors([error])
                self.assertEqual((code, output), (1, 'allowed=false\n'))
                self.assertEqual(opener.call_count, 1)
                self.assertEqual(waits, [])

    def test_invalid_response_after_transport_recovery_is_not_retried_or_approved(self):
        for mutation in [{'id': 1}, {'event': 'push'}, {'head_branch': 'other'},
                         {'path': '.github/workflows/other.yml'},
                         {'repository': {'full_name': 'other/repo'}},
                         {'created_at': 'not-a-date'}, {'created_at': '2026-12-12T22:00:28'}]:
            with self.subTest(mutation=mutation):
                code, output, _, opener, waits = self.run_with_errors(
                    [RemoteDisconnected('private diagnostic')], mutate=mutation)
                self.assertEqual((code, output), (1, 'allowed=false\n'))
                self.assertEqual(opener.call_count, 2)
                self.assertEqual(waits, [1])
        code, output, _, opener, waits = self.run_with_errors([], response=io.StringIO('not JSON'))
        self.assertEqual((code, output), (1, 'allowed=false\n'))
        self.assertEqual(opener.call_count, 1)
        self.assertEqual(waits, [])

    def test_local_identity_failure_never_makes_metadata_request(self):
        for env in [{'GITHUB_REPOSITORY': 'other/repo'}, {'GITHUB_RUN_ID': 'not-a-run'},
                    {'GITHUB_TOKEN': ''}]:
            with self.subTest(env=env):
                code, output, _, opener, waits = self.run_with_errors([], env_update=env)
                self.assertEqual((code, output), (1, 'allowed=false\n'))
                self.assertEqual(opener.call_count, 0)
                self.assertEqual(waits, [])

    def test_disconnect_during_response_read_closes_stream_and_retries(self):
        class InterruptedResponse(io.StringIO):
            def read(self, *args):
                raise RemoteDisconnected('private diagnostic')
        response = InterruptedResponse()
        code, output, _, opener, _ = self.run_with_errors([response])
        self.assertEqual((code, output), (0, 'allowed=false\nallowed=true\n'))
        self.assertTrue(response.closed)
        self.assertEqual(opener.call_count, 2)

    def test_disconnected_metadata_request_recovers_without_unblocking_early(self):
        run = {'id': 48977217066, 'created_at': '2026-12-12T13:00:28Z',
               'event': 'workflow_dispatch', 'head_branch': 'main',
               'path': schedule.WORKFLOW, 'repository': {'full_name': schedule.REPOSITORY}}
        opener = Mock(side_effect=[RemoteDisconnected('private diagnostic'),
                                   io.StringIO(json.dumps(run))])
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/'output'
            env = {'GITHUB_REPOSITORY': schedule.REPOSITORY, 'GITHUB_RUN_ID': '48977217066',
                   'GITHUB_TOKEN': 'offline-test-token', 'GITHUB_OUTPUT': str(output)}
            waits = []
            def sleep(delay):
                self.assertEqual(output.read_text(), 'allowed=false\n')
                waits.append(delay)
            log = io.StringIO()
            with redirect_stdout(log):
                code = schedule.main(env, opener, sleep=sleep, jitter=lambda a, b: 0.25)
            self.assertEqual(output.read_text(), 'allowed=false\nallowed=true\n')
        self.assertEqual(code, 0)
        self.assertEqual(opener.call_count, 2)
        self.assertEqual(waits, [1.25])
        self.assertNotIn('offline-test-token', log.getvalue())
        self.assertNotIn('private diagnostic', log.getvalue())

    def test_optional_work_is_bounded_after_required_publication_and_ack(self):
        monitor = yaml.safe_load(Path('.github/workflows/monitor.yml').read_text())
        steps = monitor['jobs']['monitor']['steps']
        probe = next(s for s in steps if s.get('id') == 'subscription_cookie_check')
        self.assertTrue(probe['continue-on-error'])
        self.assertEqual(probe['timeout-minutes'], 3)
        fallback = next(s for s in steps if s.get('if') == "steps.subscription_cookie_check.outcome == 'failure'")
        self.assertIn("Path('naver_cookies.json').unlink", fallback['run'])
        self.assertNotIn('secrets.', fallback['run'])
        collect = next(s for s in steps if s.get('run') == 'python negative_subscription.py collect')
        repair = next(s for s in steps if s.get('run') == 'python negative_subscription.py repair-aux')
        self.assertLess(steps.index(collect), steps.index(repair))
        self.assertTrue(repair['continue-on-error'])
        self.assertEqual(repair['timeout-minutes'], 2)
        self.assertIn("inputs.dry_run != true", repair['if'])
        consume = yaml.safe_load(Path('.github/workflows/negative_subscription_consume.yml').read_text())
        steps = consume['jobs']['consume']['steps']
        ack = next(s for s in steps if 'python negative_subscription.py ack ' in s.get('run',''))
        repair = next(s for s in steps if 'python negative_subscription.py repair-aux ' in s.get('run',''))
        self.assertLess(steps.index(ack), steps.index(repair))
        self.assertTrue(repair['continue-on-error'])
        self.assertEqual(repair['timeout-minutes'], 2)
        self.assertNotIn('GMAIL_APP_PW', repair['env'])

    def test_base_hours_after_temporary_window(self):
        for hour in range(24):
            with self.subTest(hour=hour):
                self.assertEqual(schedule.collection_slot(f'2026-11-14T{hour:02}:00:25+09:00')['allowed'],
                                 hour in {8, 15, 22})

    def test_temporary_window_expires_at_korean_midnight(self):
        self.assertFalse(schedule.collection_slot('2026-11-08T10:00:00+09:00')['allowed'])
        for day in [9, 10, 11]:
            for hour in [10, 12, 18]:
                with self.subTest(day=day, hour=hour):
                    self.assertTrue(schedule.collection_slot(f'2026-11-{day:02}T{hour}:00:00+09:00')['allowed'])
        for hour in [10, 12, 18]:
            self.assertFalse(schedule.collection_slot(f'2026-11-12T{hour}:00:00+09:00')['allowed'])
        self.assertEqual(schedule.collection_slot('2026-11-11T15:00:00Z')['schedule'], 'base_08_15_22')

    def test_real_missed_round_dispatches_are_blocked(self):
        for stamp in ['2026-11-14T01:00:25Z', '2026-11-14T03:00:26Z', '2026-11-14T09:00:25Z']:
            self.assertFalse(schedule.collection_slot(stamp)['allowed'])
        for stamp in ['2026-11-13T23:00:27Z', '2026-11-14T06:00:25Z', '2026-11-14T13:00:27Z']:
            self.assertTrue(schedule.collection_slot(stamp)['allowed'])

    def test_naive_and_invalid_times_fail_closed(self):
        for stamp in ['2026-11-14T08:00:00', 'not-a-date', '']:
            with self.subTest(stamp=stamp), self.assertRaises(ValueError):
                schedule.collection_slot(stamp)

    def run_main(self, stamp, mutate=None, fail=False):
        run = {'id': 43597560784, 'created_at': stamp, 'event': 'workflow_dispatch',
               'head_branch': 'main', 'path': schedule.WORKFLOW,
               'repository': {'full_name': schedule.REPOSITORY}}
        if mutate:
            mutate(run)
        requests = []
        def opener(request, timeout):
            requests.append(request)
            if fail:
                raise OSError('private diagnostic MUST NOT appear in logs')
            return io.StringIO(json.dumps(run))
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/'output'
            env = {'GITHUB_REPOSITORY': schedule.REPOSITORY, 'GITHUB_RUN_ID': '43597560784',
                   'GITHUB_TOKEN': 'offline-test-token', 'GITHUB_OUTPUT': str(output)}
            log = io.StringIO()
            with redirect_stdout(log):
                code = schedule.main(env, opener)
            outputs = dict(line.split('=', 1) for line in output.read_text().splitlines())
        self.assertNotIn('offline-test-token', log.getvalue())
        self.assertNotIn('private diagnostic', log.getvalue())
        return code, outputs, log.getvalue(), requests

    def test_queued_runner_uses_original_dispatch_time(self):
        # No runner wall-clock input: an08h dispatch remains the08h slot even if it starts later.
        code, output, _, requests = self.run_main('2026-11-14T23:00:26Z')
        self.assertEqual(code, 0)
        self.assertEqual(output['allowed'], 'true')
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].get_method(), 'GET')

    def test_outside_dispatch_skips_successfully(self):
        code, output, log, _ = self.run_main('2026-11-14T09:00:25Z')
        self.assertEqual(code, 0)
        self.assertEqual(output['allowed'], 'false')
        self.assertIn('outside_approved_collection_hours', log)

    def test_bad_run_metadata_never_unblocks_collection(self):
        for key, value in [('id', 1), ('head_branch', 'other'), ('event', 'push'),
                           ('path', '.github/workflows/other.yml'),
                           ('repository', {'full_name': 'other/repo'})]:
            with self.subTest(key=key):
                code, output, _, _ = self.run_main('2026-11-14T13:00:27Z',
                                                  lambda run: run.update({key: value}))
                self.assertEqual(code, 1)
                self.assertEqual(output['allowed'], 'false')

    def test_api_failure_never_unblocks_collection(self):
        code, output, _, _ = self.run_main('2026-11-14T13:00:27Z', fail=True)
        self.assertEqual(code, 1)
        self.assertEqual(output['allowed'], 'false')

    def test_workflow_gates_all_subscription_side_effects(self):
        workflow = yaml.safe_load(Path('.github/workflows/monitor.yml').read_text())
        steps = workflow['jobs']['monitor']['steps']
        gate = next(s for s in steps if s.get('id') == 'collection_schedule')
        self.assertIn('negative_collection_schedule.py', gate['run'])
        self.assertEqual(workflow['permissions']['actions'], 'read')
        names = ['수집 패키지·브라우저 설치', '네이버 쿠키 복원',
                 '저장된 쿠키의 회원 본문 확인 — 로그인0·갱신0·메일0·큐쓰기0',
                 '구독 회차 수집 — API0·운영 발송0·이력 쓰기0']
        for name in names:
            step = next(s for s in steps if s.get('name') == name)
            self.assertIn("steps.collection_schedule.outputs.allowed == 'true'", step['if'])
            self.assertLess(steps.index(gate), steps.index(step))
        notice = next(s for s in steps if s.get('name') == '구독 오류 본인 알림')
        self.assertIn("steps.collection_schedule.outputs.allowed == 'true'", notice['if'])
        self.assertIn("steps.collection_schedule.outcome == 'failure'", notice['if'])
        self.assertEqual(next(s for s in steps if s.get('name') == '명시적 API 모드 운영')['if'],
                         "steps.engine.outputs.value == 'api'")


if __name__ == '__main__':
    unittest.main()
