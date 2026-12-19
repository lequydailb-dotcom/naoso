"""Bundled plugin: run Facebook Pages (fanpages) through the Graph API.

Where the Pages come from:
- a "facebook-pages" connection (the owner's own Facebook App, OAuth handled by oauth_mcp, the
  user token renews itself roughly every 60 days). /me/accounts lists the Pages that login can
  manage, each with its OWN Page token;
- otherwise the Pages linked on the Facebook Messenger card. Those accounts already keep a Page
  token that never expires, and that login asks for pages_manage_posts, so one sign-in covers
  messages, comments and posts (the owner wanted a single place to connect). A "facebook-pages"
  connection, when one exists, is still preferred, so earlier setups behave as before.

Every action on a Page (posting, reading or answering comments, insights) is sent with that
Page's token, never with the personal user token.

Reading tools are `readonly`. Anything that publishes (post, photo, album, video, edit, delete,
reply) is `full`, so it never fires in suggest/auto mode. Media is either an http(s) URL or a
file inside the allowed roots (the vault and the chat upload area). Plain video goes to Meta's
dedicated graph-video host and shows up on the Page only after Meta finishes processing it.
"""

from __future__ import annotations

import json
import re

GRAPH = 'https://graph.facebook.com/v25.0'
# Meta refuses video files on the normal host; uploads go here.
GRAPH_VIDEO = 'https://graph-video.facebook.com/v25.0'
CONNECTOR_ID = 'facebook-pages'
# Sentinel `_token()` hands out when the Pages are read from the Messenger card.
MESSENGER = 'messenger-card'

_NOT_CONNECTED = 'chưa kết nối'


# ---------------------------------------------------------------------------------------------
# Where the Pages and their tokens come from
# ---------------------------------------------------------------------------------------------


def _connected_ids():
    """Every "facebook-pages" connection that is both switched on and signed in, oldest first.

    The enabled flag matters: a connection the owner turned off on the Connections page must not
    be used (it once was, when only the sign-in was looked at). All usable connections count;
    `_pages` merges what they can see. Server modules are imported here, not at the top, so the
    plugin still loads in a bare interpreter."""
    try:
        import mcp_store
        import oauth_mcp
    except Exception:
        return []
    usable = []
    for conn in mcp_store.list_connections():
        if conn.get('connector_id') != CONNECTOR_ID or not conn.get('enabled', True):
            continue
        if oauth_mcp.status(conn['id']).get('connected'):
            usable.append(conn['id'])
    return usable


def _connected_id():
    """First usable "facebook-pages" connection id, None when there is none."""
    return next(iter(_connected_ids()), None)


def _messenger_pages():
    """Pages linked on the Messenger card, shaped like /me/accounts rows.

    The secret stored for those accounts is already a Page token, so nothing has to be asked
    from Graph to get one."""
    try:
        import channel_accounts
        import messenger_bot
    except Exception:
        return []
    found = []
    try:
        for account in channel_accounts.list_accounts(channel='messenger'):
            secret = channel_accounts.get_token(account.get('id', ''))
            creds = messenger_bot.split_credentials(secret)
            page_id, page_token = creds.get('page_id'), creds.get('access_token')
            if not (page_id and page_token):
                continue
            label = (account.get('meta') or {}).get('bot_name') or account.get('label') or page_id
            found.append(
                {
                    'id': page_id,
                    'name': label,
                    'category': '',
                    'access_token': page_token,
                    'tasks': None,
                }
            )
    except Exception:
        return []
    return found


def _check():
    """Gate shown before any tool runs: None when some Page source exists."""
    if _connected_id() or _messenger_pages():
        return None
    return (
        "Chưa nối Fanpage nào. Vào trang Kết nối, thẻ 'Facebook Messenger', bấm Kết nối rồi "
        'Đăng nhập Facebook và tick Trang (một lần dùng cho cả tin nhắn, bình luận và đăng bài). '
        'Sau đó gọi lại tool này.'
    )


async def _token():
    """What `_pages` should read Pages with.

    One connection gives its user token as a string, several give a tuple of distinct tokens
    (each login sees its own Pages and all of them are served), no connection but Messenger
    Pages gives `MESSENGER`, nothing at all gives None."""
    conn_ids = _connected_ids()
    if not conn_ids:
        return MESSENGER if _messenger_pages() else None
    import oauth_mcp

    distinct = []
    for conn_id in conn_ids:
        # auth_headers also refreshes a token that is close to its ~60 day expiry.
        headers = await oauth_mcp.auth_headers(conn_id)
        bearer = (headers.get('Authorization', '') or '').replace('Bearer ', '').strip()
        if bearer and bearer not in distinct:
            distinct.append(bearer)
    if len(distinct) > 1:
        return tuple(distinct)
    return distinct[0] if distinct else None


async def _need_token():
    """(token, None) when some source is connected, else (None, an ERROR line for the model)."""
    token = await _token()
    if token:
        return token, None
    return None, 'ERROR: ' + (_check() or _NOT_CONNECTED)


# ---------------------------------------------------------------------------------------------
# Talking to Graph
# ---------------------------------------------------------------------------------------------


def _graph_url(path, base=GRAPH):
    return base + '/' + str(path).lstrip('/')


def _as_json(response):
    """Body of a Graph reply; a body that is not JSON becomes a Graph-shaped error."""
    try:
        return response.json()
    except Exception:
        snippet = response.text[:200]
        return {'error': {'message': f'HTTP {response.status_code}: {snippet}'}}


def _crash(exc):
    return {'error': {'message': f'{type(exc).__name__}: {exc}'}}


def _failed(reply):
    return isinstance(reply, dict) and bool(reply.get('error'))


def _field(reply, key):
    return reply.get(key) if isinstance(reply, dict) else None


def _dump(obj):
    return json.dumps(obj, ensure_ascii=False, default=str)


async def _get(path, params, token):
    import httpx

    query = dict(params or {})
    query['access_token'] = token
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(_graph_url(path), params=query)
        return _as_json(response)
    except Exception as exc:
        return _crash(exc)


async def _post(path, data, token):
    import httpx

    form = dict(data or {})
    form['access_token'] = token
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(_graph_url(path), data=form)
        return _as_json(response)
    except Exception as exc:
        return _crash(exc)


async def _delete(path, token):
    import httpx

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.delete(_graph_url(path), params={'access_token': token})
        return _as_json(response)
    except Exception as exc:
        return _crash(exc)


