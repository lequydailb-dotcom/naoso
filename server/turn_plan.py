"""The checklist an engine keeps during a turn, read out for the plan card in the chat.

Claude's own app puts a "Plan" list next to a long task (done, running now, still to do); Naota had
nothing like it. Yet the engines already produce that list: Claude Code calls `TodoWrite` (newer builds
use `TaskCreate` / `TaskUpdate`), Codex emits `turn/plan/updated` (app-server) or a `todo_list` item
(`codex exec`), and Grok Build calls `todo_write`. main.py only kept a one-line label of the call for the
step block ("Update task list"), so the list itself was lost.

`plan_op(ev)` looks at a `tool_call` event and returns the change to the plan, or None for other tools:

  {"op": "set", "items": [{"text", "status"}]}      the full list (TodoWrite, update_plan, todo_list...)
  {"op": "add", "text"}                             a single new item (TaskCreate; the id arrives in the result)
  {"op": "update", "id", "status"?, "text"?}        a single item changed (TaskUpdate); "deleted" removes it

`status` is always "pending", "active" or "done". `fields(ev)` wraps the op for a WebSocket frame under
`plan`, and the dashboard (chat-steps.js) folds the ops into the turn's step state and draws the list.

It only reads what the engine already sent: no model call, no extra tokens, nothing written, no raise.
"""

import contextlib
import json
import re

MAX_ITEMS = 30  # past this many entries it is a log, not a checklist
MAX_TEXT = 200  # a single line in the chat

# Tool names (as each engine spells them, lower-cased; for "mcp__x__name" only "name" counts).
_SENDS_WHOLE_LIST = frozenset(
    (
        'todowrite',
        'todo_write',
        'write_todos',
        'update_todos',
        'todo_update',
        'update_plan',
        'todo_list',
        'naota_plan',
    )
)
_ADDS_ONE = frozenset(('taskcreate', 'task_create'))
_UPDATES_ONE = frozenset(('taskupdate', 'task_update'))

# Where the list may sit, then where one entry's wording may sit, in order of preference.
_LIST_KEYS = ('todos', 'plan', 'items', 'tasks', 'steps')
_TEXT_KEYS = ('content', 'step', 'text', 'title', 'subject', 'description', 'task', 'name')
_ARG_KEYS = ('input', 'arguments', 'parameters', 'args')

_ACTIVE_WORDS = frozenset(
    ('in_progress', 'inprogress', 'in-progress', 'active', 'running', 'doing', 'started', 'current')
)
_DONE_WORDS = frozenset(
    (
        'completed',
        'complete',
        'done',
        'finished',
        'success',
        'succeeded',
        'cancelled',
        'canceled',
        'skipped',
    )
)
_MCP_PREFIXED = re.compile(r'^mcp__.+?__(.+)$')


def _short_name(raw) -> str:
    name = str(raw or '').strip()
    prefixed = _MCP_PREFIXED.match(name)
    if prefixed:
        name = prefixed.group(1)
    return name.lower()


def _parse_object(text: str):
    with contextlib.suppress(Exception):
        return json.loads(text)
    return None


def _as_dict(value):
    if isinstance(value, str) and value.strip().startswith('{'):
        value = _parse_object(value)
    return value if isinstance(value, dict) else None


def _status(entry: dict) -> str:
    if entry.get('completed') is True or entry.get('done') is True:
        return 'done'
    word = str(entry.get('status') or entry.get('state') or '')
    word = word.strip().lower().replace(' ', '_')
    if word in _ACTIVE_WORDS:
        return 'active'
    return 'done' if word in _DONE_WORDS else 'pending'


def _one_line(value) -> str:
    flat = ' '.join(str(value or '').split())
    if len(flat) <= MAX_TEXT:
        return flat
    return flat[: MAX_TEXT - 1].rstrip() + '…'


def _text(entry: dict) -> str:
    for key in _TEXT_KEYS:
        candidate = entry.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return _one_line(candidate)
    return ''


def _argument_dicts(holder: dict) -> list:
    found = (_as_dict(holder.get(key)) for key in _ARG_KEYS)
    return [d for d in found if d is not None]


def _payloads(ev: dict) -> list:
    """Every dict that may hold the tool's arguments, closest first."""
    candidates = _argument_dicts(ev)
    nested = ev.get('item')
    if isinstance(nested, dict):
        # Codex exec sends the list itself as an item: {"type": "todo_list", "items": [...]}.
        candidates.append(nested)
        candidates.extend(_argument_dicts(nested))
    return candidates


def _entry(raw):
    if isinstance(raw, str):
        return {'text': _one_line(raw), 'status': 'pending'} if raw.strip() else None
    if isinstance(raw, dict):
        wording = _text(raw)
        return {'text': wording, 'status': _status(raw)} if wording else None
    return None


def _items(event: dict):
    for payload in _payloads(event):
        for key in _LIST_KEYS:
            listed = payload.get(key)
            if not isinstance(listed, list):
                continue
            entries = [e for e in map(_entry, listed) if e is not None]
            if entries:
                return entries[:MAX_ITEMS]
    return None


def _first(ev: dict, keys) -> str:
    for payload in _payloads(ev):
        for key in keys:
            value = payload.get(key)
            if isinstance(value, (str, int)) and str(value).strip():
                return str(value).strip()
    return ''


def _tool_name(ev: dict) -> str:
    nested = ev.get('item') or {}
    return _short_name(ev.get('name') or ev.get('tool') or nested.get('type'))


def _set_op(ev: dict):
    entries = _items(ev)
    return {'op': 'set', 'items': entries} if entries else None


def _add_op(ev: dict):
    wording = _one_line(_first(ev, ('subject', 'title', 'content', 'description')))
    return {'op': 'add', 'text': wording} if wording else None


def _update_op(ev: dict):
    task_id = _first(ev, ('taskId', 'task_id', 'id'))
    if not task_id:
        return None
    change = {'op': 'update', 'id': task_id}
    requested = _first(ev, ('status',)).lower()
    if requested == 'deleted':
        change['status'] = 'deleted'
    elif requested:
        change['status'] = _status({'status': requested})
    wording = _one_line(_first(ev, ('subject', 'title')))
    if wording:
        change['text'] = wording
    return change


_BUILDERS = (
    (_SENDS_WHOLE_LIST, _set_op),
    (_ADDS_ONE, _add_op),
    (_UPDATES_ONE, _update_op),
)


def plan_op(event):
    """What one `tool_call` event changes in the plan, or None when it is not a plan tool."""
    if isinstance(event, dict):
        # Never raises: a malformed event simply carries no plan change.
        with contextlib.suppress(Exception):
            name = _tool_name(event)
            for names, build in _BUILDERS:
                if name in names:
                    return build(event)
    return None


def fields(event) -> dict:
    """{"plan": op} for a plan tool, otherwise {}; spread into a `tool_call` frame as `**turn_plan.fields(ev)`."""
    change = plan_op(event)
    if not change:
        return {}
    return {'plan': change}


def from_codex_notification(notification: dict):
    """A Codex app-server `turn/plan/updated` notification turned into a `tool_call` event named
    update_plan, or None.

    Params look like {"explanation": str|None, "plan": [{"step": str, "status": "pending"|"inProgress"|"completed"}]}."""
    steps = notification.get('plan') if isinstance(notification, dict) else None
    if not isinstance(steps, list) or not steps:
        return None
    return {'type': 'tool_call', 'name': 'update_plan', 'input': {'plan': steps}}
