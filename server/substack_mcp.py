"""
Substack bridge for NAOTA (catalog transport "internal").

The community substack-mcp server only offers a create-draft tool and cannot publish, so NAOTA
talks to the Substack web API itself, the same way botcake_mcp does. Three tools: list drafts,
create a draft, publish. Plain Python, no Node or npx needed.

Credentials come from mcp_store.resolved as spec["secrets"]:
{publication_url, session_token, user_id}. The session token is the substack.sid login cookie;
it is sent both as substack.sid and as connect.sid.

API calls used:
  POST {pub}/api/v1/drafts                  new draft
  GET  {pub}/api/v1/drafts                  list drafts
  GET  {pub}/api/v1/drafts/{id}/prepublish  pre-publish check
  POST {pub}/api/v1/drafts/{id}/publish     publish, body {"send", "share_automatically"}

Permission classes (see system/mcp-catalog.json): substack_list_drafts is read,
substack_create_draft is write, substack_publish is danger: it really publishes, and with
send=true it emails every subscriber, which cannot be undone.
"""

import asyncio
import contextlib
import json
import re
import shutil
from urllib.parse import quote

import winproc  # keeps child processes windowless on Windows

# Requests go through the curl binary on purpose. Substack sits behind Cloudflare, which
# fingerprints the TLS handshake of Python HTTP clients and answers them with a 403 HTML page,
# while curl reaches the application and gets JSON back.

_BROWSER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/124.0 Safari/537.36'
)

_AUDIENCE_HINT = 'everyone (mặc định) | only_paid | founding'


def _shorten(value, limit=6000):
    """Keep the start and end of a long text, with a marker saying how much was dropped."""
    value = str(value)
    if len(value) <= limit:
        return value
    keep_front = int(limit * 0.6)
    keep_back = limit - keep_front
    dropped = len(value) - keep_front - keep_back
    marker = f'\n… [BỊ CẮT - bỏ {dropped:,} ký tự] …\n'
    return value[:keep_front] + marker + value[-keep_back:]


def _tool(name, description, properties=None, required=None):
    schema = {'type': 'object', 'properties': properties or {}, 'required': required or []}
    return {'name': name, 'description': description, 'inputSchema': schema}


TOOLS = [
    _tool(
        'substack_list_drafts',
        'Liệt kê các BẢN NHÁP gần đây trên Substack (id, tiêu đề, đã đăng chưa). '
        'Dùng để xem hoặc lấy id một nháp có sẵn rồi đăng.',
        {'limit': {'type': 'integer', 'description': 'số nháp lấy về, mặc định 15'}},
    ),
    _tool(
        'substack_create_draft',
        'Tạo BẢN NHÁP bài viết trên Substack (KHÔNG đăng). '
        'body nhận markdown gọn: # tiêu đề, - gạch đầu dòng, 1. danh sách số, '
        '> trích dẫn, --- kẻ ngang, **đậm**, *nghiêng*, [chữ](link), `code`. '
        'Trả về id nháp để sửa/đăng.',
        {
            'title': {'type': 'string'},
            'subtitle': {'type': 'string'},
            'body': {'type': 'string', 'description': 'nội dung, hỗ trợ markdown gọn'},
            'audience': {'type': 'string', 'description': _AUDIENCE_HINT},
        },
        ['title', 'body'],
    ),
    _tool(
        'substack_publish',
        'ĐĂNG BÀI THẬT lên Substack. '
        'Hoặc tạo mới rồi đăng (truyền title+body), hoặc đăng một nháp có sẵn (truyền draft_id). '
        'MẶC ĐỊNH chỉ đăng lên web, KHÔNG gửi email; '
        'đặt send_email=true thì gửi email cho TOÀN BỘ người đăng ký (không hoàn tác được) - '
        'chỉ bật khi người dùng yêu cầu rõ. '
        'Đây là thao tác nguy hiểm, chỉ chạy khi được yêu cầu trực tiếp.',
        {
            'draft_id': {
                'type': 'string',
                'description': 'id nháp có sẵn muốn đăng (bỏ trống nếu tạo mới)',
            },
            'title': {'type': 'string'},
            'subtitle': {'type': 'string'},
            'body': {'type': 'string', 'description': 'nội dung markdown gọn (khi tạo mới)'},
            'audience': {'type': 'string', 'description': _AUDIENCE_HINT},
            'send_email': {
                'type': 'boolean',
                'description': (
                    'true = đăng VÀ gửi email cho người đăng ký; mặc định false (chỉ web)'
                ),
            },
        },
    ),
]