def _fmt(d):
    """Graph reply -> text for the model, with every credential scrubbed first."""
    from graph_output import sanitize_graph_output

    clean = sanitize_graph_output(d)
    if not _failed(clean):
        return _dump(clean)
    problem = clean['error']
    detail = str(problem.get('message') if isinstance(problem, dict) else problem)
    text = 'ERROR: Facebook API: ' + detail
    code = str(problem.get('code')) if isinstance(problem, dict) else ''
    if 'pages_manage_posts' in detail or code in ('10', '200'):
        # Pages linked on the Messenger card before 1.1.0 were never granted posting.
        text += (
            ' (Gợi ý: Trang nối trước bản 1.1.0 chưa có quyền đăng bài. Vào trang Kết nối, thẻ '
            'Facebook Messenger, bấm Kết nối, Đăng nhập Facebook lại và đồng ý quyền '
            'pages_manage_posts.)'
        )
    return text


# ---------------------------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------------------------
# A scheduled post has to land in the Page's own calendar (Meta Business Suite), not in a queue
# kept somewhere else. /feed accepts published=false plus scheduled_publish_time; photos for such
# a post are uploaded with temporary=true. Meta needs at least 10 minutes of lead time. The upper
# limit is documented inconsistently by Meta itself, so Meta's own error is left to report it.
MIN_LEAD_S = 10 * 60
# Sending takes a moment too: asking for exactly 10 minutes would already be late on arrival.
_LEAD_MARGIN_S = 60
DEFAULT_TZ = 'Asia/Ho_Chi_Minh'


def _owner_tz():
    """Owner's timezone from Settings; the default zone when the server modules are absent."""
    try:
        import localefmt

        return localefmt.tz()
    except Exception:
        from zoneinfo import ZoneInfo

        return ZoneInfo(DEFAULT_TZ)


def _local_text(epoch):
    from datetime import datetime

    try:
        moment = datetime.fromtimestamp(float(epoch), _owner_tz())
    except (TypeError, ValueError, OverflowError, OSError):
        return ''
    return moment.strftime('%H:%M %d/%m/%Y')


def _epoch_from_text(text):
    """ISO date-time text -> epoch seconds, or None when unreadable. No offset = owner's zone."""
    from datetime import datetime

    try:
        moment = datetime.fromisoformat(text.replace('Z', '+00:00').replace('/', '-'))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_owner_tz())
    return moment.timestamp()


def _parse_schedule(args, now=None):
    """Read `schedule_at` of a publishing tool.

    Gives (epoch seconds, None), (None, None) when nothing was asked, or (None, 'ERROR: ...').
    Accepts Unix time in seconds or milliseconds, or ISO text such as 2026-11-25T09:00 or
    2026-11-25 09:00, with or without an offset; without one it is the owner's local clock."""
    import time

    wanted = (args or {}).get('schedule_at')
    if wanted is None or (isinstance(wanted, str) and not wanted.strip()):
        return None, None
    if now is None:
        now = time.time()
    if isinstance(wanted, (int, float)) and not isinstance(wanted, bool):
        stamp = float(wanted)
    else:
        text = str(wanted).strip()
        if text.replace('.', '', 1).isdigit():
            stamp = float(text)
        else:
            stamp = _epoch_from_text(text)
            if stamp is None:
                return None, (
                    "ERROR: không hiểu giờ hẹn '" + text[:40] + "'. Dùng dạng 2026-11-25T09:00 "
                    '(giờ theo múi giờ của bạn) hoặc Unix time.'
                )
    if stamp > 1e12:  # came in milliseconds
        stamp /= 1000.0
    stamp = int(stamp)
    earliest = now + MIN_LEAD_S + _LEAD_MARGIN_S
    if stamp >= earliest:
        return stamp, None
    asked = _local_text(stamp) or str(stamp)
    return None, (
        'ERROR: Facebook chỉ nhận giờ hẹn cách bây giờ ít nhất 10 phút. Giờ vừa đưa: '
        f'{asked}, bây giờ: {_local_text(now)}. Chọn giờ muộn hơn, hoặc bỏ schedule_at để '
        'đăng ngay.'
    )


def _schedule_fields(ts):
    """Extra /feed fields that park a post in the Page's scheduled list until `ts`."""
    return {
        'published': 'false',
        'scheduled_publish_time': str(int(ts)),
        'unpublished_content_type': 'SCHEDULED',
    }


def _scheduled_result(out, ts):
    """Enrich a publish answer with what the owner needs to find a scheduled post again."""
    if not ts:
        return out
    out['scheduled'] = True
    out['scheduled_publish_time'] = int(ts)
    out['scheduled_for'] = _local_text(ts)
    out['note'] = (
        'Bài đang chờ trong lịch của Trang (Meta Business Suite > Lịch), chưa hiện công khai. '
        'Xem lại bằng fb_page_scheduled; huỷ bằng fb_page_delete với post_id này.'
    )
    return out


# ---------------------------------------------------------------------------------------------
# Picking the Page
# ---------------------------------------------------------------------------------------------


async def _pages(user_token):
    """Pages the owner manages, each with its own access_token. Returns (pages, error).

    A tuple of user tokens (several connections, see `_token`) lists the Pages of every login,
    each Page once. A login that fails does not hide what the others see; the error is reported
    only when no login answered at all (earlier, only the first connection was ever read)."""
    if user_token == MESSENGER:
        return _messenger_pages(), None
    if isinstance(user_token, (tuple, list)):
        return await _pages_of_many(user_token)
    reply = await _get(
        'me/accounts', {'fields': 'id,name,category,access_token,tasks', 'limit': 200}, user_token
    )
    if _failed(reply):
        return None, _fmt(reply)
    return (reply or {}).get('data') or [], None


async def _pages_of_many(tokens):
    collected, seen_ids, first_problem = [], set(), None
    for one_token in tokens:
        pages, problem = await _pages(one_token)
        if problem:
            first_problem = first_problem or problem
            continue
        for page in pages or []:
            key = str(page.get('id'))
            if key in seen_ids:
                continue
            seen_ids.add(key)
            collected.append(page)
    if first_problem and not collected:
        return None, first_problem
    return collected, None


def _page_choices(pages):
    return ', '.join(f'{page.get("name")} ({page.get("id")})' for page in pages)


def _picked(page):
    return page.get('id'), page.get('access_token'), page.get('name'), None


