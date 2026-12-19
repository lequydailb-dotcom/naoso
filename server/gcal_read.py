"""Google Calendar events, read only, for the "Mine" tab of the Tasks page (nhiem-vu-spec 6).

Events are fetched through whatever calendar MCP the owner linked on the Connections page: the
Google Calendar connector (`google-calendar`), Google Workspace (`google-workspace`), or a custom
connection whose name mentions a calendar. Nothing here ever writes to the calendar; the page lists
the events beside the owner's appointments and links out to Google for editing.

Servers name their tools and arguments differently, so the listing tool and its time-window
arguments are discovered from the server's own tool list (`inputSchema`). The reply is parsed as
JSON when it is JSON, otherwise as the plain text lines that workspace-mcp prints.
"""

from __future__ import annotations

import json
import re

CONNECTORS = ('google-calendar', 'google-workspace')
TOOL_NAMES = (
    'list_events',
    'get_events',
    'events_list',
    'list_calendar_events',
    'googlecalendar_events_list',
    'googlecalendar_find_event',
    'search_events',
)
MAX_EVENTS = 300

# Argument names seen across calendar servers, most common first, paired with what to put there.
_WINDOW_START = ('timeMin', 'time_min', 'start_time', 'startTime', 'time_start', 'start', 'from')
_WINDOW_START += ('min_time',)
_WINDOW_END = ('timeMax', 'time_max', 'end_time', 'endTime', 'time_end', 'end', 'to', 'max_time')
_CALENDAR_ID = ('calendarId', 'calendar_id')
_LIMIT = ('maxResults', 'max_results', 'limit', 'max_events')
_EXPAND_RECURRING = ('singleEvents', 'single_events')
_ACCOUNT_EMAIL = ('user_google_email', 'userGoogleEmail', 'email')

_READ_VERBS = ('list', 'get', 'search', 'find')
_WRITE_VERBS = ('create', 'update', 'delete', 'insert', 'move', 'patch', 'respond')
_LIST_KEYS = ('items', 'events', 'data', 'results', 'result', 'response_data')
_MAX_DEPTH = 4
_DATE_ONLY = re.compile(r'\d{4}-\d{2}-\d{2}')
_EMBEDDED_JSON = re.compile(r'[\[{][\s\S]*[\]}]')
# One event line from workspace-mcp, for example:
# - "Title" (Starts: 2026-10-31T09:00:00+07:00, Ends: 2026-10-31T10:00:00+07:00) ID: abc | Link: https://...
_TEXT_EVENT = re.compile(
    r'"(?P<t>[^"]+)"\s*\(Starts:\s*(?P<s>[^,]+),\s*Ends:\s*(?P<e>[^)]+)\)'
    r'(?:[^\n]*?ID:\s*(?P<id>[^\s|]+))?(?:[^\n]*?Link:\s*(?P<l>\S+))?'
)


def is_calendar(conn: dict) -> bool:
    kind = conn.get('connector_id')
    if kind != 'custom':
        return kind in CONNECTORS
    described = ' '.join(str(conn.get(field) or '') for field in ('label', 'slug', 'name', 'url'))
    described = described.lower()
    return 'calendar' in described or 'gcal' in described


def _looks_like_reader(name: str) -> bool:
    if 'event' not in name or not any(verb in name for verb in _READ_VERBS):
        return False
    return not any(verb in name for verb in _WRITE_VERBS)


def pick_tool(tools: list) -> dict | None:
    """The event-listing tool: a known name wins, otherwise any read-only tool about events."""
    by_name = {}
    for tool in tools or []:
        if isinstance(tool, dict):
            by_name[str(tool.get('name') or '').lower()] = tool
    known = next((name for name in TOOL_NAMES if name in by_name), None)
    if known is not None:
        return by_name[known]
    return next((tool for name, tool in by_name.items() if _looks_like_reader(name)), None)


def _account_email(conn: dict) -> str:
    env = conn.get('env') or {}
    return env.get('USER_GOOGLE_EMAIL') or env.get('GOOGLE_EMAIL') or ''


def build_args(tool: dict, start_iso: str, end_iso: str, conn: dict) -> dict | None:
    """Fill the listing tool's arguments from its schema; None if a required one stays empty."""
    schema = tool.get('inputSchema') or tool.get('input_schema') or {}
    accepted = schema.get('properties') or {}
    must_have = set(schema.get('required') or [])
    filled: dict = {}

    def slot(names):
        return next((name for name in names if name in accepted), None)

    fixed = (
        (_WINDOW_START, start_iso),
        (_WINDOW_END, end_iso),
        (_CALENDAR_ID, 'primary'),
        (_LIMIT, 100),
        (_EXPAND_RECURRING, True),
    )
    for names, value in fixed:
        chosen = slot(names)
        if chosen is not None:
            filled[chosen] = value
    email_slot = slot(_ACCOUNT_EMAIL)
    if email_slot is not None:
        # Left out entirely when the connection has no account email on record.
        email = _account_email(conn)
        if email:
            filled[email_slot] = email
    return filled if must_have.issubset(filled) else None


def _moment(value) -> tuple[str, bool]:
    """(iso text, is_all_day) for a Google start or end: {"dateTime": ...}, {"date": ...} or text."""
    if isinstance(value, dict):
        moment = value.get('dateTime') or value.get('date_time')
        if moment:
            return str(moment), False
        return (str(value['date']), True) if value.get('date') else ('', False)
    text = str(value or '').strip()
    return text, _DATE_ONLY.fullmatch(text) is not None


