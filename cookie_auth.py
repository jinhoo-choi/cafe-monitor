"""Read-only cookie validation; never log credentials, page text or probe URLs."""
import json
from html.parser import HTMLParser
import math
import re
import time
import unicodedata
from urllib.parse import urlparse

CORE = {'NID_AUT', 'NID_SES'}
BODY_SELECTOR = '.se-main-container, .article-viewer, .ContentRenderer, #tbody, .article_body'
CHALLENGES = ('자동입력 방지', '보안문자', '휴대전화 인증', '본인 확인', '2단계 인증', '비정상적인 접근')
LOGIN_HINTS = ('로그인이 필요', '로그인 후 이용', '로그인해 주세요', '로그인해주세요')
MEMBER_HINTS = ('카페 멤버만', '카페 회원만', '가입한 멤버만', '멤버만 볼 수', '카페에 가입된 회원만')
PERMISSION_HINTS = ('등급 이상', '읽기 권한', '접근 권한', '게시글이 삭제', '삭제된 게시글')


def storage_status(state, instant=None, diagnostic=None):
    """Only login cookies affect expiry; -1 is a session cookie."""
    instant = time.time() if instant is None else instant
    if diagnostic is not None:
        diagnostic['state_format'] = 'invalid'
        diagnostic['auth_cookies'] = {name: 'missing' for name in sorted(CORE)}
        diagnostic['auth_cookie_scope'] = {name: 'missing' for name in sorted(CORE)}
        diagnostic['auth_cookie_policy'] = {name: [] for name in sorted(CORE)}
    if not isinstance(state, dict) or not isinstance(state.get('cookies'), list):
        return 'invalid'
    if diagnostic is not None:
        diagnostic['state_format'] = 'valid'
    found = set()
    for cookie in state['cookies']:
        if not isinstance(cookie, dict):
            if diagnostic is not None:
                diagnostic['state_format'] = 'invalid'
            return 'invalid'
        if cookie.get('name') not in CORE:
            continue
        name = cookie['name']
        domain = str(cookie.get('domain', '')).lstrip('.').lower()
        if domain != 'naver.com' and not domain.endswith('.naver.com'):
            if diagnostic is not None and name not in found:
                diagnostic['auth_cookies'][name] = 'domain_mismatch'
            continue
        if not isinstance(cookie.get('value'), str) or not cookie['value'].strip():
            if diagnostic is not None and name not in found:
                diagnostic['auth_cookies'][name] = 'empty'
            continue
        expiry = cookie.get('expires', -1)
        if (isinstance(expiry, bool) or not isinstance(expiry, (int, float))
                or not math.isfinite(expiry) or expiry < -1):
            if diagnostic is not None:
                diagnostic['auth_cookies'][name] = 'invalid_expiry'
            return 'invalid'
        if expiry != -1 and expiry <= instant:
            if diagnostic is not None and name not in found:
                diagnostic['auth_cookies'][name] = 'expired'
            continue
        found.add(name)
        if diagnostic is not None:
            diagnostic['auth_cookies'][name] = 'present'
            scope = 'root' if domain == 'naver.com' and cookie.get('path') == '/' else 'restricted'
            previous = diagnostic['auth_cookie_scope'][name]
            diagnostic['auth_cookie_scope'][name] = scope if previous == 'missing' else 'multiple'
            diagnostic['auth_cookie_policy'][name].append({
                'subdomains': str(cookie.get('domain', '')).startswith('.'),
                'secure': cookie.get('secure') if isinstance(cookie.get('secure'), bool) else 'unspecified',
                'same_site': cookie.get('sameSite') if cookie.get('sameSite') in {'Strict', 'Lax', 'None'} else 'unspecified',
                'partitioned': bool(cookie.get('partitionKey')),
                'session': expiry == -1})
    return 'present' if found == CORE else 'invalid'


def probe_urls(raw):
    """Two distinct Naver article URLs only; no query strings or external redirects."""
    try:
        values = json.loads(raw or '[]')
    except (TypeError, ValueError):
        return []
    if not isinstance(values, list) or len(values) != 2:
        return []
    for value in values:
        if not isinstance(value, str):
            return []
        parsed = urlparse(value)
        if (parsed.scheme != 'https' or parsed.netloc != 'cafe.naver.com'
                or parsed.query or parsed.fragment
                or not re.fullmatch(r'/(?:f-e/cafes/\d+/articles/\d+|[A-Za-z0-9_-]+/\d+)', parsed.path)):
            return []
    return values if len(set(values)) == 2 else []