async def _resolve_page(args, user_token):
    """Choose the Page to act on. Returns (page_id, page_token, page_name, error).

    `page_id` or `page` (part of the name) in args picks one; with nothing given, a single Page
    is taken as is, and several Pages give an error that lists them so the owner can choose."""
    pages, problem = await _pages(user_token)
    if problem:
        return _no_page(problem)
    if not pages:
        return _no_page(
            'ERROR: Không thấy Trang nào bạn quản lý. Kiểm tra: bạn là Admin của Trang, '
            'và khi đăng nhập Facebook đã TICK chọn Trang đó cho app.'
        )
    opts = args or {}
    wanted = str(opts.get('page_id') or opts.get('page') or '').strip()
    listing = _page_choices(pages)
    if not wanted:
        if len(pages) == 1:
            return _picked(pages[0])
        return _no_page(
            f'ERROR: Bạn có nhiều Trang, cần chỉ rõ page_id hoặc page (tên). Trang: {listing}'
        )
    needle = wanted.lower()
    for page in pages:
        if str(page.get('id')) == wanted or needle in str(page.get('name', '')).lower():
            return _picked(page)
    return _no_page(f"ERROR: Không khớp Trang '{wanted}'. Trang bạn có: {listing}")


def _no_page(message):
    return None, None, None, message


def _page_from_post(args, post_id):
    """A post id looks like <page id>_<post id>: when no Page was named, aim at that Page."""
    if args.get('page_id') or args.get('page') or '_' not in post_id:
        return args
    return {**args, 'page_id': post_id.split('_', 1)[0]}


def _clamped_limit(args, fallback):
    try:
        asked = int(args.get('limit') or fallback)
    except (TypeError, ValueError):
        return fallback
    return min(100, max(1, asked))


# ---------------------------------------------------------------------------------------------
# Reading tools
# ---------------------------------------------------------------------------------------------


async def _list(args, ctx):
    token, problem = await _need_token()
    if problem:
        return problem
    pages, problem = await _pages(token)
    if problem:
        return problem
    # Page tokens stay inside the plugin: only the harmless fields go out.
    visible = [
        {key: page.get(key) for key in ('id', 'name', 'category', 'tasks')} for page in pages
    ]
    return _dump(visible)


async def _posts(args, ctx):
    token, problem = await _need_token()
    if problem:
        return problem
    page_id, page_token, _name, problem = await _resolve_page(args, token)
    if problem:
        return problem
    fields = 'id,message,story,created_time,permalink_url,comments.summary(true).limit(0)'
    query = {'fields': fields, 'limit': _clamped_limit(args or {}, 10)}
    return _fmt(await _get(f'{page_id}/feed', query, page_token))


async def _comments(args, ctx):
    token, problem = await _need_token()
    if problem:
        return problem
    opts = args or {}
    target = str(opts.get('post_id') or opts.get('object_id') or '').strip()
    if not target:
        return "ERROR: thiếu 'post_id' (id bài cần đọc bình luận; lấy từ fb_page_posts)."
    opts = _page_from_post(opts, target)
    _pid, page_token, _name, problem = await _resolve_page(opts, token)
    if problem:
        return problem
    query = {
        'fields': 'id,from,message,created_time,like_count',
        'order': 'reverse_chronological',
        'limit': _clamped_limit(opts, 25),
    }
    return _fmt(await _get(f'{target}/comments', query, page_token))


async def _scheduled(args, ctx):
    """Posts parked in the Page's own scheduled list (Business Suite calendar), soonest first."""
    token, problem = await _need_token()
    if problem:
        return problem
    page_id, page_token, page_name, problem = await _resolve_page(args, token)
    if problem:
        return problem
    query = {
        'fields': 'id,message,scheduled_publish_time,created_time,permalink_url',
        'limit': _clamped_limit(args or {}, 25),
    }
    reply = await _get(f'{page_id}/scheduled_posts', query, page_token)
    if _failed(reply):
        return _fmt(reply)
    waiting = []
    for item in (reply or {}).get('data') or []:
        if isinstance(item, dict):
            waiting.append(_with_local_time(item))

    def soonest(row):
        when = row.get('scheduled_publish_time')
        return when if isinstance(when, int) else 0

    waiting.sort(key=soonest)
    return _fmt({'page': page_name, 'count': len(waiting), 'data': waiting})


def _with_local_time(item):
    row = dict(item)
    raw_when = item.get('scheduled_publish_time')
    try:
        row['scheduled_publish_time'] = int(float(raw_when))
        row['scheduled_for'] = _local_text(raw_when)
    except (TypeError, ValueError):
        pass
    return row


# ---------------------------------------------------------------------------------------------
# Insights (read only)
# ---------------------------------------------------------------------------------------------
# The Messenger card has offered an optional read_insights tick for a long time while no tool
# used it, so reports could not tell how a Page or post performed. Same Page token as every
# other tool. Meta retires metric names now and then (the "views" rename of Nov 2025), so when a
# batch is refused each metric is asked alone and whatever still works is returned, with the
# refused names listed.
PAGE_METRICS = (
    'page_media_view',
    'page_total_media_view_unique',
    'page_post_engagements',
    'page_follows',
)
POST_METRICS = (
    'post_media_view',
    'post_total_media_view_unique',
    'post_clicks',
    'post_reactions_by_type_total',
)
INSIGHT_PERIODS = ('day', 'week', 'days_28', 'lifetime')
MAX_METRICS = 10
MAX_RANGE_DAYS = 90
_METRIC_RE = re.compile(r'^[a-z][a-z0-9_]{1,63}$')
_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
INSIGHTS_HINT = (
    'Hint: the Page needs the read_insights permission. Tell the owner: Connections page, '
    'Facebook Messenger card, Connect, tick "Read post insights", then Log in with Facebook again.'
)


def _insight_metrics(args, default):
    """Metric names asked for (list or comma text), validated, deduplicated, capped at 10."""
    asked = (args or {}).get('metrics')
    if isinstance(asked, str):
        asked = asked.split(',')
    names = []
    for item in asked or []:
        name = str(item).strip()
        if name:
            names.append(name.lower())
    invalid = [name for name in names if not _METRIC_RE.match(name)]
    if invalid:
        return None, 'ERROR: invalid metric name: ' + ', '.join(invalid[:5])
    unique = list(dict.fromkeys(names))[:MAX_METRICS]
    return unique or list(default), None


def _insight_range(args):
    """(since, until) as YYYY-MM-DD, by default the 28 days up to today, plus an error text."""
    from datetime import date, timedelta

    opts = args or {}
    try:
        end = date.fromisoformat(str(opts['until'])) if opts.get('until') else date.today()
        if opts.get('since'):
            start = date.fromisoformat(str(opts['since']))
        else:
            start = end - timedelta(days=28)
    except ValueError:
        return None, None, 'ERROR: since and until must be YYYY-MM-DD.'
    if start > end:
        return None, None, 'ERROR: since must be before until.'
    if (end - start).days > MAX_RANGE_DAYS:
        too_long = f'ERROR: Meta returns at most {MAX_RANGE_DAYS} days per call; split the range.'
        return None, None, too_long
    return start.isoformat(), end.isoformat(), None


