"""기존 메일 HTML의 순수 렌더러. API·SMTP·이력을 호출하지 않는다."""
import html
import negative_app_reviews as apps
from cookie_auth import PREFLIGHT_NOTICE
import re
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))


def severity_colors(score):
    if score <= 3:
        return '#2e7d32', '#edf7ed'
    if score <= 6:
        return '#9a6700', '#fff4ce'
    if score <= 8:
        return '#c05600', '#fff1e6'
    return '#c62828', '#fdecea'


def build_card(post, idx, total):
    title    = html.escape(post["title"])
    url      = html.escape(post["url"], quote=True)
    if post.get('source') in apps.STORES:
        summary = html.escape(' '.join(post['summary'].split()))
        detail = html.escape(post['concentration'])
        original = f'<a href="{url}">원문 보기</a>'
        if post['source'] == 'app_ios':
            # Apple strips reviewId on redirect. Supply the official rolling RSS too.
            feed = html.escape(post['feed'], quote=True)
            original = (f'<a href="{url}">스토어</a> · <a href="{feed}">원문 보기 '
                        f'(RSS 리뷰 ID {html.escape(post["review_id"])})</a>')
        return (f'<table width="100%" style="border-bottom:1px solid #ececec"><tr>'
                f'<td style="padding:18px 28px;font-size:14px;line-height:1.6">'
                f'<strong>{title}</strong><br>{summary}<br>'
                f'<small>{post["cafe_name"]} · {detail} · 부정 강도 {post["score"]}/10 · '
                f'{original}</small></td></tr></table>')
    keyword  = html.escape(post["matched_kw"])
    score    = post["score"]
    accent, tint = severity_colors(score)
    priority = ('<p style="margin:0 0 10px;font-size:12px;font-weight:bold;color:#9a6700;">'
                '우선 확인 · 피해 확정 아님</p>') if post.get('urgency') == 'high' else ''
    summary  = html.escape(post["summary"])
    reply    = html.escape(post.get("reply", ""))

    # 소스 배지 (카페/블로그 시각적 구분)
    source = post.get("source", "cafe")
    if source == "blog":
        badge_html = ('<td style="background:#e3f2fd;color:#1565c0;font-size:10px;'
                      'font-weight:bold;padding:3px 8px;border-radius:3px;">📝 블로그</td>')
    else:
        badge_html = ('<td style="background:#fdecea;color:#c62828;font-size:10px;'
                      'font-weight:bold;padding:3px 8px;border-radius:3px;">💬 카페</td>')

    related_posts = post.get("related_posts", [])
    common_kws    = post.get("common_keywords", [])
    if related_posts:
        kw_str = " · ".join(common_kws) if common_kws else ""
        related_items = "".join(
            f'<tr><td style="padding:3px 0;font-size:12px;color:#555;">'
            f'· <a href="{html.escape(p["url"],quote=True)}" style="color:#555;text-decoration:none;">'
            f'{html.escape(p["title"][:40])}...</a>'
            f' <span style="color:#bbb;font-size:11px;">{p.get("cafe_name","")}</span></td></tr>'
            for p in related_posts
        )
        related_html = f'''<table width="100%" cellpadding="0" cellspacing="0" border="0"
          style="margin-top:8px;background:#fff8e1;border-left:3px solid #ffc107;">
          <tr><td style="padding:8px 12px;">
            <p style="margin:0 0 5px 0;font-size:10px;font-weight:bold;color:#f57f17;">
              📎 유사 이슈 {len(related_posts)}건 추가 탐지 {f"({kw_str})" if kw_str else ""}</p>
            <table cellpadding="0" cellspacing="0">{related_items}</table>
          </td></tr></table>'''
    else:
        related_html = ""

    post_dt  = post.get("post_time")
    raw_date = post.get("date_str", "")
    if post_dt:
        if post_dt.tzinfo is not None:
            dt_kst = post_dt.astimezone(KST)
        else:
            dt_kst = post_dt.replace(tzinfo=KST)
        date_str = dt_kst.strftime("%Y.%m.%d %H:%M")
    elif raw_date:
        date_str = raw_date.rstrip(".")
    else:
        date_str = "-"

    return f"""
    <!--[if true]><table width="100%" cellpadding="0" cellspacing="0"><tr><td><![endif]-->
    <table width="100%" cellpadding="0" cellspacing="0" border="0"
           style="border-bottom:1px solid #f0f0f0;">
      <tr>
        <td style="padding:20px 28px;">

          <table cellpadding="0" cellspacing="0" border="0" style="margin-bottom:8px;">
            <tr>
              {badge_html}
              <td style="padding-left:8px;font-size:10px;font-weight:bold;
                    color:{accent};letter-spacing:0.6px;">게시글 {idx} / {total} &nbsp;·&nbsp; {post.get('cafe_name','')}</td>
            </tr>
          </table>

          <table cellpadding="0" cellspacing="0" border="0" style="margin-bottom:10px;">
            <tr>
              <td style="background:{tint};padding:3px 10px;
                         font-size:11px;font-weight:bold;color:{accent};">
                탐지 키워드 : {keyword}
              </td>
              <td width="6"></td>
              <td style="background:{tint};padding:3px 10px;
                         font-size:11px;font-weight:bold;color:{accent};">
                부정 강도 : {score}/10
              </td>
            </tr>
          </table>

          {priority}<table width="100%" cellpadding="0" cellspacing="0" border="0"
                 style="margin-bottom:12px;">
            <tr>
              <td style="vertical-align:top;">
                <a href="{url}" style="text-decoration:none;color:#111;">
                  <span style="font-size:15px;font-weight:bold;line-height:1.5;">{title}</span>
                </a>
                <span style="font-size:11px;color:#bbb;margin-left:6px;">{date_str}</span>
              </td>
              <td width="60" style="vertical-align:top;text-align:right;padding-top:2px;">
                <a href="{url}"
                   style="font-size:10px;color:{accent};font-weight:bold;
                          border:1px solid {accent};padding:2px 6px;
                          text-decoration:none;">↗</a>
              </td>
            </tr>
          </table>

          <table width="100%" cellpadding="0" cellspacing="0" border="0"
                 style="margin-bottom:14px;background:#fafafa;">
            <tr>
              <td width="3" style="background:#e0e0e0;font-size:0;">&nbsp;</td>
              <td style="padding:12px 14px;">
                <p style="margin:0 0 5px 0;font-size:10px;font-weight:bold;
                          color:{accent};letter-spacing:0.6px;">✦ AI 요약</p>
                <p style="margin:0;font-size:13px;color:#555;line-height:1.8;">{summary}</p>
              </td>
            </tr>
          </table>
          <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:8px;background:#f0f4ff;">
            <tr>
              <td width="3" style="background:#3d5afe;font-size:0;">&nbsp;</td>
              <td style="padding:10px 14px;">
                <p style="margin:0 0 4px 0;font-size:10px;font-weight:bold;color:#3d5afe;letter-spacing:0.6px;">💬 AI 추천 대응</p>
                <p style="margin:0;font-size:13px;color:#444;line-height:1.8;">{reply}</p>
              </td>
            </tr>
          </table>
          {related_html}

        </td>
      </tr>
    </table>
    <!--[if true]></td></tr></table><![endif]-->"""