def readable(text):
    text = re.sub(r'https?://\S+|\[(?:외부주소|링크|URL|이메일|연락처|계좌|주민번호)\]', '', text)
    text = ''.join(c for c in text if unicodedata.category(c)[0] != 'C')
    return len(re.findall(r'[가-힣A-Za-z0-9]', text)) >= 30


def article_api_body(obj, cafe_id, article_id):
    """Only the requested, readable article's actual content counts; never menus/error HTML."""
    result = obj.get('result', {}) if isinstance(obj, dict) else {}
    if not isinstance(result, dict) or str(result.get('cafeId')) != cafe_id or str(result.get('articleId')) != article_id:
        return False
    article = result.get('article', {})
    if not isinstance(article, dict) or article.get('isReadable') is not True or article.get('isBlind') is True:
        return False
    content = article.get('contentHtml', '')
    if not isinstance(content, str) or len(content) > 2_000_000:
        return False
    class Content(HTMLParser):
        def __init__(self):
            super().__init__()
            self.text, self.media, self.hidden = [], False, 0
        def handle_starttag(self, tag, attrs):
            if tag in {'script','style'}:
                self.hidden += 1
            if not self.hidden and tag in {'img','video','audio'} and dict(attrs).get('src'):
                self.media = True
        def handle_endtag(self, tag):
            if tag in {'script','style'} and self.hidden:
                self.hidden -= 1
        def handle_data(self, text):
            if not self.hidden:
                self.text.append(text)
    parsed = Content()
    parsed.feed(content)
    return readable(' '.join(parsed.text)) or parsed.media


def browser_cookie_presence(context, url):
    """Let the browser decide URL eligibility; return only two fixed cookie names."""
    unknown = {name: 'unverified' for name in sorted(CORE)}
    try:
        cookies = context.cookies([url])
        if not isinstance(cookies, list):
            return unknown
        names = {cookie.get('name') for cookie in cookies if isinstance(cookie, dict)}
        return {name: 'present' if name in names else 'missing' for name in sorted(CORE)}
    except Exception:
        return unknown


def request_auth_transport(request, context):
    """Headers and cookie values stay in memory, never in diagnostics or exceptions."""
    value = {'cookies': {name: 'unverified' for name in sorted(CORE)}, 'authorization': 'unverified',
             'eligible_cookies_after_response': browser_cookie_presence(context, request.url)}
    try:
        headers = request.all_headers()
        if isinstance(headers, dict):
            names = {part.partition('=')[0].strip() for part in headers.get('cookie', '').split(';')}
            value['cookies'] = {name: 'present' if name in names else 'missing' for name in sorted(CORE)}
            authorization = headers.get('authorization', '')
            value['authorization'] = ('bearer' if authorization.lower().startswith('bearer ')
                                      else 'other' if authorization else 'missing')
    except Exception:
        pass
    return value


ARTICLE_HOSTS = {'article.cafe.naver.com', 'apis.naver.com', 'cafe.naver.com'}
FRAME_HOSTS = {'cafe.naver.com', 'ca-fe.naver.com', 'nid.naver.com'}


def _safe_host(url):
    host = urlparse(url).hostname
    return host if host in FRAME_HOSTS | ARTICLE_HOSTS else 'other'


def _article_match(parsed, target):
    return bool(target and parsed.scheme == 'https' and parsed.hostname in ARTICLE_HOSTS
                and re.search(r'/cafes/' + target[1] + '/articles/' + target[2] + r'/?$', parsed.path))