# ---- Light markdown to the ProseMirror document Substack stores as a post body ----

_INLINE_PATTERNS = (
    (re.compile(r'\[([^\]]+)\]\(([^)\s]+)\)'), 'link'),
    (re.compile(r'\*\*([^*]+)\*\*'), 'strong'),
    (re.compile(r'`([^`]+)`'), 'code'),
    (re.compile(r'\*([^*\n]+)\*|_([^_\n]+)_'), 'em'),
)
_HEADING_RE = re.compile(r'^(#{1,6})\s+(.*)$')
_RULE_RE = re.compile(r'^([-*_])\1{2,}$')
_BULLET_RE = re.compile(r'^[-*]\s+')
_NUMBERED_RE = re.compile(r'^\d+[.)]\s+')


def _earliest_mark(line, pos):
    """Find the inline mark that starts first at or after pos. Ties go to the earlier pattern."""
    winner = None
    for pattern, kind in _INLINE_PATTERNS:
        found = pattern.search(line, pos)
        if found is not None and (winner is None or found.start() < winner[0].start()):
            winner = (found, kind)
    return winner


def _marked_node(found, kind):
    if kind == 'link':
        mark = {'type': 'link', 'attrs': {'href': found.group(2)}}
        return {'type': 'text', 'text': found.group(1), 'marks': [mark]}
    if kind == 'em':
        # The em pattern has two alternatives (*x* or _x_); only one group matched.
        word = found.group(2) if found.group(1) is None else found.group(1)
        return {'type': 'text', 'text': word, 'marks': [{'type': 'em'}]}
    return {'type': 'text', 'text': found.group(1), 'marks': [{'type': kind}]}


def _inline(text):
    """Turn one line into ProseMirror inline nodes (plain text plus strong/em/code/link)."""
    line = str(text or '')
    result = []
    pos = 0
    while pos < len(line):
        hit = _earliest_mark(line, pos)
        plain = line[pos:] if hit is None else line[pos : hit[0].start()]
        if plain:
            result.append({'type': 'text', 'text': plain})
        if hit is None:
            break
        result.append(_marked_node(*hit))
        pos = hit[0].end()
    return result


def _paragraph(text):
    children = _inline(text)
    if not children:
        return {'type': 'paragraph'}
    return {'type': 'paragraph', 'content': children}


def _collect_list(lines, start, marker_re):
    """Gather consecutive list lines from start; return (list items, index after the run)."""
    entries = []
    pos = start
    while pos < len(lines):
        stripped = lines[pos].strip()
        if not marker_re.match(stripped):
            break
        entries.append({'type': 'list_item', 'content': [_paragraph(marker_re.sub('', stripped))]})
        pos += 1
    return entries, pos


def _line_block(stripped):
    """Block for a single non-empty line that is not part of a list."""
    heading = _HEADING_RE.match(stripped)
    if heading:
        level = min(len(heading.group(1)), 3)
        inner = _inline(heading.group(2).strip()) or [{'type': 'text', 'text': ' '}]
        return {'type': 'heading', 'attrs': {'level': level}, 'content': inner}
    if _RULE_RE.match(stripped):
        return {'type': 'horizontal_rule'}
    if stripped.startswith('>'):
        return {'type': 'blockquote', 'content': [_paragraph(stripped[1:].strip())]}
    return _paragraph(stripped)


def _body_to_doc(text):
    normalized = str(text or '').replace('\r\n', '\n').replace('\r', '\n')
    lines = normalized.split('\n')
    blocks = []
    pos = 0
    while pos < len(lines):
        stripped = lines[pos].strip()
        if _BULLET_RE.match(stripped):
            entries, pos = _collect_list(lines, pos, _BULLET_RE)
            blocks.append({'type': 'bullet_list', 'content': entries})
        elif _NUMBERED_RE.match(stripped):
            entries, pos = _collect_list(lines, pos, _NUMBERED_RE)
            attrs = {'start': 1, 'order': 1}
            blocks.append({'type': 'ordered_list', 'attrs': attrs, 'content': entries})
        else:
            pos += 1
            if stripped:
                blocks.append(_line_block(stripped))
    return {'type': 'doc', 'content': blocks or [{'type': 'paragraph'}]}