def _compact_insights(d):
    rows = []
    for metric in (d or {}).get('data') or []:
        if not isinstance(metric, dict):
            continue
        points = [
            {'end_time': point.get('end_time'), 'value': point.get('value')}
            for point in metric.get('values') or []
            if isinstance(point, dict)
        ]
        rows.append(
            {
                'metric': metric.get('name'),
                'period': metric.get('period'),
                'title': metric.get('title'),
                'values': points,
            }
        )
    return rows


async def _read_insights(obj, metrics, params, token):
    """Ask <obj>/insights for all metrics at once, falling back to one by one when refused.

    Returns (rows, refused metric names, error reply or None)."""
    path = f'{obj}/insights'
    together = await _get(path, {**params, 'metric': ','.join(metrics)}, token)
    if not _failed(together):
        return _compact_insights(together), [], None
    if len(metrics) == 1:
        return [], [], together
    rows, refused, last_problem = [], [], together
    for name in metrics:
        alone = await _get(path, {**params, 'metric': name}, token)
        if _failed(alone):
            refused.append(name)
            last_problem = alone
            continue
        rows.extend(_compact_insights(alone))
    return rows, refused, None if rows else last_problem


def _insights_error(d):
    text = _fmt(d)
    problem = d.get('error') if isinstance(d, dict) else None
    code = str(problem.get('code')) if isinstance(problem, dict) else ''
    about_permission = 'read_insights' in text or 'permission' in text.lower()
    if code in ('10', '200') or about_permission:
        # Swap the posting hint _fmt may have added for the one about insights.
        text = text.split(' (Gợi ý:')[0] + ' (' + INSIGHTS_HINT + ')'
    return text


async def _insights(args, ctx):
    token, problem = await _need_token()
    if problem:
        return problem
    opts = dict(args or {})
    post_id = str(opts.get('post_id') or '').strip()
    if post_id:
        opts = _page_from_post(opts, post_id)
    metrics, problem = _insight_metrics(opts, POST_METRICS if post_id else PAGE_METRICS)
    if problem:
        return problem
    page_id, page_token, page_name, problem = await _resolve_page(opts, token)
    if problem:
        return problem
    if post_id:
        window = {'period': 'lifetime'}
    else:
        period = str(opts.get('period') or 'day').strip().lower()
        if period not in INSIGHT_PERIODS:
            return 'ERROR: period must be one of: ' + ', '.join(INSIGHT_PERIODS)
        since, until, problem = _insight_range(opts)
        if problem:
            return problem
        window = {'period': period, 'since': since, 'until': until}
    target = post_id or page_id
    rows, refused, failure = await _read_insights(target, metrics, window, page_token)
    if failure is not None:
        return _insights_error(failure)
    from graph_output import sanitize_graph_output

    report = {'page': {'id': page_id, 'name': page_name}, 'object': target}
    report.update(window)
    report['metrics'] = rows
    if refused:
        report['refused_metrics'] = refused
        report['note'] = (
            'Meta refused these metrics (deprecated, misspelled, or not available for this '
            'object); the other metrics are valid.'
        )
    return _dump(sanitize_graph_output(report))


# ---------------------------------------------------------------------------------------------
# Media files: only from the vault or the chat upload area
# ---------------------------------------------------------------------------------------------


def _media_roots(cctx):
    """Folders a media file may come from: the working vault, and STATE_DIR/.staging where
    pictures and videos pasted into the dashboard chat are dropped. A file there was just sent
    by the owner, so posting it is fine; nothing else on the machine is reachable. Telegram
    uploads already land in <vault>/inbox/telegram, which the first root covers."""
    from pathlib import Path

    allowed = []
    vault = getattr(cctx, 'vault_root', None)
    if vault:
        try:
            allowed.append(Path(vault).resolve())
        except OSError:
            pass
    try:
        from config import STATE_DIR

        allowed.append((Path(STATE_DIR) / '.staging').resolve())
    except Exception:
        pass
    return allowed


def _inside(candidate, root):
    # Plain text prefix test, as the media check has always worked.
    return str(candidate).startswith(str(root))


def _resolve_media(reference, cctx):
    """A media reference -> (url, path, error), with exactly one of url/path set on success.

    http(s) links pass through. A relative path is tried under each allowed root in turn; an
    absolute one must sit inside one of them. Anything outside is refused: the plugin may run
    with full rights, but that is no reason to let it publish arbitrary files from the disk."""
    from pathlib import Path

    reference = str(reference or '').strip()
    if not reference:
        return None, None, 'ERROR: thiếu đường dẫn file hoặc URL http(s) của media.'
    if reference.startswith(('http://', 'https://')):
        return reference, None, None
    allowed_roots = _media_roots(cctx)
    if not allowed_roots:
        return None, None, 'ERROR: không xác định được vault/vùng nhận file để tìm media.'
    try:
        given = Path(reference)
        if given.is_absolute():
            candidates = [(given.resolve(), root) for root in allowed_roots]
        else:
            candidates = [((root / reference).resolve(), root) for root in allowed_roots]
        for found, root in candidates:
            if _inside(found, root) and found.is_file():
                return None, found, None
    except OSError as exc:
        return None, None, f'ERROR: không đọc được đường dẫn ({type(exc).__name__}).'
    missing = (
        f"ERROR: không thấy '{reference}' trong vault hay vùng nhận file của chat. "
        'File phải nằm trong vault, hoặc là file vừa gửi qua khung chat/Telegram.'
    )
    return None, None, missing


async def _post_multipart(path_in_graph, files, data, token, base=GRAPH, timeout=900):
    """Multipart POST. `files` maps form field -> local path; with no files only the form goes
    (for instance a video given by file_url together with its cover image)."""
    import mimetypes
    from contextlib import ExitStack
    from pathlib import Path

    import httpx

    form = dict(data or {})
    form['access_token'] = token
    try:
        with ExitStack() as opened:
            uploads = {}
            for field, file_path in (files or {}).items():
                kind = mimetypes.guess_type(str(file_path))[0] or 'application/octet-stream'
                handle = opened.enter_context(open(file_path, 'rb'))
                uploads[field] = (Path(file_path).name, handle, kind)
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(
                    _graph_url(path_in_graph, base), data=form, files=uploads or None
                )
        return _as_json(response)
    except Exception as exc:
        return _crash(exc)