def render_email(alert_posts, crawled_count, keyword_count, unresolved_posts=None, now_kst=None, notice_html="", test_badge="", review_label="본문 미수집", review_note="", references=None, update_html=""):
    unresolved_posts = unresolved_posts or []
    total    = len(alert_posts)
    banner_color, _ = severity_colors(max((p["score"] for p in alert_posts), default=1))
    now_kst  = now_kst or datetime.now(KST)
    now_str  = now_kst.strftime("%Y.%m.%d %H:%M")
    if total > 0:
        subject      = f"[부정여론 탐지] {now_kst.strftime('%m')}월 {now_kst.strftime('%d')}일 {now_kst.strftime('%H')}시 기준"
        banner_badge = f"AI 부정여론 탐지 · {total}건"
        blog_count = sum(1 for p in alert_posts if p.get("source") == "blog")
        cafe_count = total - blog_count
        if any(p.get("source") in apps.STORES for p in alert_posts):
            banner_title = f"부정 언급 {total}건 탐지"
        elif blog_count and cafe_count:
            banner_title = f"부정 언급 {total}건 탐지 (카페 {cafe_count} · 블로그 {blog_count})"
        elif blog_count:
            banner_title = f"네이버 블로그 부정 언급 {total}건 탐지"
        else:
            banner_title = f"네이버 카페 부정 언급 {total}건 탐지"
    elif not unresolved_posts and references:
        banner_color = '#526878'
        banner_badge = f'참고 · 저위험 보류 {len(references)}건'
        banner_title = '본문 미수집 · 판정 보류'
    else:
        subject      = f"[부정여론 탐지] {now_kst.strftime('%m')}월 {now_kst.strftime('%d')}일 {now_kst.strftime('%H')}시 기준 | 확인필요"
        banner_badge = f"확인필요 · {review_label} {len(unresolved_posts)}건"
        banner_title = f"{review_label} {len(unresolved_posts)}건 — 부정 여부 확인 필요"

    sorted_posts = alert_posts  # main()에서 이미 score 내림차순 정렬됨
    cards_html = "".join(build_card(p, i+1, total) for i, p in enumerate(sorted_posts))

    # 확인필요 섹션 HTML (본문 미수집 게시글 - 제목 + 링크만)
    if unresolved_posts:
        rows_html = "".join(
            f'<tr>'
            f'<td style="padding:5px 0;font-size:12px;color:#555;vertical-align:top;">· </td>'
            f'<td style="padding:5px 0 5px 4px;">'
            f'<a href="{html.escape(p["url"], quote=True)}" style="font-size:13px;color:#333;text-decoration:none;">'
            f'{html.escape(p["title"])}</a>'
            f'<span style="font-size:11px;color:#bbb;margin-left:6px;">{html.escape(p.get("cafe_name",""))}</span>'
            f'<span style="font-size:11px;color:#ccc;margin-left:4px;">'
            f'{p["post_time"].astimezone(KST).strftime("%Y.%m.%d %H:%M") if p.get("post_time") else ""}'
            f'</span>'
            f'</td>'
            f'</tr>'
            for p in unresolved_posts
        )
        unresolved_html = f"""
      <tr>
        <td style="padding:0;">
          <table width="100%" cellpadding="0" cellspacing="0" border="0"
                 style="border-top:2px solid #f0f0f0;">
            <tr>
              <td style="padding:16px 28px 6px;">
                <p style="margin:0 0 10px 0;font-size:11px;font-weight:bold;
                          color:#888;letter-spacing:0.6px;">⚠️ 확인필요 · {review_label} {len(unresolved_posts)}건</p>
                <table cellpadding="0" cellspacing="0" border="0" width="100%">
                  {rows_html}
                </table>
              </td>
            </tr>
            <tr>
              <td style="padding:0 28px 16px;font-size:11px;color:#bbb;">
                {review_note}
              </td>
            </tr>
          </table>
        </td>
      </tr>"""
    else:
        unresolved_html = ""

    html_body = f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<meta http-equiv="X-UA-Compatible" content="IE=edge">