def _is_cancelled(item: dict) -> bool:
    return str(item.get('status') or '').lower() == 'cancelled'


def _first_value(item: dict, *keys):
    for key in keys:
        value = item.get(key)
        if value:
            return value
    return None


def _event(e: dict) -> dict | None:
    if not isinstance(e, dict) or _is_cancelled(e):
        return None
    start, all_day = _moment(_first_value(e, 'start', 'start_time', 'startTime'))
    end = _moment(_first_value(e, 'end', 'end_time', 'endTime'))[0]
    title = str(_first_value(e, 'summary', 'title', 'name') or '').strip()
    if not (start and title):
        return None
    ident = _first_value(e, 'id', 'event_id') or f'{start}|{title}'
    link = _first_value(e, 'htmlLink', 'html_link', 'link', 'url') or ''
    return {
        'id': str(ident)[:200],
        'title': title[:300],
        'start': start,
        'end': end,
        'all_day': all_day,
        'location': str(e.get('location') or '')[:300],
        'link': str(link)[:500],
    }


def _holds_events(items: list) -> bool:
    return any(isinstance(item, dict) and ('start' in item or 'summary' in item) for item in items)


def _event_list(node, depth: int = 0):
    """The first list of event-shaped objects inside a decoded reply, searched a few levels deep."""
    if depth > _MAX_DEPTH or not isinstance(node, list | dict):
        return None
    if isinstance(node, dict):
        preferred = [node[key] for key in _LIST_KEYS if key in node]
        children = preferred + [value for value in node.values() if isinstance(value, list | dict)]
    elif _holds_events(node):
        return node
    else:
        children = node
    nested = (_event_list(child, depth + 1) for child in children)
    return next((found for found in nested if found), None)


_UNREADABLE = object()


def _json_or(text: str, fallback):
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001 - anything that is not JSON
        return fallback


def _decode(text: str):
    """The reply as JSON, the first JSON-looking span inside it, or None."""
    whole = _json_or(text, _UNREADABLE)
    if whole is not _UNREADABLE:
        return whole
    span = _EMBEDDED_JSON.search(text)
    return _json_or(span.group(0), None) if span else None


def _text_events(text: str) -> list:
    rows = []
    for hit in _TEXT_EVENT.finditer(text):
        rows.append(
            {
                'summary': hit.group('t'),
                'start': hit.group('s').strip(),
                'end': hit.group('e').strip(),
                'id': hit.group('id') or '',
                'htmlLink': hit.group('l') or '',
            }
        )
    return rows


def parse_events(raw: str) -> list:
    text = str(raw or '').strip()
    decoded = _decode(text)
    candidates = _text_events(text) if decoded is None else (_event_list(decoded) or [])
    parsed = (_event(item) for item in candidates)
    return [event for event in parsed if event][:MAX_EVENTS]


async def _read_one(conn: dict, label: str, pool, spec_of, start_iso: str, end_iso: str):
    """(events, problem) from one calendar connection; exactly one of the two is meaningful."""
    spec = spec_of(conn)
    tool = pick_tool(await pool.list_tools(spec))
    args = build_args(tool, start_iso, end_iso, conn) if tool else None
    if not tool or args is None:
        reason = 'no tool that lists events'
        if tool:
            reason = f'{tool.get("name")} needs arguments Naota cannot fill'
        return None, f'{label}: {reason}'
    raw = await pool.call_tool(spec, tool['name'], args)
    if isinstance(raw, str) and raw.startswith('ERROR:'):
        return None, f'{label}: {raw[len("ERROR:") :].strip()[:200]}'
    listed = parse_events(raw)
    for event in listed:
        event['source'] = label
    return listed, None


def _enabled_connections() -> list:
    import mcp_store

    return mcp_store.resolved(enabled_only=True)


def _with_shared_pool(pool, spec_of):
    """Fill whichever of pool / spec_of is missing from the shared mcp_client."""
    import mcp_client

    return pool or mcp_client.pool, spec_of or mcp_client._conn_spec


async def events(
    brain: str, start_iso: str, end_iso: str, conns=None, pool=None, spec_of=None
) -> dict:
    """Return {ok, connected, events, sources, error}.

    `conns`, `pool` and `spec_of` exist for tests. By default they are the enabled connections from
    mcp_store and the shared mcp_client pool.
    """
    if conns is None:
        conns = _enabled_connections()
    calendars = [conn for conn in conns or [] if is_calendar(conn)]
    if not calendars:
        return {'ok': True, 'connected': False, 'events': [], 'sources': []}
    if None in (pool, spec_of):
        pool, spec_of = _with_shared_pool(pool, spec_of)

    collected, sources, problems = [], [], []
    for conn in calendars:
        label = str(conn.get('label') or conn.get('slug') or conn.get('connector_id') or 'calendar')
        try:
            listed, problem = await _read_one(conn, label, pool, spec_of, start_iso, end_iso)
        except Exception as exc:
            listed, problem = None, f'{label}: {type(exc).__name__}: {str(exc)[:160]}'
        if problem is None:
            collected.extend(listed)
            sources.append(label)
        else:
            problems.append(problem)
    collected.sort(key=lambda event: event['start'])
    return {
        'ok': bool(sources) or not problems,
        'connected': True,
        'events': collected[:MAX_EVENTS],
        'sources': sources,
        'error': '; '.join(problems)[:600],
    }