async def _post_file(path_in_graph, file_path, data, token, base=GRAPH, timeout=900):
    """Upload one real file as `source` (videos pass base=GRAPH_VIDEO; long timeout)."""
    return await _post_multipart(
        path_in_graph, {'source': file_path}, data, token, base=base, timeout=timeout
    )


# ---------------------------------------------------------------------------------------------
# Publishing tools
# ---------------------------------------------------------------------------------------------


async def _publish(args, ctx):
    token, problem = await _need_token()
    if problem:
        return problem
    opts = args or {}
    text = str(opts.get('message') or '').strip()
    link = str(opts.get('link') or '').strip()
    if not (text or link):
        return "ERROR: cần 'message' (nội dung bài) hoặc 'link'."
    when, problem = _parse_schedule(opts)
    if problem:
        return problem
    page_id, page_token, page_name, problem = await _resolve_page(opts, token)
    if problem:
        return problem
    form = {key: value for key, value in (('message', text), ('link', link)) if value}
    if when:
        form.update(_schedule_fields(when))
    reply = await _post(f'{page_id}/feed', form, page_token)
    if _failed(reply):
        return _fmt(reply)
    answer = {'ok': True, 'page': page_name, 'post_id': _field(reply, 'id')}
    return _dump(_scheduled_result(answer, when))


async def _publish_photo(args, cctx):
    token, problem = await _need_token()
    if problem:
        return problem
    opts = args or {}
    url, path, problem = _resolve_media(opts.get('photo') or opts.get('image') or '', cctx)
    if problem:
        return problem
    when, problem = _parse_schedule(opts)
    if problem:
        return problem
    page_id, page_token, page_name, problem = await _resolve_page(opts, token)
    if problem:
        return problem
    caption = str(opts.get('message') or opts.get('caption') or '').strip()
    if when:
        # Meta's documented way to schedule a photo: a /feed post carrying it, an album of one.
        media_id, problem = await _upload_unpublished(
            page_id, page_token, url, path, temporary=True
        )
        if problem:
            return problem
        return await _feed_with_media(page_id, page_token, page_name, [media_id], caption, when)
    form = {'caption': caption} if caption else {}
    if url:
        reply = await _post(f'{page_id}/photos', {**form, 'url': url}, page_token)
    else:
        reply = await _post_file(f'{page_id}/photos', path, form, page_token)
    if _failed(reply):
        return _fmt(reply)
    return _dump(
        {
            'ok': True,
            'page': page_name,
            'photo_id': _field(reply, 'id'),
            'post_id': _field(reply, 'post_id'),
        }
    )


async def _publish_album(args, cctx):
    """Several pictures as ONE post: each is uploaded unpublished to get its id, then a single
    /feed post attaches them all (attached_media). Meta allows at most 10 per post."""
    token, problem = await _need_token()
    if problem:
        return problem
    opts = args or {}
    refs = opts.get('photos') or []
    if isinstance(refs, str):  # models often send one comma separated string
        refs = [part.strip() for part in refs.split(',') if part.strip()]
    if len(refs) < 2:
        return "ERROR: album cần ít nhất 2 ảnh trong 'photos' (1 ảnh thì dùng fb_page_photo)."
    if len(refs) > 10:
        return (
            f'ERROR: Meta cho tối đa 10 ảnh một bài, đang có {len(refs)}. '
            'Bớt lại hoặc chia 2 bài.'
        )
    when, problem = _parse_schedule(opts)
    if problem:
        return problem
    page_id, page_token, page_name, problem = await _resolve_page(opts, token)
    if problem:
        return problem
    uploaded = []
    for number, item in enumerate(refs, start=1):
        url, path, problem = _resolve_media(item, cctx)
        if problem:
            return f'{problem} (ảnh thứ {number}: {str(item)[:80]})'
        media_id, problem = await _upload_unpublished(
            page_id, page_token, url, path, temporary=bool(when)
        )
        if problem:
            return f'{problem} (ảnh thứ {number})'
        uploaded.append(media_id)
    caption = str(opts.get('message') or '').strip()
    return await _feed_with_media(page_id, page_token, page_name, uploaded, caption, when)


async def _upload_unpublished(pid, ptok, url, path, temporary=False):
    """Upload a picture without posting it -> (photo id, None) or (None, 'ERROR: ...').

    temporary=True is for pictures of a scheduled post: Meta demands it there and throws an
    unused one away after roughly a day."""
    form = {'published': 'false'}
    if temporary:
        form['temporary'] = 'true'
    if url:
        reply = await _post(f'{pid}/photos', {**form, 'url': url}, ptok)
    else:
        reply = await _post_file(f'{pid}/photos', path, form, ptok)
    if _failed(reply):
        return None, _fmt(reply)
    media_id = _field(reply or {}, 'id')
    if media_id:
        return media_id, None
    return None, 'ERROR: Facebook không trả id cho ảnh.'


async def _feed_with_media(pid, ptok, pname, media_ids, msg, ts=None):
    """A single /feed post holding the uploaded pictures, now or scheduled for `ts`."""
    form = {'message': msg} if msg else {}
    for index, media_id in enumerate(media_ids):
        form[f'attached_media[{index}]'] = json.dumps({'media_fbid': media_id})
    if ts:
        form.update(_schedule_fields(ts))
    reply = await _post(f'{pid}/feed', form, ptok)
    if _failed(reply):
        return _fmt(reply)
    answer = {'ok': True, 'page': pname, 'photos': len(media_ids), 'post_id': _field(reply, 'id')}
    return _dump(_scheduled_result(answer, ts))


# Video cover: an uploaded image up to 10MB (Meta's limit for video thumbnails).
THUMB_MAX_BYTES = 10 * 1024 * 1024
THUMB_EXTS = ('.jpg', '.jpeg', '.png')
# Reels go through rupload, pinned to the same API version as GRAPH.
RUPLOAD = 'https://rupload.facebook.com/video-upload/' + GRAPH.rsplit('/', 1)[-1]
RUPLOAD_CHUNK = 1024 * 1024


async def _file_chunks(path, size=RUPLOAD_CHUNK):
    """Yield the file 1MB at a time, read in a worker thread, so a large Reel is never held in
    memory at once and the event loop is not blocked."""
    import asyncio

    with open(path, 'rb') as stream:
        piece = await asyncio.to_thread(stream.read, size)
        while piece:
            yield piece
            piece = await asyncio.to_thread(stream.read, size)