def _observe_network(page, target, detail):
    """Passive Chromium diagnostics only. Preflight and wire events never prove access."""
    if detail is None or not target:
        return None
    network = detail['article_network'] = {'observer': 'unavailable'}
    requests = {}

    def request(event):
        key = event['requestId']
        requests.pop(key, None)  # redirects may reuse an ID
        req = event['request']
        parsed = urlparse(req['url'])
        if req['method'] == 'OPTIONS':
            kind = 'preflight'
        elif event.get('type') in {'Fetch', 'XHR'}:
            kind = 'xhr'
        else:
            return
        if _article_match(parsed, target):
            requests[key] = kind
            network[kind + '_observed'] = True
        elif parsed.hostname == 'article.cafe.naver.com':
            network['other_article_path'] = True
        elif re.search(r'/cafes/' + target[1] + '/articles/' + target[2] + r'/?$', parsed.path):
            network['other_article_origin'] = True

    def wire(event):
        kind = requests.get(event['requestId'])
        if kind:
            codes = network.setdefault(kind + '_wire_statuses', [])
            if event['statusCode'] not in codes:
                codes.append(event['statusCode'])

    def failed(event):
        kind = requests.get(event['requestId'])
        if not kind:
            return
        cors = event.get('corsErrorStatus', {}).get('corsError', '')
        if cors == 'PreflightMissingAllowOriginHeader':
            reason = 'preflight_missing_allow_origin'
        elif cors:
            reason = 'preflight_cors' if cors.startswith('Preflight') else 'cors'
        elif event.get('blockedReason'):
            reason = 'browser_blocked'
        elif event.get('canceled'):
            reason = 'canceled'
        else:
            reason = {'net::ERR_TIMED_OUT': 'timeout', 'net::ERR_CONNECTION_TIMED_OUT': 'timeout',
                      'net::ERR_NAME_NOT_RESOLVED': 'dns', 'net::ERR_CERT_AUTHORITY_INVALID': 'tls',
                      'net::ERR_CONNECTION_RESET': 'reset'}.get(event.get('errorText'), 'network_error')
        network[kind + '_failure'] = reason

    session = None
    try:
        session = page.context.new_cdp_session(page)
        session.on('Network.requestWillBeSent', request)
        session.on('Network.responseReceivedExtraInfo', wire)
        session.on('Network.loadingFailed', failed)
        session.send('Network.enable')
        network['observer'] = 'active'
    except Exception:
        # Unsupported browsers must still use the normal Playwright checks.
        pass
    return session


def _wait_error(error):
    if type(error).__name__ == 'TimeoutError':
        return 'timeout'
    if 'net::ERR_CERT_' in str(error):
        return 'tls'
    if 'net::ERR_NAME_NOT_RESOLVED' in str(error):
        return 'dns'
    return 'error'