# ---- Talking to Substack ----

_MISSING_CONFIG = (
    'ERROR: kết nối Substack thiếu publication_url / session_token / user_id'
    ' - sửa lại ở trang Kết nối'
)
_BAD_USER_ID = 'ERROR: User ID phải là dãy số (lấy ở URL trang Hồ sơ Substack)'


def _ctx(spec):
    """Read the connection settings.

    Returns (api_base, publication_url, headers, user_id, error); error is None when usable.
    """
    secrets = (spec or {}).get('secrets') or {}

    def setting(key):
        return str(secrets.get(key, '')).strip()

    site = setting('publication_url').rstrip('/')
    cookie = setting('session_token')
    author = setting('user_id')
    if not (site and cookie and author):
        return None, None, None, None, _MISSING_CONFIG
    if re.match(r'^https?://', site) is None:
        site = f'https://{site}'
    try:
        int(author)
    except ValueError:
        return None, None, None, None, _BAD_USER_ID
    auth_headers = {
        'Cookie': f'substack.sid={cookie}; connect.sid={cookie};',
        'referer': f'{site}/publish/post',
        'content-type': 'application/json',
        'user-agent': _BROWSER_AGENT,
        'accept': 'application/json',
    }
    return f'{site}/api/v1', site, auth_headers, author, None


def _draft_payload(title, subtitle, body, user_id, audience):
    who = (audience or 'everyone').strip() or 'everyone'
    document = json.dumps(_body_to_doc(body), ensure_ascii=False)
    byline = {'id': int(user_id), 'is_guest': False}
    return dict(
        draft_title=title or '',
        draft_subtitle=subtitle or '',
        draft_body=document,
        draft_bylines=[byline],
        audience=who,
        draft_section_id=None,
        section_chosen=True,
        write_comment_permissions=who,
    )


def _clean_err(text):
    """Squeeze an error body into one short line so no HTML or long JSON reaches the chat."""
    raw = (text or '').strip()
    if not raw:
        return ''
    opening = raw[:200].lower()
    if raw.startswith('<') or '<html' in opening or '<!doctype' in opening:
        return 'Substack chặn truy cập (thường do session token sai/hết hạn hoặc bị chặn tạm)'
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        reason = parsed.get('error') or parsed.get('message')
        if reason:
            return str(reason)[:180]
    return raw[:180]


def _with_query(url, params):
    pairs = [f'{key}={quote(str(val))}' for key, val in (params or {}).items() if val is not None]
    if not pairs:
        return url
    joiner = '&' if '?' in url else '?'
    return url + joiner + '&'.join(pairs)


def _split_status(output):
    """curl prints the HTTP code on the last line (-w); return (body, code or 0)."""
    body, newline, code_text = output.rpartition('\n')
    if not newline:
        body, code_text = output, ''
    try:
        return body, int(code_text.strip())
    except ValueError:
        return body, 0


def _failure_text(status, reply, stderr):
    """Error message for a finished curl run, or None when the HTTP status is a success."""
    if not status:
        # No HTTP code at all: curl itself failed (DNS, timeout, TLS).
        return f"curl lỗi: {_clean_err(stderr.decode('utf-8', 'replace')) or 'không rõ'}"
    if status < 400:
        return None
    return f"Substack {status}: {_clean_err(reply) or 'lỗi không rõ'}"


async def _req(method, url, headers, body=None, params=None):
    """Send one request through curl. Returns parsed JSON (or raw text); raises RuntimeError
    with a short, clean message on failure."""
    target = _with_query(url, params)
    command = [shutil.which('curl') or 'curl', '-s', '-X', method, '--max-time', '45']
    command += ['-w', '\n%{http_code}']
    for name, value in headers.items():
        command += ['-H', f'{name}: {value}']
    payload = None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8')
    if payload is not None:
        command += ['--data-binary', '@-']
    command.append(target)
    try:
        child = await asyncio.create_subprocess_exec(
            *command,
            stdin=None if payload is None else asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **winproc.kwargs_no_window(),
        )
        stdout, stderr = await asyncio.wait_for(child.communicate(payload), timeout=55)
    except FileNotFoundError:
        raise RuntimeError("máy chạy Naota thiếu 'curl' - cần cài curl để gọi Substack")
    except Exception as exc:
        raise RuntimeError(f'không gọi được Substack ({type(exc).__name__})')
    reply, status = _split_status(stdout.decode('utf-8', 'replace'))
    failure = _failure_text(status, reply, stderr)
    if failure:
        raise RuntimeError(failure)
    reply = reply.strip()
    if not reply:
        return {}
    try:
        return json.loads(reply)
    except ValueError:
        return reply