def _resolve_thumb(cover_ref, cctx):
    """Video cover -> (path, error). Must be a .jpg/.png file in the same allowed roots as media;
    an empty reference simply means no cover."""
    cover_ref = str(cover_ref or '').strip()
    if not cover_ref:
        return None, None
    if cover_ref.startswith(('http://', 'https://')):
        return None, (
            'ERROR: thumbnail phải là file ảnh trong vault (Facebook nhận ảnh bìa dạng file '
            'tải lên, không nhận link).'
        )
    _url, path, problem = _resolve_media(cover_ref, cctx)
    if problem:
        return None, problem
    if path.suffix.lower() not in THUMB_EXTS:
        return None, 'ERROR: thumbnail phải là ảnh .jpg hoặc .png.'
    if path.stat().st_size > THUMB_MAX_BYTES:
        return None, 'ERROR: thumbnail quá 10MB (giới hạn của Facebook). Hãy xuất .jpg nhẹ hơn.'
    return path, None


async def _rupload(video_id, path, url, token):
    """Second Reels step: hand the video to rupload, by file_url header or as a streamed body."""
    import httpx

    headers = {'Authorization': f'OAuth {token}'}
    target = f'{RUPLOAD}/{video_id}'
    try:
        async with httpx.AsyncClient(timeout=900) as client:
            if url:
                headers['file_url'] = url
                response = await client.post(target, headers=headers)
            else:
                total = str(path.stat().st_size)
                headers.update({'offset': '0', 'file_size': total, 'Content-Length': total})
                response = await client.post(target, content=_file_chunks(path), headers=headers)
        return _as_json(response)
    except Exception as exc:
        return _crash(exc)


async def _set_thumb(video_id, thumb, ptok):
    """Make `thumb` the preferred cover of a video the Page owns. None on success, else text."""
    reply = await _post_file(
        f'{video_id}/thumbnails', thumb, {'is_preferred': 'true'}, ptok, base=GRAPH
    )
    return _fmt(reply) if _failed(reply) else None


async def _publish_reel(pid, ptok, pname, url, path, thumb, desc, title):
    """Reels flow: open an upload, rupload the video, set the cover, finish as PUBLISHED."""
    opened = await _post(f'{pid}/video_reels', {'upload_phase': 'start'}, ptok)
    if _failed(opened):
        return _fmt(opened)
    video_id = (opened or {}).get('video_id')
    if not video_id:
        return 'ERROR: Facebook không trả video_id khi mở phiên tải Reel.'
    sent = await _rupload(video_id, path, url, ptok)
    if not (isinstance(sent, dict) and sent.get('success') and not sent.get('error')):
        if not _failed(sent):
            sent = {'error': {'message': f'tải video Reel lên lỗi: {sent}'}}
        return _fmt(sent)
    cover_problem = await _set_thumb(video_id, thumb, ptok) if thumb else None
    finish = {'upload_phase': 'finish', 'video_id': video_id, 'video_state': 'PUBLISHED'}
    finish.update({key: value for key, value in (('description', desc), ('title', title)) if value})
    done = await _post(f'{pid}/video_reels', finish, ptok)
    if _failed(done):
        return _fmt(done)
    if thumb and cover_problem:
        # While Meta is still processing the video the cover can be rejected; try once more now.
        cover_problem = await _set_thumb(video_id, thumb, ptok)
    answer = {
        'ok': True,
        'page': pname,
        'kind': 'reel',
        'video_id': video_id,
        'note': 'Reel xử lý nền vài phút rồi mới hiện trên Trang.',
    }
    if thumb:
        answer['thumbnail'] = f'chưa gắn được: {cover_problem}' if cover_problem else 'đã gắn'
    return _dump(answer)


async def _publish_video(args, cctx):
    token, problem = await _need_token()
    if problem:
        return problem
    opts = args or {}
    url, path, problem = _resolve_media(opts.get('video') or '', cctx)
    if problem:
        return problem
    thumb, problem = _resolve_thumb(opts.get('thumbnail') or opts.get('thumb') or '', cctx)
    if problem:
        return problem
    page_id, page_token, page_name, problem = await _resolve_page(opts, token)
    if problem:
        return problem
    desc = str(opts.get('message') or opts.get('description') or '').strip()
    title = str(opts.get('title') or '').strip()
    if opts.get('reel') in (True, 'true', '1', 1):
        return await _publish_reel(page_id, page_token, page_name, url, path, thumb, desc, title)
    form = {key: value for key, value in (('description', desc), ('title', title)) if value}
    endpoint = f'{page_id}/videos'
    if url:
        form['file_url'] = url
        if thumb:
            reply = await _post_multipart(
                endpoint, {'thumb': thumb}, form, page_token, base=GRAPH_VIDEO
            )
        else:
            reply = await _post(endpoint, form, page_token)
    elif thumb:
        reply = await _post_multipart(
            endpoint, {'source': path, 'thumb': thumb}, form, page_token, base=GRAPH_VIDEO
        )
    else:
        reply = await _post_file(endpoint, path, form, page_token, base=GRAPH_VIDEO)
    if _failed(reply):
        return _fmt(reply)
    answer = {
        'ok': True,
        'page': page_name,
        'video_id': _field(reply, 'id'),
        'note': 'Video Facebook xử lý nền vài phút rồi mới hiện trên Trang.',
    }
    if thumb:
        answer['thumbnail'] = 'đã gửi kèm'
    return _dump(answer)


def _odd_reply(reply):
    return 'Facebook trả về khác thường: ' + str(reply)[:120]


async def _edit_post(args, cctx):
    """Replace the TEXT of a published post. Meta lets only the message change; attached
    pictures or video stay (changing them means delete and post again, never done silently)."""
    token, problem = await _need_token()
    if problem:
        return problem
    opts = args or {}
    post_id = str(opts.get('post_id') or '').strip()
    text = str(opts.get('message') or '').strip()
    if not post_id:
        return "ERROR: thiếu 'post_id' (id bài cần sửa, lấy từ fb_page_posts)."
    if not text:
        return "ERROR: thiếu 'message' (nội dung MỚI thay cho nội dung cũ)."
    opts = _page_from_post(opts, post_id)
    _pid, page_token, page_name, problem = await _resolve_page(opts, token)
    if problem:
        return problem
    reply = await _post(post_id, {'message': text}, page_token)
    if _failed(reply):
        return _fmt(reply)
    ok = isinstance(reply, dict) and bool(reply.get('success') is True or reply.get('id'))
    return _dump(
        {'ok': ok, 'page': page_name, 'post_id': post_id, 'note': '' if ok else _odd_reply(reply)}
    )