def page_status(page, url, diagnostic=None):
    """A public homepage or HTTP 200 never proves authenticated access."""
    target = re.search(r'/cafes/(\d+)/articles/(\d+)', urlparse(url).path)
    article_responses = []
    api_bodies = []
    def matching(response):
        return (response.request.resource_type in {'fetch', 'xhr'}
                and response.request.method != 'OPTIONS' and _article_match(urlparse(response.url), target))
    def capture(response):
        try:
            if diagnostic is not None and response.request.resource_type == 'document':
                requested, actual = urlparse(url), urlparse(response.url)
                if (actual.hostname, actual.path) == (requested.hostname, requested.path):
                    diagnostic.setdefault('navigation_auth_transport', []).append(
                        request_auth_transport(response.request, page.context))
            if matching(response):
                article_responses.append(response.status)
                if diagnostic is not None:
                    transport = request_auth_transport(response.request, page.context)
                    diagnostic.setdefault('article_cookie_presence', []).append(transport['cookies'])
                    diagnostic.setdefault('article_auth_transport', []).append(transport)
                if response.status == 200:
                    api_bodies.append(article_api_body(response.json(), target[1], target[2]))
        except Exception:
            pass
    if diagnostic is not None:
        diagnostic['browser_cookies_before_navigation'] = browser_cookie_presence(page.context, url)
    page.on('response', capture)
    session = _observe_network(page, target, diagnostic)
    try:
        response = None
        try:
            # Article XHR can start after the sidebar has rendered. Register BEFORE navigation.
            with page.expect_response(matching, timeout=16000):
                response = page.goto(url, wait_until='domcontentloaded', timeout=12000)
        except Exception as error:
            if diagnostic is not None:
                stage = 'navigation' if response is None else 'article_wait'
                diagnostic[stage] = _wait_error(error)
            if response is None:
                raise
        if diagnostic is not None:
            diagnostic.setdefault('article_wait', 'matched' if article_responses else 'no_response')
            diagnostic['http_status'] = response.status if response is not None else None
            diagnostic['final_host'] = _safe_host(page.url)
        if response is None or response.status >= 400:
            return 'unknown'
        try:
            page.wait_for_selector(BODY_SELECTOR + ', iframe#cafe_main', timeout=4000)
        except Exception:
            pass
        frames = [f for f in page.frames if urlparse(f.url).hostname in FRAME_HOSTS]
        if diagnostic is not None:
            diagnostic['frame_hosts'] = sorted({_safe_host(f.url) for f in page.frames if urlparse(f.url).hostname})
            diagnostic['target_frame'] = False
            diagnostic['target_child_frame'] = False
        for frame in frames:
            if target and not re.search(r'/cafes/' + target[1] + r'/articles/' + target[2] + r'(?:/|$)', urlparse(frame.url).path):
                continue
            if not target and urlparse(frame.url).path != urlparse(url).path:
                continue
            if diagnostic is not None:
                diagnostic['target_frame'] = True
                if frame != page.main_frame:
                    diagnostic['target_child_frame'] = True
            try:
                frame.wait_for_selector(BODY_SELECTOR, timeout=4000)
            except Exception:
                pass
            for element in frame.query_selector_all(BODY_SELECTOR):
                if readable(element.inner_text()):
                    return 'body'
        if any(api_bodies):
            return 'body'
        # The SPA can show only the cafe menu after its article API returns 401.
        # Do not mistake the outer page's HTTP 200 for successful article access.
        if 401 in article_responses:
            return 'auth_required'
        if 403 in article_responses:
            return 'permission_denied'
        # Only inspect access walls when no article body exists.
        if urlparse(page.url).hostname == 'nid.naver.com' and 'nidlogin' in urlparse(page.url).path:
            return 'auth_required'
        texts = [frame.inner_text('body')[:12000] for frame in frames]
        if diagnostic is not None:
            diagnostic['wall_markers'] = [label for label in ('로그인', '가입', '권한', '삭제', '오류', '접근', '멤버', '인증')
                                          if any(label in text for text in texts)]
        if any(any(h in text for h in CHALLENGES) for text in texts):
            return 'human_required'
        if any(any(h in text for h in PERMISSION_HINTS) for text in texts):
            return 'permission_denied'
        if any(any(h in text for h in LOGIN_HINTS) for text in texts):
            return 'auth_required'
        if any(any(h in text for h in MEMBER_HINTS) for text in texts):
            return 'member_required'
    except Exception as error:
        if diagnostic is not None:
            diagnostic['error_type'] = _wait_error(error)
    finally:
        page.remove_listener('response', capture)
        if session is not None:
            try:
                session.detach()
            except Exception:
                pass
        if diagnostic is not None:
            diagnostic['article_http_statuses'] = sorted(set(article_responses))
            diagnostic['article_body_available'] = any(api_bodies)
    return 'unknown'


PREFLIGHT_BLOCK = 'article_preflight_403'
PREFLIGHT_NOTICE = ('회원 카페 수집 보류 · 본문 사전 요청(OPTIONS)이 HTTP 403으로 거부됐습니다. '
                    '쿠키 만료 여부는 이 응답으로 판단할 수 없습니다. 클라우드와 국내 점검 결과를 비교하세요.')


def _preflight_denied(detail):
    # Match the target article only. A late readable response supersedes the wire signal.
    net = detail.get('article_network', {})
    return (net.get('observer') == 'active' and 403 in net.get('preflight_wire_statuses', [])
            and net.get('xhr_failure') == 'preflight_missing_allow_origin'
            and not detail.get('article_http_statuses'))


def preflight_blocked(report):
    checks = (report or {}).get('probe_checks')
    return ((report or {}).get('status') == 'probe_unconfirmed' and isinstance(checks, dict)
            and checks.get('block_reason') == PREFLIGHT_BLOCK)