<!--[if mso]>
<style type="text/css">
  body, table, td {{ font-family: 'Malgun Gothic', sans-serif !important; }}
</style>
<![endif]-->
</head>
<body style="margin:0;padding:0;background:#f0f2f5;
             font-family:'Apple SD Gothic Neo','Malgun Gothic',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#f0f2f5;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="600" cellpadding="0" cellspacing="0" border="0"
           style="max-width:600px;width:100%;background:#fff;border:1px solid #d5d9e0;">
      {update_html}<tr>
        <td style="background:{banner_color};padding:20px 28px;">
          <p style="margin:0 0 6px 0;font-size:10px;font-weight:bold;
                    color:#fff;letter-spacing:0.8px;">{test_badge}{banner_badge}</p>
          <p style="margin:0 0 8px 0;font-size:18px;font-weight:bold;
                    color:#fff;line-height:1.3;">{banner_title}</p>
          <table cellpadding="0" cellspacing="0" border="0">
            <tr>
              <td style="font-size:10px;color:rgba(255,255,255,0.6);padding-right:4px;">크롤링</td>
              <td style="font-size:12px;font-weight:bold;color:#fff;padding-right:12px;">{crawled_count}건</td>
              <td style="font-size:10px;color:rgba(255,255,255,0.4);padding-right:12px;">▶</td>
              <td style="font-size:10px;color:rgba(255,255,255,0.6);padding-right:4px;">키워드 탐지</td>
              <td style="font-size:12px;font-weight:bold;color:#fff;padding-right:12px;">{keyword_count}건</td>
              <td style="font-size:10px;color:rgba(255,255,255,0.4);padding-right:12px;">▶</td>
              <td style="font-size:10px;color:rgba(255,255,255,0.6);padding-right:4px;">AI 필터링</td>
              <td style="font-size:12px;font-weight:bold;color:#fff;">{total}건</td>
            </tr>
          </table>
          <p style="margin:6px 0 0;font-size:11px;color:rgba(255,255,255,0.5);">
            {now_str} KST &nbsp;&middot;&nbsp; ChatGPT 구독 분석
          </p>
        </td>
      </tr>
      <!--source-breakdown-->
      {notice_html}<tr><td style="padding:0;">{cards_html}</td></tr>
      {unresolved_html}
      {_references(references)}
      <tr>
        <td style="background:#f8f8f8;border-top:1px solid #ececec;
                   padding:12px 20px;text-align:center;
                   font-size:11px;color:#aaa;line-height:1.8;">
          탐지 키워드 : 한국투자증권, 한투, 뱅키스, BanKIS<br>
          담당자 : 최진후 차장<br>
          <span style="color:#ccc;">Powered by ChatGPT 구독 · 자동 수집 및 감성 분석</span>
          <br><br>
          <table cellpadding="0" cellspacing="0" border="0" style="margin:8px auto 0;border-collapse:collapse;">
            <tr>
              <td style="font-size:9px;color:#999;padding:0 0 4px 0;text-align:left;letter-spacing:0.5px;">
                ■ 부정 강도 기준 (ChatGPT 구독 채점)
              </td>
            </tr>
            <tr>
              <td>
                <table cellpadding="0" cellspacing="0" border="0" style="border-collapse:collapse;">
                  <tr>
                    <td style="background:#4caf50;width:40px;height:8px;font-size:0;">&nbsp;</td>
                    <td style="background:#8bc34a;width:40px;height:8px;font-size:0;">&nbsp;</td>
                    <td style="background:#ffc107;width:40px;height:8px;font-size:0;">&nbsp;</td>
                    <td style="background:#ff9800;width:40px;height:8px;font-size:0;">&nbsp;</td>
                    <td style="background:#f44336;width:40px;height:8px;font-size:0;">&nbsp;</td>
                  </tr>
                  <tr>
                    <td style="font-size:8px;color:#aaa;text-align:center;padding-top:3px;">0<br>무관</td>
                    <td style="font-size:8px;color:#aaa;text-align:center;padding-top:3px;">1~3<br>경미</td>
                    <td style="font-size:8px;color:#aaa;text-align:center;padding-top:3px;">4~6<br>불만</td>
                    <td style="font-size:8px;color:#aaa;text-align:center;padding-top:3px;">7~8<br>비판</td>
                    <td style="font-size:8px;color:#aaa;text-align:center;padding-top:3px;">9~10<br>강한 비판</td>
                  </tr>
                </table>
              </td>
            </tr>
          </table>
        </td>
      </tr>
    </table>
  </td></tr>