async def _delete_post(args, cctx):
    """Remove a Page post for good: Page posts have no trash, so this cannot be undone. The post
    is fetched first, both to prove it exists on this Page and to hand its text back, so the
    owner can compare it and paste it again after a mistake."""
    token, problem = await _need_token()
    if problem:
        return problem
    opts = args or {}
    post_id = str(opts.get('post_id') or '').strip()
    if not post_id:
        return "ERROR: thiếu 'post_id' (id bài cần xoá, lấy từ fb_page_posts)."
    opts = _page_from_post(opts, post_id)
    _pid, page_token, page_name, problem = await _resolve_page(opts, token)
    if problem:
        return problem
    before = await _get(post_id, {'fields': 'id,message,created_time,permalink_url'}, page_token)
    if _failed(before):
        # Missing or belongs elsewhere: stop here, nothing has been removed.
        return _fmt(before)
    reply = await _delete(post_id, page_token)
    if _failed(reply):
        return _fmt(reply)
    ok = isinstance(reply, dict) and reply.get('success') is True
    old_text = str((before or {}).get('message') or '')
    if len(old_text) > 300:
        old_text = old_text[:300] + '…'
    return _dump(
        {
            'ok': ok,
            'page': page_name,
            'post_id': post_id,
            'noi_dung_da_xoa': old_text,
            'created_time': (before or {}).get('created_time'),
            'note': 'Đã xoá hẳn, KHÔNG khôi phục được.' if ok else _odd_reply(reply),
        }
    )


async def _reply(args, ctx):
    token, problem = await _need_token()
    if problem:
        return problem
    opts = args or {}
    target = opts.get('comment_id') or opts.get('object_id') or opts.get('post_id') or ''
    target = str(target).strip()
    text = str(opts.get('message') or '').strip()
    if not target:
        return (
            "ERROR: thiếu 'comment_id' (bình luận cần trả lời) hoặc 'post_id' "
            '(để bình luận vào bài).'
        )
    if not text:
        return "ERROR: thiếu 'message' (nội dung trả lời)."
    _pid, page_token, page_name, problem = await _resolve_page(opts, token)
    if problem:
        return problem
    reply = await _post(f'{target}/comments', {'message': text}, page_token)
    if _failed(reply):
        return _fmt(reply)
    return _dump({'ok': True, 'page': page_name, 'reply_id': _field(reply, 'id')})


# ---------------------------------------------------------------------------------------------
# Tool registration
# ---------------------------------------------------------------------------------------------


def _text(description):
    return {'type': 'string', 'description': description}


def _schema(properties, required=None):
    schema = {'type': 'object', 'properties': properties}
    if required:
        schema['required'] = list(required)
    return schema


_PAGE_ID_SINGLE = _text('id Trang (bỏ trống nếu chỉ có 1 Trang)')
_PAGE_BY_NAME = _text('tên Trang (thay cho page_id)')
_PAGE_OPTIONAL = _text('tên Trang (tuỳ chọn)')
_SCHEDULE_AT = _text(
    'Hẹn giờ đăng (tuỳ chọn): 2026-11-25T09:00 theo múi giờ của bạn, hoặc Unix time. '
    'Ít nhất 10 phút nữa. Bỏ trống = đăng ngay'
)