def _can_compare(detail):
    """Only compare a reached cafe page without a transport failure or denial."""
    net = detail.get('article_network', {})
    codes = (net.get('preflight_wire_statuses', []) + net.get('xhr_wire_statuses', [])
             + detail.get('article_http_statuses', []))
    return (detail.get('http_status') == 200 and detail.get('final_host') == 'cafe.naver.com'
            and detail.get('target_frame') and 'error_type' not in detail
            and net.get('observer') == 'active' and not net.get('other_article_origin')
            and not net.get('xhr_failure') and not net.get('preflight_failure')
            and not any(code >= 400 for code in codes))


def access_status(browser, state, urls, checks=None, refreshed_state=None, *, compare_unknown=False):
    # Sensitive state stays separate from log-safe diagnostics and is returned only after both probes pass.
    if refreshed_state is not None:
        refreshed_state.clear()
    state_status = storage_status(state, diagnostic=checks.setdefault('storage', {}) if checks is not None else None)
    if len(urls) != 2:
        return 'not_configured'

    def preflight_refused(details):
        if not any(_preflight_denied(detail) for detail in details):
            return False
        if checks is not None:
            checks['block_reason'] = PREFLIGHT_BLOCK
            checks['auth_cookie_issue'] = state_status != 'present'
        return True

    anonymous = browser.new_context()
    try:
        page = anonymous.new_page()
        details = [{}, {}]
        gates = [page_status(page, url, diagnostic=detail)
                 for url, detail in zip(urls, details)]
        if checks is not None:
            checks['anonymous'] = gates
            checks['anonymous_details'] = details
    finally:
        anonymous.close()
    # Sidebar login text after a denied preflight cannot authorize a credentialed comparison.
    if preflight_refused(details):
        return 'probe_unconfirmed'
    # Each probe must independently fail without a cookie; public/removed/unknown posts are insufficient.
    protected = {'auth_required', 'member_required'}
    if not all(gate in protected for gate in gates):
        # Read-only comparison never contributes to the verdict, cookie updates or login.
        if checks is None or state_status != 'present' or 'human_required' in gates:
            return 'probe_unconfirmed'
        selected = [i for i, gate in enumerate(gates) if gate in protected or (
            compare_unknown and refreshed_state is None and gate == 'unknown' and _can_compare(details[i]))]
        if selected:
            try:
                context = browser.new_context(storage_state=state)
                try:
                    page = context.new_page()
                    partial = checks['partial_authenticated'] = {}
                    diagnostics = checks['partial_authenticated_details'] = {}
                    for i in selected:
                        key = str(i + 1)
                        diagnostics[key] = {}
                        partial[key] = page_status(page, urls[i], diagnostic=diagnostics[key])
                        if preflight_refused([diagnostics[key]]) or partial[key] == 'human_required':
                            break
                finally:
                    context.close()
            except Exception as error:
                checks['partial_error'] = _wait_error(error)
        return 'probe_unconfirmed'
    if state_status != 'present':
        return 'invalid'
    authenticated = browser.new_context(storage_state=state)
    try:
        page = authenticated.new_page()
        details = [{}, {}]
        results = [page_status(page, url, diagnostic=detail)
                   for url, detail in zip(urls, details)]
        if checks is not None:
            checks['authenticated'] = results
            checks['authenticated_details'] = details
        # In particular, do not interpret a blocked authenticated request as a reason to log in.
        if preflight_refused(details):
            return 'probe_unconfirmed'
        if results == ['body', 'body'] and refreshed_state is not None:
            fresh = authenticated.storage_state()
            if storage_status(fresh) != 'present':
                return 'unknown'
            refreshed_state.update(fresh)
    finally:
        authenticated.close()
    if results == ['body', 'body']:
        return 'healthy'
    if 'human_required' in results:
        return 'human_required'
    if all(value == 'auth_required' for value in results):
        return 'invalid'
    if any(value in {'body', 'permission_denied', 'member_required'} for value in results):
        return 'permission_denied'
    return 'unknown'


def collector_auth(state, report=None):
    """Unknown access preserves existing collection attempts, without claiming verified login."""
    present = storage_status(state) == 'present'
    status = (report or {}).get('status', 'unconfirmed')
    if preflight_blocked(report):
        return False, status, False
    if status in {'invalid', 'human_required'} or (report or {}).get('access_status') == 'invalid':
        present = False
    return present, status, present and status in {'healthy', 'renewed'}