# ---- Tool handlers ----


def _as_json(value):
    return _shorten(json.dumps(value, ensure_ascii=False))


def _payload_from(args, user_id):
    return _draft_payload(
        args.get('title'), args.get('subtitle'), args.get('body'), user_id, args.get('audience')
    )


async def _list_drafts(api, headers, args):
    count = int(args.get('limit') or 15)
    data = await _req('GET', f'{api}/drafts', headers, params={'limit': count, 'offset': 0})
    if isinstance(data, list):
        rows = data
    else:
        rows = data.get('drafts') or data.get('posts') or []
    summary = [
        {
            'id': row.get('id'),
            'title': row.get('draft_title') or row.get('title') or '(chưa có tiêu đề)',
            'is_published': bool(row.get('is_published')),
            'post_date': row.get('post_date'),
        }
        for row in rows[:count]
    ]
    return _as_json({'drafts': summary})


async def _create_draft(api, site, headers, user_id, args):
    if not (args.get('title') and args.get('body')):
        return 'ERROR: cần title và body để tạo nháp'
    created = await _req('POST', f'{api}/drafts', headers, body=_payload_from(args, user_id))
    new_id = created.get('id') if isinstance(created, dict) else None
    if not new_id:
        return _as_json(created)
    return f'OK - đã tạo nháp id={new_id}. Sửa hoặc đăng tại: {site}/publish/post/{new_id}'


async def _publish(api, site, headers, user_id, args):
    notify = bool(args.get('send_email'))
    draft_id = str(args.get('draft_id') or '').strip()
    if not draft_id:
        if not (args.get('title') and args.get('body')):
            return 'ERROR: cần draft_id (đăng nháp có sẵn) HOẶC title+body (tạo mới rồi đăng)'
        created = await _req('POST', f'{api}/drafts', headers, body=_payload_from(args, user_id))
        draft_id = str(created.get('id')) if isinstance(created, dict) else ''
        if not draft_id:
            return 'ERROR: tạo nháp không trả về id, chưa đăng: ' + _as_json(created)
    # The pre-publish check is advisory: when Substack does not need it, carry on anyway.
    with contextlib.suppress(Exception):
        await _req('GET', f'{api}/drafts/{draft_id}/prepublish', headers)
    flags = {'send': notify, 'share_automatically': False}
    result = await _req('POST', f'{api}/drafts/{draft_id}/publish', headers, body=flags)
    link = ''
    if isinstance(result, dict):
        slug = result.get('slug')
        link = result.get('canonical_url') or (f'{site}/p/{slug}' if slug else '')
    if notify:
        delivery = 'CÓ gửi email cho người đăng ký'
    else:
        delivery = 'chỉ đăng lên web (không gửi email)'
    tail = f'Link: {link}' if link else ''
    return f'OK - đã ĐĂNG bài (id={draft_id}, {delivery}). {tail}'.strip()


async def list_tools(spec):
    return TOOLS


async def call(tool, arguments, spec):
    api, site, headers, user_id, problem = _ctx(spec)
    if problem:
        return problem
    given = arguments or {}
    try:
        if tool == 'substack_list_drafts':
            return await _list_drafts(api, headers, given)
        if tool == 'substack_create_draft':
            return await _create_draft(api, site, headers, user_id, given)
        if tool == 'substack_publish':
            return await _publish(api, site, headers, user_id, given)
        return f"ERROR: tool '{tool}' không có trong cầu nối Substack"
    except RuntimeError as exc:
        return f'ERROR: {exc}'
    except Exception as exc:
        return f'ERROR: Substack không phản hồi: {type(exc).__name__}: {exc}'