</table>
</body>
</html>"""
    return html_body


def _metadata(source, coverage):
    post_time = None
    if source.get('published_at'):
        try:
            post_time = datetime.fromisoformat(source['published_at'])
        except (ValueError, TypeError):
            pass
    cafe = source['post_id'].split(':', 1)[0]
    name = ('네이버 블로그' if source.get('source') == 'blog' else
            next((row.get('name', cafe) for row in coverage if row.get('source') == cafe), cafe))
    title = source['title']
    if source.get('source') in apps.STORES:
        name = source['app_name']
        version = 'v' + source['version'] if source['version'] else '버전 미상'
        title = f"[{apps.LABEL[source['source']]} · {version} · ★{source['rating']}] {title or name}"
    return {'title': title, 'url': source['url'],
            'source': source.get('source', 'cafe'), 'cafe_name': html.escape(name),
            'post_time': post_time, 'date_str': html.escape(source.get('date_raw') or '')}


def _keywords(source):
    text = source['title'] + ' ' + source['body_excerpt']
    values = [a for a in ('한국투자증권', '뱅키스', 'BanKIS') if a.casefold() in text.casefold()]
    if re.search(r'(?<![가-힣A-Za-z])한투', text):
        values.append('한투')
    return ' · '.join(values)


# Full matches only. Unknown qualifiers, questions and complaints stay prominent.
_PROMO = re.compile(
    r'(?:한국투자증권|한투|뱅키스|BanKIS)\s*'
    r'(?:(?:특판\s*)?발행어음\s*(?:연\s*\d+(?:\.\d+)?%[, ]*)?'
    r'(?:\d+(?:년|개월)\s*)?(?:만기\s*)?이자\s*계산(?:해\s*봤습니다)?'
    r'|(?:(?:해외주식|미국주식|국내주식|WELCOME PACK|신규|계좌개설|수수료|'
    r'\d+(?:\.\d+)?%|우대|할인|혜택|투자지원금)\s*)+이벤트(?:\s*안내)?)', re.I)


def split_reviews(inputs, posts):
    urgent, references = [], []
    for identifier, post in posts.items():
        if post['verdict'] != 'needs_review':
            continue
        source = inputs[identifier]
        low = (source.get('source') in ('cafe', 'blog') and source.get('body_status') == 'missing'
               and not source.get('body_excerpt', '').strip() and post.get('urgency') == 'normal'
               and post.get('company_attribution') == 'KIS'
               and _PROMO.fullmatch(source['title'].strip()))
        (references if low else urgent).append(source)
    return urgent, references


def limited(collection):
    return (any(row.get('status') != 'ok' for row in collection.get('coverage', []))
            or bool(collection.get('cookie_auth_status') and collection.get('cookie_auth_verified') is not True))


def status_suffix(collection, inputs, posts):
    urgent, references = split_reviews(inputs, posts)
    if urgent:
        return ' | 확인필요'
    if references:
        return ' | 참고 · 저위험 보류'
    return ' | 수집 제한' if limited(collection) else ' | 탐지 없음'


def _references(rows):
    if not rows:
        return ''
    links = ''.join(f'<li><a href="{html.escape(p["url"], quote=True)}">'
                    f'{html.escape(p["title"])}</a> · {p["cafe_name"]}</li>' for p in rows)
    return (f'<tr><td style="padding:16px 28px;color:#526878;font-size:13px;">'
            f'참고 · 저위험 보류 {len(rows)}건 · 본문 미수집'
            f'<ul>{links}</ul>제목상 행사 또는 이자 계산 안내로 보입니다. 본문을 확인할 때까지 판정을 보류합니다.</td></tr>')


def _notice(text):
    if not text:
        return ''
    return ('<tr><td style="padding:12px 28px;background:#fff8e1;'
            'color:#8a5a00;font-size:12px;line-height:1.7;">'
            + html.escape(text) + '</td></tr>')


def _status_email(crawled_count, keyword_count, notices, instant, test):
    color = '#e65100' if notices else '#2e7d32'
    heading = '수집 상태 확인 필요' if notices else '탐지 없음 - 정상 실행'
    text = notices or '정상 실행되었으나 부정 탐지 게시글이 없습니다.'
    label = '[TEST] 본인 전용 · 운영 발송 0 · 운영 DB 쓰기 0' if test else '네이버 카페 부정여론 탐지봇'
    return f'''<!DOCTYPE html><html lang="ko"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f0f2f5;font-family:'Apple SD Gothic Neo','Malgun Gothic',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#f0f2f5;"><tr><td align="center" style="padding:32px 16px;">
<table width="600" cellpadding="0" cellspacing="0" border="0" style="max-width:600px;width:100%;background:#fff;border:1px solid #d5d9e0;">
<tr><td style="background:{color};padding:20px 28px;"><p style="margin:0 0 4px;font-size:16px;font-weight:bold;color:#fff;">{heading}</p>
<p style="margin:0;font-size:11px;color:#fff;">{label} · {instant.strftime('%Y.%m.%d %H:%M')} KST</p></td></tr>
<!--source-breakdown-->
<tr><td style="padding:24px 28px;font-size:13px;color:#555;line-height:1.8;">{html.escape(text)}<br><br>크롤링 {crawled_count}건 · 키워드 탐지 {keyword_count}건</td></tr>
<tr><td style="background:#f8f8f8;border-top:1px solid #ececec;padding:12px 20px;text-align:center;font-size:11px;color:#aaa;line-height:1.8;">탐지 키워드 : 한국투자증권, 한투, 뱅키스, BanKIS<br>담당자 : 최진후 차장<br>Powered by ChatGPT 구독 · 자동 수집 및 감성 분석</td></tr>
</table></td></tr></table></body></html>'''


def render(job, result, inputs, posts, selected, deferred, production=False, executive=False, update_html=""):
    if executive:
        from negative_verification import broadcast_groups
        selected = broadcast_groups(result, selected, job)
    collection = job['input'].get('collection', {})
    trends = apps.Trends(job, result)
    header = _source_header(collection, inputs, posts, selected, executive, trends)
    body = _render(job, inputs, posts, selected, deferred, production, executive, trends, update_html)
    return body.replace('<!--source-breakdown-->', header, 1)


def _source_header(collection, inputs, posts, selected, executive, trends):
    if 'app_cutoff' not in collection:
        return ''
    visible = {m for group in selected for m in group['member_post_ids']}
    sources = [item.get('source') for key, item in inputs.items() if not executive or key in visible]
    ios, aos = sources.count('app_ios'), sources.count('app_aos')
    scope = '보고 대상' if executive else '분석 입력'
    overview = f'{scope} · 카페·블로그 {len(sources)-ios-aos}건 · 앱 리뷰 {ios+aos}건 (iOS {ios} / AOS {aos})'
    warnings = {}
    for identifier in sorted(visible):
        warning = trends.alert(identifier)
        if warning and posts[identifier]['score'] >= 2:
            source = inputs[identifier]
            label = source['app_name']
            if trends.concentration(identifier, incident=True) >= 2:
                label += f" {apps.LABEL[source['source']]} v{source['version']}"
            warnings[label + ' · ' + warning] = None
    header = (f'<tr><td style="padding:12px 28px;font-size:13px;color:#284464">'
              f'{html.escape(overview)}</td></tr>')
    header += ''.join(_notice('앱 리뷰 경보 · ' + warning) for warning in warnings)
    return header


def _render(job, inputs, posts, selected, deferred, production, executive, trends, update_html):
    collection = job['input'].get('collection', {})
    coverage = collection.get('coverage', [])
    crawled_count = sum(row.get('listed', 0) for row in coverage) if coverage else len(inputs)
    keyword_count = len(inputs)
    notices = []
    for row in coverage:
        if row.get('source') in apps.STORES and row.get('status') != 'ok':
            notices.append(f"수집원 오류 · {row['name']}")
    failures = sum(row.get('status') != 'ok' for row in coverage)
    if failures:
        notices.append(f'수집원 오류·접근 보류 {failures}곳 — 접근하지 못한 범위는 미확인입니다.')
    # Queue creation fixes the collection hour even when a follow-up sends later.
    created = job.get('created_at')
    morning = not created or datetime.fromisoformat(created).astimezone(KST).hour == 8
    if collection.get('article_preflight_denied'):
        notices.append(PREFLIGHT_NOTICE)
        if morning and collection.get('auth_cookie_issue'):
            notices.append('저장된 쿠키도 별도 확인이 필요합니다.')
    elif morning and any(row.get('status') == 'cookie_required' for row in coverage):
        notices.append('네이버 로그인 쿠키 확인 필요 — NAVER_COOKIES_JSON 재등록 필요')
    elif morning and collection.get('cookie_expiring'):
        notices.append('네이버 쿠키 7일 내 만료 예정(' + ', '.join(collection['cookie_expiring']) + ') — 재등록 준비')
    if collection.get('cookie_auth_status') and collection.get('cookie_auth_verified') is not True:
        notices.append('회원 전용 본문 인증 미확인')
    if deferred:
        notices.append(f'이월 이슈 {len(deferred)}건 — 다음 회차 확인 대상입니다.')
    alerts = []
    for group in selected:
        identifier = max(group['member_post_ids'], key=lambda m: (posts[m]['score'], m==group['representative_post_id']))
        source, post = inputs[identifier], posts[identifier]
        value = _metadata(source, coverage)
        if source.get('source') in apps.STORES:
            if source['source'] == 'app_ios':
                value['review_id'] = identifier.partition(':')[2]
                value['feed'] = apps.apple_feed(source['store_id']) + '#:~:text=' + value['review_id']
            count = trends.concentration(identifier)
            value['concentration'] = f'24시간 동일 버전 부정 리뷰 {count}건' if count else '버전 집중 여부 미확인'
        value.update(matched_kw=_keywords(source), score=post['score'], summary=post['summary'], reply=post['reply_draft'],
                     urgency='high' if any(posts[m]['urgency']=='high' for m in group['member_post_ids']) else post['urgency'])
        value['related_posts'] = [_metadata(inputs[m], coverage) for m in group['member_post_ids'] if m != identifier]
        value['common_keywords'] = []
        alerts.append(value)
    urgent, references = split_reviews(inputs, posts)
    reviews = [_metadata(source, coverage) for source in urgent]
    instant = (datetime.fromisoformat(job['mail_rendered_at']).astimezone(KST)
               if job.get('mail_rendered_at') else datetime.now(KST))
    if executive:
        if not alerts:
            raise ValueError('임원용 메일에는 확인된 부정 이슈가 필요합니다.')
        return render_email(alerts, crawled_count, keyword_count, now_kst=instant,
                            update_html=update_html if production else "")
    if not alerts and not reviews and not references:
        return _status_email(crawled_count, keyword_count, ' '.join(notices), instant, not production)
    missing = sum(source.get('body_status') != 'collected' for source in urgent)
    review_label = '본문 미수집' if missing == len(reviews) else '본문·귀속 확인'
    review_note = ('본문을 가져오지 못해 AI 분석이 생략된 게시글입니다. 직접 확인해주세요.'
                   if missing == len(reviews) else '본문 또는 회사 귀속을 확인하지 못한 게시글입니다. 정상으로 간주하지 않고 재확인합니다.')
    return render_email(alerts, crawled_count, keyword_count, reviews,
                        now_kst=instant, notice_html=_notice(' '.join(notices)),
                        test_badge='[TEST] 본인 전용 · ' if not production else '',
                        review_label=review_label, review_note=review_note,
                        references=[_metadata(source, coverage) for source in references])


