"""Work out which dedicated chatbot created a job.

The Tasks page used to file every reminder, loop and Kanban job under Naota Core, even though most
of them came from the owner's Zalo assistant bot. A job created during a chatbot's turn now records
that bot:

  - a reminder gets `bot_id` in reminders.json (naota_schedule takes the bot from turn_context);
  - a loop gets `bot_id:` in its frontmatter;
  - a Kanban job gets `created_by = "bot:<id>"` (naota_task).

Older jobs record nothing, so for them this module infers the bot from the bot's turn log
(chatbot_log.py writes one line per answered turn when the turn ends). A job is credited to a bot
when it was created while one of that bot's turns was running (no more than WINDOW_S before the
turn's log line) and, if the job names a chat, in that very chat. When two bots were answering at
that moment there is no answer, and the job stays with Naota Core instead of going to a guess.
Inferred owners are written to <brain>/Naota/bot-jobs.json, since the turn log gets trimmed and the
evidence would otherwise disappear.

`GET /tasks/bots?brain=` gives the page the brain's bots plus the job -> bot map; task_stats reads
the same map.
"""

from __future__ import annotations

import json
import re
from threading import Lock
from time import time as _now
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query

WINDOW_S = 900  # a turn may run tools for 15 minutes and still own the jobs it created
SIDECAR = 'bot-jobs.json'
MAX_SIDECAR = 5000
_VALID_BOT = re.compile(r'^bot_[A-Za-z0-9_-]{1,64}$')
_CHANNEL_PREFIX = re.compile(r'^[a-z_]+:')
_ISO_DAY = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_BOT_PREFIX = 'bot:'
_sidecar_guard = Lock()


@dataclass(frozen=True)
class BotJobsDeps:
    # brain name from the dashboard -> its folder
    brain_root: Callable[[str], object]
    # chatbot_store.list_bots
    list_bots: Callable[[], list]
    # chatbot_log._nap: the turns a bot logged, oldest first
    turns: Callable[[str], list]
    # returns the Kanban TaskStore
    task_store: Callable[[], Any] | None = None
    # brain root -> parsed loops (self_improve.list_loops)
    loops: Callable[[str], list] | None = None


def _safe_call(fetch, fallback):
    """fetch(), or `fallback` if it raises anything."""
    try:
        return fetch()
    except Exception:
        return fallback


def _is_bot_id(value) -> bool:
    return bool(_VALID_BOT.match(str(value)))


def bot_of(created_by) -> str:
    """Map "bot:<id>" to "<id>"; any other value gives ""."""
    text = str(created_by or '')
    if not text.startswith(_BOT_PREFIX):
        return ''
    candidate = text[len(_BOT_PREFIX) :]
    return candidate if _is_bot_id(candidate) else ''


def _resolved_root(deps: BotJobsDeps, brain: str) -> str:
    return _safe_call(lambda: str(Path(deps.brain_root(brain)).resolve()), '')


def _bot_card(bot: dict) -> dict:
    agent = bot.get('agent') or {}
    return {
        'id': bot['id'],
        'name': str(bot.get('name') or bot.get('slug') or bot['id']),
        'icon': str(bot.get('icon') or ''),
        'agent': str(agent.get('slug') or ''),
    }


def _lives_in(deps: BotJobsDeps, bot, root: str) -> bool:
    if not (isinstance(bot, dict) and _is_bot_id(bot.get('id') or '')):
        return False
    home = str(bot.get('brain') or '').strip()
    return bool(home) and _resolved_root(deps, home) == root


def bots_for(deps: BotJobsDeps, root: str) -> list:
    """Chatbots that live in this brain, each as {id, name, icon, agent}."""
    return [_bot_card(bot) for bot in deps.list_bots() or [] if _lives_in(deps, bot, root)]


def _ran_tools(row: dict) -> bool:
    """False for a skipped message, or a failed turn that produced no answer."""
    if row.get('bo_qua'):
        return False
    return not (row.get('loi') and not row.get('dap'))


