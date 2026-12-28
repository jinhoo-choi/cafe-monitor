"""Brand matching and anonymous, identity-checked Naver cafe article reads."""
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import re

import requests

ALIASES = ('한국투자증권', '한투', '뱅키스', 'BanKIS')
OTHER = re.compile(r'(?:신한|대한)투자증권')
KST = timezone(timedelta(hours=9))


def brand_present(text):
    folded = text.casefold()
    return ('한국투자증권' in folded or '뱅키스' in folded
            or re.search(r'(?<![a-z])bankis(?![a-z])', folded) is not None
            or re.search(r'(?<![가-힣A-Za-z])한투', text) is not None)


def other_only(title, body):
    # A missing body or truncated search snippet cannot rule out a comparison.
    text = title + ' ' + body
    return bool(re.search('[가-힣a-zA-Z0-9]', body) and OTHER.search(text)
                and not brand_present(text))


class ArticleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'template'):
            self.hidden += 1
        elif tag == 'br':
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'template') and self.hidden:
            self.hidden -= 1
        elif tag in ('p', 'div', 'li', 'tr'):
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def public_article(cafe, post):
    """Read only an already public article, without session cookies or redirects."""
    cid, pid = cafe['num_id'], post['post_id']
    if (cafe.get('login_required') is not False or not cid.isdecimal() or not pid.isdecimal()
            or post['url'] != f'https://cafe.naver.com/f-e/cafes/{cid}/articles/{pid}'):
        return '', 'not_public_candidate'
    try:
        response = requests.get(f'https://article.cafe.naver.com/gw/v4/cafes/{cid}/articles/{pid}',
                                timeout=(3, 6), allow_redirects=False)
        if response.status_code != 200:
            return '', f'http_{response.status_code}'
        result = response.json()['result']
        article = result['article']
        if (str(result['cafeId']) != cid or str(result['articleId']) != pid
                or str(article['id']) != pid or article['isReadable'] is not True
                or article['isOpen'] is not True or article['isBlind'] is not False
                or article['subject'].strip() != post['title'].strip()):
            return '', 'identity_or_visibility'
        content = article['contentHtml']
        if not isinstance(content, str) or len(content) > 2_000_000:
            return '', 'invalid_content'
        when = datetime.fromtimestamp(article['writeDate'] / 1000, KST)
        if when.year < 2000 or when > datetime.now(KST):
            return '', 'invalid_date'
        parser = ArticleText()
        parser.feed(content)
        parser.close()
        body = ''.join(parser.parts).strip()
        return body, when.strftime('%Y.%m.%d. %H:%M') if body else 'no_text'
    except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError,
            OverflowError, OSError, AssertionError) as error:
        return '', type(error).__name__


def cafe_detail(module, page, cafe, post, record):
    """Try public articles anonymously. A denied read only holds that article."""
    details = {}
    if cafe.get('login_required') is False:
        # Searches already space out cafes. Pace successive reads within a cafe.
        if record.get('public_recovered') or record.get('public_unavailable'):
            page.wait_for_timeout(1000)
        body, info = public_article(cafe, post)
        if body:
            details['date_str'] = info
            record['public_recovered'] = record.get('public_recovered', 0) + 1
            return body, details
        counts = record.setdefault('public_unavailable', {})
        counts[info] = counts.get(info, 0) + 1
        # No browser retry with session cookies on access denial or rate limiting.
        if info in ('http_401', 'http_403', 'http_429'):
            return '', details
    _, body = module.get_post_detail(page, post['url'], cafe['id'], details=details)
    return body, details
