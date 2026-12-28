"""Optional one-shot executive notice. Never handle mail or delivery receipts here."""
import base64
import hashlib
import html
import json
import os
from pathlib import Path
import re

from negative_queue import digest

PATH = Path('executive_update_notice.json')
KEYS = {'enabled', 'date', 'category', 'summary', 'consumed'}
CATEGORIES = {'탐지 범위', '탐지 정확도', '알림 체계', '운영 안정성', '수집 채널'}
INTERNAL = (
    '크롤링 정규식 파싱 배포 머지 브랜치 커밋 워크플로 스크립트 로그 디버깅 예외 쿠키 세션 캐시 '
    '인덱스 서버 클라우드 파이프라인 엔드포인트 응답코드 타임아웃 리팩터링 테스트 유닛 헤더 '
    '프리플라이트 재로그인 코드 버그 패치 수정사항 오류코드 상태코드 쿼리 토큰 스토리지 백엔드 프론트'
).split()
ERROR_NUMBER = re.compile(r'(?<![0-9])(?:401|403|404|429|500|502|503)(?![0-9])')


def unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('duplicate notice key')
    return obj


def validate(value):
    if (not isinstance(value, dict) or value.keys() != KEYS
            or value['enabled'] is not True or value['consumed'] is not False
            or not isinstance(value['date'], str)
            or not re.fullmatch(r'[0-9]{2}/[0-9]{2}', value['date'])
            or not isinstance(value['category'], str) or value['category'] not in CATEGORIES
            or not isinstance(value['summary'], str)):
        return None
    # Validate before trimming so a trailing line break or tab cannot disappear.
    raw = value['summary']
    summary = raw.strip(' ')
    if (not 1 <= len(summary) <= 45 or not re.fullmatch(r'[가-힣0-9 ·,.()→/]+', raw)
            or ERROR_NUMBER.search(summary) or any(word in summary for word in INTERNAL)):
        return None
    return {**value, 'summary': summary}


def banner(value):
    notice = validate(value)
    if not notice:
        return ''
    return (
        '<tr><td><div style="background:#F3F6FB;border-left:4px solid #2563EB;'
        'border-radius:6px;padding:11px 14px;margin-bottom:16px;color:#1E293B;'
        'font-size:13px;line-height:1.5;">'
        '<strong style="color:#1D4ED8;">시스템 업데이트</strong> '
        f'{html.escape(notice["summary"])} '
        f'<span style="color:#64748B;">({html.escape(notice["date"])})</span>'
        '</div></td></tr>'
    )


def receipt_path(notice):
    return 'executive-notices/' + digest(notice) + '.json'


def prepare(queue):
    """Shared workflow concurrency serializes sends. Also guard stale checkouts."""
    raw = PATH.read_bytes()
    notice = validate(json.loads(raw.decode('utf-8'), object_pairs_hook=unique_keys))
    if notice and queue.get(receipt_path(notice)) == (None, None):
        row = banner(notice)
        if row:
            # GitHub Contents API requires the exact pre-send blob, not a later revision.
            sha = hashlib.sha1(b'blob %d\0' % len(raw) + raw).hexdigest()
            return notice, row, sha
    return None, '', None


def publish_consumption(notice, sha):
    """Only called after delivery_complete. No Git operations in the SMTP step."""
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        raw = json.dumps({**notice, 'consumed': True}, ensure_ascii=False, indent=2) + '\n'
        content = base64.b64encode(raw.encode()).decode('ascii')
        with open(output, 'a', encoding='utf-8') as stream:
            stream.write(f'notice_sha={sha}\nnotice_content={content}\n')