def _turn_entry(row):
    """(ts, chat_id) for a turn that ran tools, None otherwise or when the row is malformed."""
    try:
        if _ran_tools(row):
            return float(row.get('ts') or 0), str(row.get('chat_id') or '')
    except (AttributeError, TypeError, ValueError):
        pass
    return None


def answered_turns(rows: Iterable[dict]) -> list[tuple[float, str]]:
    """(ts, chat_id) for each turn the bot actually answered; skipped and failed turns ran no tools."""
    entries = (_turn_entry(row) for row in rows or [])
    return [entry for entry in entries if entry is not None]


def _bare_chat(value) -> str:
    """Strip the channel prefix, so "zalo:123" and "123" compare as the same chat."""
    return _CHANNEL_PREFIX.sub('', str(value or '').strip())


def _single(owners: set) -> str:
    """The only element of `owners`, or "" when there are none or several."""
    return next(iter(owners)) if len(owners) == 1 else ''


def _as_seconds(value) -> float:
    """A timestamp as float; 0 when missing or not a number (which then matches nothing)."""
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def guess(created_at: float, chat_id: str, turns: dict) -> str:
    """The single bot with a turn running when the job was created; "" for none or several.

    `turns` is {bot_id: [(ts, chat_id), ...]}. An empty `chat_id` (a job that names no chat)
    matches every chat.
    """
    started = _as_seconds(created_at)
    if started <= 0:
        return ''
    wanted = _bare_chat(chat_id)

    def overlaps(ts, chat) -> bool:
        if not 0 <= ts - started <= WINDOW_S:
            return False
        return not wanted or _bare_chat(chat) == wanted

    owners = {
        bot_id
        for bot_id, logged in (turns or {}).items()
        if any(overlaps(ts, chat) for ts, chat in logged)
    }
    return _single(owners)


def guess_loop(owner_chat: str, day: str, turns: dict, tz=None) -> str:
    """Infer a loop's bot from the day it was last saved (`updated`), as loops keep no creation time.

    The loop goes to a bot when it names a chat and exactly one bot answered that chat on that day.
    A loop that names no chat stays with Naota Core.
    """
    wanted = _bare_chat(owner_chat)
    day = str(day or '').strip()
    if not (wanted and _ISO_DAY.match(day)):
        return ''

    def same_day(ts) -> bool:
        return datetime.fromtimestamp(ts, tz).date().isoformat() == day

    owners = set()
    for bot_id, logged in (turns or {}).items():
        if any(_bare_chat(chat) == wanted and same_day(ts) for ts, chat in logged):
            owners.add(bot_id)
    return _single(owners)


def _sidecar_path(root: str) -> Path:
    return Path(root) / 'Naota' / SIDECAR


def _parse_sidecar(root: str) -> dict:
    stored = json.loads(_sidecar_path(root).read_text(encoding='utf-8'))
    entries = (stored.get('jobs') or {}).items()
    return {str(job): str(bot) for job, bot in entries if _is_bot_id(bot)}


def _read_sidecar(root: str) -> dict:
    return _safe_call(lambda: _parse_sidecar(root), {})


def _write_sidecar(root: str, jobs: dict) -> None:
    target = _sidecar_path(root)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        newest = dict(list(jobs.items())[-MAX_SIDECAR:])
        staging = target.with_suffix('.json.tmp')
        staging.write_text(json.dumps({'jobs': newest}, ensure_ascii=False), encoding='utf-8')
        staging.replace(target)
    except Exception as exc:  # noqa: BLE001 - crediting bots is optional; the page must still load
        print(f'[bot-jobs] {type(exc).__name__}: {exc}')


def _read_reminders(root: str) -> list:
    source = Path(root) / 'Naota' / 'reminders.json'
    return _safe_call(
        lambda: json.loads(source.read_text(encoding='utf-8')).get('reminders') or [], []
    )


_KANBAN_QUERY = (
    'SELECT id, created_by, chat_id, created_at FROM tasks '
    "WHERE brain_root = ? AND COALESCE(lane, '') <> 'team'"
)


def _read_kanban(store, root: str) -> list:
    rows = []
    if store is not None:
        try:
            with store._lock:
                rows = [dict(row) for row in store._db.execute(_KANBAN_QUERY, (root,)).fetchall()]
        except Exception as exc:  # noqa: BLE001
            print(f'[bot-jobs] kanban unreadable: {type(exc).__name__}: {exc}')
            rows = []
    return rows