def _tool_table():
    """(name, min_mode, handler, description, schema) of every tool, in registration order."""
    pick_page = {'page_id': _PAGE_ID_SINGLE, 'page': _PAGE_BY_NAME}
    return [
        (
            'fb_pages_list',
            'readonly',
            _list,
            'Liệt kê các Trang/Fanpage Facebook bạn quản lý (id, tên, hạng mục, quyền). '
            'Gọi đầu tiên để lấy id/tên Trang cho các tool khác. KHÔNG lộ token của Trang.',
            _schema({}),
        ),
        (
            'fb_page_posts',
            'readonly',
            _posts,
            'Đọc các bài GẦN ĐÂY trên một Trang của bạn (id bài, nội dung, thời gian, link, '
            'số bình luận). Bỏ trống page nếu chỉ có 1 Trang; nhiều Trang thì truyền page_id '
            'hoặc page (tên).',
            _schema(
                {
                    **pick_page,
                    'limit': {'type': 'integer', 'description': 'Số bài tối đa (mặc định 10)'},
                }
            ),
        ),
        (
            'fb_page_comments',
            'readonly',
            _comments,
            'Đọc bình luận của MỘT bài trên Trang (người bình luận, nội dung, thời gian). '
            'Cần post_id lấy từ fb_page_posts. Trang tự suy từ post_id; nhiều Trang thì '
            'truyền thêm page_id/page nếu cần.',
            _schema(
                {
                    'post_id': _text('id bài cần đọc bình luận (từ fb_page_posts)'),
                    'page_id': _text('id Trang (thường không cần, suy từ post_id)'),
                    'page': _PAGE_OPTIONAL,
                    'limit': {
                        'type': 'integer',
                        'description': 'Số bình luận tối đa (mặc định 25)',
                    },
                },
                ['post_id'],
            ),
        ),
        (
            'fb_page_scheduled',
            'readonly',
            _scheduled,
            'Đọc các bài ĐANG CHỜ ĐĂNG (đã hẹn giờ) trong lịch của một Trang: id bài, nội '
            'dung, giờ sẽ đăng. Dùng để đối chiếu lịch đăng hay tìm post_id cần huỷ '
            '(fb_page_delete) hoặc sửa chữ (fb_page_edit). Bỏ trống page nếu chỉ có 1 Trang.',
            _schema(
                {
                    **pick_page,
                    'limit': {'type': 'integer', 'description': 'Số bài tối đa (mặc định 25)'},
                }
            ),
        ),
        (
            'fb_page_insights',
            'readonly',
            _insights,
            'Read INSIGHTS of a Facebook Page or of one post: views, viewers, engagement, '
            'follows, clicks, reactions. Without post_id: Page metrics per day/week/28 days '
            'between since and until (default the last 28 days, at most 90). With post_id '
            "(from fb_page_posts): that post's lifetime metrics. `metrics` picks other Graph "
            'API metric names. Needs the read_insights permission (the "Read post insights" '
            'tick when connecting the Page on the Facebook Messenger card). Read only.',
            _schema(
                {
                    'page_id': _text('Page id (leave empty with a single Page)'),
                    'page': _text('Page name (instead of page_id)'),
                    'post_id': _text("Post id (from fb_page_posts) for that post's insights"),
                    'metrics': {
                        'type': 'array',
                        'items': {'type': 'string'},
                        'description': 'Graph API metric names (up to 10). Empty = the default set',
                    },
                    'period': {
                        'type': 'string',
                        'enum': list(INSIGHT_PERIODS),
                        'description': 'Page insights only: day (default), week, days_28, lifetime',
                    },
                    'since': _text('Start date YYYY-MM-DD (Page insights)'),
                    'until': _text('End date YYYY-MM-DD (Page insights)'),
                }
            ),
        ),
        (
            'fb_page_post',
            'full',
            _publish,
            'ĐĂNG một bài lên Trang của bạn - hành động THẬT, công khai. Cần message (nội '
            'dung) và/hoặc link. schedule_at = hẹn giờ: bài nằm trong lịch của Trang (Meta '
            'Business Suite) tới giờ đó. Bỏ trống page nếu chỉ có 1 Trang; nhiều Trang thì '
            'truyền page_id/page.',
            _schema(
                {
                    'message': _text('Nội dung bài đăng'),
                    'link': _text('Link đính kèm (tuỳ chọn)'),
                    'schedule_at': _SCHEDULE_AT,
                    **pick_page,
                }
            ),
        ),
        (
            'fb_page_photo',
            'full',
            _publish_photo,
            'ĐĂNG ẢNH lên Trang của bạn - hành động THẬT, công khai. photo = đường dẫn file '
            'ảnh trong vault (vd attachments/anh.jpg) hoặc URL http(s). message = caption tuỳ '
            'chọn. schedule_at = hẹn giờ đăng (vào lịch của Trang). Bỏ trống page nếu chỉ có '
            '1 Trang.',
            _schema(
                {
                    'photo': _text('Đường dẫn ảnh trong vault hoặc URL http(s)'),
                    'message': _text('Caption cho ảnh (tuỳ chọn)'),
                    'schedule_at': _SCHEDULE_AT,
                    **pick_page,
                },
                ['photo'],
            ),
        ),
        (
            'fb_page_album',
            'full',
            _publish_album,
            'ĐĂNG ALBUM: nhiều ảnh (2-10) gom vào MỘT bài trên Trang - hành động THẬT, công '
            'khai. photos = danh sách đường dẫn ảnh trong vault hoặc URL http(s). message = '
            'caption chung. schedule_at = hẹn giờ đăng (vào lịch của Trang). Một ảnh thì dùng '
            'fb_page_photo.',
            _schema(
                {
                    'photos': {
                        'type': 'array',
                        'items': {'type': 'string'},
                        'description': '2-10 ảnh: đường dẫn trong vault hoặc URL http(s)',
                    },
                    'message': _text('Caption chung của album (tuỳ chọn)'),
                    'schedule_at': _SCHEDULE_AT,
                    **pick_page,
                },
                ['photos'],
            ),
        ),
        (
            'fb_page_edit',
            'full',
            _edit_post,
            'SỬA nội dung chữ của một bài ĐÃ ĐĂNG trên Trang - hành động THẬT. Cần post_id '
            '(từ fb_page_posts) và message MỚI thay toàn bộ nội dung cũ. Meta không cho đổi '
            'ảnh/video đã đính kèm, chỉ đổi được chữ - muốn đổi ảnh thì đăng bài mới rồi '
            'fb_page_delete bài cũ.',
            _schema(
                {
                    'post_id': _text('id bài cần sửa (từ fb_page_posts)'),
                    'message': _text('Nội dung MỚI thay cho nội dung cũ'),
                    'page_id': _text('id Trang (thường tự suy từ post_id)'),
                    'page': _PAGE_OPTIONAL,
                },
                ['post_id', 'message'],
            ),
        ),
        (
            'fb_page_video',
            'full',
            _publish_video,
            'ĐĂNG VIDEO lên Trang của bạn - hành động THẬT, công khai. video = đường dẫn file '
            'video trong vault hoặc URL http(s) (tối đa cỡ 1GB). message = mô tả, title = '
            'tiêu đề, thumbnail = ảnh bìa .jpg/.png trong vault (tối đa 10MB, cùng tỉ lệ với '
            'video), đều tuỳ chọn. reel=true đăng dạng Reels (video dọc 9:16, 3-90 giây). '
            'Facebook xử lý nền vài phút mới hiện bài. Bỏ trống page nếu chỉ có 1 Trang.',
            _schema(
                {
                    'video': _text('Đường dẫn video trong vault hoặc URL http(s)'),
                    'thumbnail': _text(
                        'Ảnh bìa .jpg/.png trong vault, hiện mặc định khi video lên (tuỳ chọn)'
                    ),
                    'reel': {
                        'type': 'boolean',
                        'description': 'true = đăng dạng Reels (video dọc 3-90 giây)',
                    },
                    'message': _text('Mô tả video (tuỳ chọn)'),
                    'title': _text('Tiêu đề video (tuỳ chọn)'),
                    **pick_page,
                },
                ['video'],
            ),
        ),
        (
            'fb_page_delete',
            'full',
            _delete_post,
            'XOÁ HẲN một bài đã đăng trên Trang - hành động THẬT, KHÔNG HOÀN TÁC ĐƯỢC (Trang '
            'không có thùng rác). Cần post_id từ fb_page_posts. CHỈ gọi khi người dùng nói rõ '
            "muốn xoá đúng bài đó; đừng tự xoá để 'dọn dẹp'. Xoá xong trả lại đoạn nội dung "
            'vừa xoá để đối chiếu.',
            _schema(
                {
                    'post_id': _text('id bài cần xoá (từ fb_page_posts)'),
                    'page_id': _text('id Trang (thường tự suy từ post_id)'),
                    'page': _PAGE_OPTIONAL,
                },
                ['post_id'],
            ),
        ),
        (
            'fb_page_reply',
            'full',
            _reply,
            'TRẢ LỜI một bình luận, hoặc bình luận vào một bài - hành động THẬT, công khai. '
            'Cần message và comment_id (trả lời bình luận) HOẶC post_id (bình luận vào bài). '
            'Nhiều Trang thì truyền page_id/page.',
            _schema(
                {
                    'message': _text('Nội dung trả lời'),
                    'comment_id': _text('id bình luận cần trả lời'),
                    'post_id': _text('id bài (bình luận thẳng vào bài thay vì trả lời 1 comment)'),
                    'page_id': _text('id Trang (khi có nhiều Trang)'),
                    'page': _text('tên Trang (khi có nhiều Trang)'),
                },
                ['message'],
            ),
        ),
    ]


def register(ctx):
    for name, mode, handler, description, schema in _tool_table():
        ctx.register_tool(
            name=name,
            description=description,
            handler=handler,
            schema=schema,
            min_mode=mode,
            check_fn=_check,
        )