class _Ledger:
    """Collects the job -> bot answers for one brain and notes newly inferred owners."""

    def __init__(self, known: set, remembered: dict):
        self.known = known
        self.remembered = remembered
        self.jobs: dict = {}
        self.changed = False

    def settle(self, key: str, recorded: str, infer) -> None:
        """`recorded` is the bot the job names itself; `infer` is None or a zero-argument guesser."""
        owner = recorded
        if not owner and key in self.remembered:
            owner = self.remembered[key]
        elif not owner and infer is not None:
            owner = infer()
            if owner:
                self.remembered[key] = owner
                self.changed = True
        if owner in self.known:
            self.jobs[key] = owner


def _task_guesser(task: dict, turns: dict):
    return partial(guess, task.get('created_at'), task.get('chat_id'), turns)


def _reminder_guesser(item: dict, turns: dict):
    """Reminders set from the dashboard are the owner's own, so they are never guessed."""
    if str(item.get('created_by') or '') == 'dashboard':
        return None
    return _task_guesser(item, turns)


def job_map(deps: BotJobsDeps, brain: str, tz=None) -> dict:
    """For one brain: {"bots": [...], "jobs": {"r:<id>" | "l:<slug>" | "k:<id>": bot id}}."""
    root = _resolved_root(deps, brain)
    bots = [] if not root else bots_for(deps, root)
    if len(bots) == 0:
        return {'bots': [], 'jobs': {}}
    turns = {
        bot['id']: _safe_call(lambda bot_id=bot['id']: answered_turns(deps.turns(bot_id)), [])
        for bot in bots
    }
    with _sidecar_guard:
        ledger = _Ledger({bot['id'] for bot in bots}, _read_sidecar(root))

        for item in _read_reminders(root):
            ledger.settle(
                'r:' + str(item.get('id') or ''),
                str(item.get('bot_id') or ''),
                _reminder_guesser(item, turns),
            )
        loops = _safe_call(lambda: deps.loops(root) or [], []) if deps.loops else []
        for loop in loops:
            ledger.settle(
                'l:' + str(loop.get('slug') or ''),
                str(loop.get('bot_id') or ''),
                partial(guess_loop, loop.get('owner_chat'), loop.get('updated'), turns, tz),
            )
        store = deps.task_store() if deps.task_store else None
        for task in _read_kanban(store, root):
            author = str(task.get('created_by') or '')
            ledger.settle(
                'k:' + str(task.get('id') or ''),
                bot_of(author),
                _task_guesser(task, turns) if author == 'chat' else None,
            )
        if ledger.changed:
            _write_sidecar(root, ledger.remembered)
    return {'bots': bots, 'jobs': ledger.jobs}


class BotJobs:
    CACHE_S = 20  # the page polls every few seconds; reading turn logs that often is wasteful

    def __init__(self, deps: BotJobsDeps, tz: Callable[[], Any] | None = None):
        self.deps = deps
        self._zone_of = tz
        self._recent: dict[str, tuple[float, dict]] = {}
        self.router = router = APIRouter()

        # A plain `def` so FastAPI runs it in a worker thread: job_map reads every bot's turn log
        # and the Kanban table, and as `async def` it blocked the event loop, stalling every page
        # and /health behind it.
        @router.get('/tasks/bots')
        def tasks_bots(brain: str = Query('brain')):
            return {'ok': True, **self.map(brain)}

    def map(self, brain: str) -> dict:
        """job_map for `brain`, reused for CACHE_S seconds."""
        stamp, result = self._recent.get(brain) or (None, None)
        if stamp is not None and _now() - stamp < self.CACHE_S:
            return result
        zone = self._zone_of() if self._zone_of else None
        result = job_map(self.deps, brain, zone)
        self._recent[brain] = (_now(), result)
        return result


def register(app, deps: BotJobsDeps, tz: Callable[[], Any] | None = None) -> BotJobs:
    feature = BotJobs(deps, tz)
    app.include_router(feature.router)
    return feature
