"""
usage_index.py - the token index behind the Usage page, and the queries that read it.

Sources, all read incrementally into the SQLite file STATE_DIR/usage_index.db:
  - Claude Code transcripts, ~/.claude/projects/**/*.jsonl
  - Codex rollouts, ~/.codex/sessions/**/rollout-*.jsonl
  - STATE_DIR/usage-events.jsonl, which usage_store.record() appends to. It is the only record
    of the pay-per-token API engines (they keep no raw log) and a fallback for the CLI engines.
Chat versus background work is told apart by joining against conversations.db.

Storage grain: one source file is one session. Each file contributes rows to file_daily keyed
by (day, provider, source, activity, model, project) and rows to file_hourly keyed by
(hour, provider). When a file changes in a way that cannot be appended to, its rows are
dropped and it is parsed again (idempotent, no offset needed); transcripts that only grew and
the append-only usage-events.jsonl are read on from a byte or line offset.
"""

from __future__ import annotations

import localefmt
import copy
import glob
import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from config import STATE_DIR
import session_brain  # {session_id: brain}: the project label of a Naota session (cwd is always the repo)
import usage_parsers as up
import usage_waste


# The timezone that cuts statistics into DAYS, read from the settings through `localefmt`.
#
# Changing it moves the day boundary, so the contract is spelled out: rows already stored keep
# their day string and only NEW data follows the new zone. History is never rewritten: a row
# recorded as "2026-08-14" under UTC+7 stays that day after a move to UTC+9. That leaves one
# bump in the series at the moment of the change, an unavoidable consequence that is far less
# bad than rewriting history to smooth it out.
#
# A function rather than a constant, so a change on the Settings page applies without a restart.
def _tz():
    return localefmt.tz()


PERIODS = (
    'today',
    'yesterday',
    'this_week',
    'last_week',
    'this_month',
    'last_month',
    'last_3_months',
    'this_year',
)

# Thresholds that make an insight fire (tunable).
CACHE_LOW = 0.5  # cache hit below this means the context is reloaded a lot
MIN_BILLABLE_FOR_CACHE = 200_000  # only warn about cache over a big enough period (less noise)
BACKGROUND_SHARE = 0.25  # share of tokens spent by background work
EXPENSIVE_SHARE = 0.5  # share of tokens spent on Opus
SESSION_BLOAT = 1_000_000  # input tokens loaded by a single session
SPIKE_RATIO = 1.5  # tokens per day against the previous period
COLD_WASTE_PCT = 5.0  # cache rebuilt after a long break, % of Claude input tokens (usage_waste.py)
SWITCH_WASTE_PCT = 3.0  # cache rebuilt after a model switch, same base

DB_PATH = STATE_DIR / 'usage_index.db'
_EVENTS_PATH = STATE_DIR / 'usage-events.jsonl'
# Synthetic "path" for the rows rebuilt from improvement trials (never a real file).
_IMPROVEMENT_PREFIX = '__improvement_usage_v1__:'

_TOTAL_DIMS = {'provider', 'source', 'activity', 'model', 'project', 'day'}

# Event providers that are PAY-PER-TOKEN API routes (only these come from usage-events.jsonl
# alone; claude/codex come from the raw logs). Must match PROVIDER_DEFS in main.py: a name
# missing here used to drop every line of that provider without a word, and "real cash this
# month" said 0 while the wallet kept draining ('groq', 'gemini', and later the custom
# gateways 'openai-compat' / 'anthropic-compat' all went missing that way).
_API_PROVIDERS = {
    'openrouter',
    'openai',
    'anthropic',
    'anthropic-api',
    'oauth',
    'ollama',
    'groq',
    'gemini',
    'deepseek',
    'openai-compat',
    'anthropic-compat',
}
# Ollama on the owner's own machine: real tokens, no bill. Its own column and never 'api', or the
# "real cash this month" box would charge llama prices for a model that runs for free.
_EVENT_LOCAL = {'ollama-local'}
# Event provider names folded onto the index's own: cli is the Claude engine (SDK) and
# codex/openai-oauth the ChatGPT engine, so they share a column with the raw logs.
_EVENT_CLAUDE = {'cli', 'claude', 'anthropic-cli'}
_EVENT_CODEX = {'codex', 'openai-oauth', 'chatgpt', 'oauth'}
# Grok Build CLI (SuperGrok / X Premium+). Its own column, not 'api': an xAI API key pays per
# call while this rides a subscription, an entirely different bill even for the same model.
_EVENT_GROK_CLI = {'grok-cli', 'grok_cli', 'grok'}
# Antigravity CLI (Google plan) leaves no raw log Naota reads, so these lines are its only record.
_EVENT_ANTIGRAVITY = {'antigravity-cli', 'agy'}

# (event providers, index provider, project label), checked in this order: 'oauth' sits in two
# sets and the API route wins, as it always has.
_EVENT_ROUTES = (
    (_API_PROVIDERS, 'api', '(api)'),
    (_EVENT_CLAUDE, 'claude', '(events)'),
    (_EVENT_CODEX, 'codex', '(events)'),
    (_EVENT_GROK_CLI, 'grok-cli', '(events)'),
    (_EVENT_ANTIGRAVITY, 'antigravity-cli', '(events)'),
    (_EVENT_LOCAL, 'local', '(local)'),
)

_HOUR_FMT = '%Y-%m-%dT%H'
_CHART_PROVIDERS = ('claude', 'codex', 'api')


def _claude_dir() -> str:
    return os.getenv('NAOTA_CLAUDE_PROJECTS_DIR') or os.path.expanduser('~/.claude/projects')


def _codex_dir() -> str:
    return os.getenv('NAOTA_CODEX_SESSIONS_DIR') or os.path.expanduser('~/.codex/sessions')


def _conversations_db() -> Path:
    return STATE_DIR / 'conversations.db'


_SCHEMA = (
    'CREATE TABLE IF NOT EXISTS files_seen('
    'path TEXT PRIMARY KEY, size INTEGER, mtime REAL, offset INTEGER DEFAULT 0)',
    'CREATE TABLE IF NOT EXISTS file_daily('
    'path TEXT, day TEXT, provider TEXT, source TEXT, activity TEXT, model TEXT, project TEXT, '
    'input INTEGER, output INTEGER, cache_read INTEGER, cache_create INTEGER, '
    'turns INTEGER DEFAULT 0)',
    # Hourly grain lives in its own table. Adding 'hour' to file_daily would multiply its rows
    # about 24 times for EVERY (day, provider, source, activity, model, project) combination,
    # while the sliding window only needs (hour, provider). A separate table keeps file_daily
    # its size and spares window queries a six-way filter.
    'CREATE TABLE IF NOT EXISTS file_hourly('
    'path TEXT, hour TEXT, provider TEXT, tokens INTEGER, turns INTEGER)',
)

_INDEXES = (
    'CREATE INDEX IF NOT EXISTS idx_fd_day ON file_daily(day)',
    'CREATE INDEX IF NOT EXISTS idx_fd_path ON file_daily(path)',
    'CREATE INDEX IF NOT EXISTS idx_fh_hour ON file_hourly(hour)',
    'CREATE INDEX IF NOT EXISTS idx_fh_path ON file_hourly(path)',
    'CREATE TABLE IF NOT EXISTS usage_observations('
    'event_key TEXT PRIMARY KEY, team_id TEXT, task_id TEXT, payload TEXT)',
    'CREATE INDEX IF NOT EXISTS idx_usage_team ON usage_observations(team_id,task_id)',
)


def _column_names(conn, table: str) -> set:
    return {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}


def _ensure_column(conn, table: str, column: str, decl: str) -> None:
    """ALTER an existing table, tolerating a concurrent process that added the column first."""
    if column in _column_names(conn, table):
        return
    try:
        conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {decl}')
    except sqlite3.OperationalError:
        if column not in _column_names(conn, table):
            raise


def _connect() -> sqlite3.Connection:
    # WAL and busy_timeout are about CORRECTNESS, not speed (opening costs 1.14 ms of the
    # 65 ms of summary(), the repeated DDL under 1.5%). summary/insights run in
    # asyncio.to_thread, so they read WHILE refresh() writes, and the default journal mode makes
    # readers and the writer lock each other: "database is locked" just as the owner opens
    # the Usage page. sessions.py and task_store.py already do the same.
    conn = sqlite3.connect(str(DB_PATH), timeout=5.0)
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA busy_timeout=5000')
    except sqlite3.OperationalError:
        pass  # network drive / filesystem without WAL: the default mode is still correct
    for statement in _SCHEMA:
        conn.execute(statement)
    # CREATE TABLE IF NOT EXISTS leaves an older table as it was, so without this every INSERT
    # naming 'turns' would fail with "no such column" on long-installed machines. Same idiom as
    # sessions.py; the indexes are created AFTER the ALTER on purpose.
    try:
        _ensure_column(conn, 'file_daily', 'turns', 'INTEGER DEFAULT 0')
    except sqlite3.OperationalError:
        pass
    for statement in _INDEXES:
        conn.execute(statement)
    for column in ('experiment_id', 'trial_id', 'cli_session_id', 'operation_id'):
        _ensure_column(conn, 'usage_observations', column, 'TEXT')
    for statement in (
        'CREATE INDEX IF NOT EXISTS idx_usage_improvement ON usage_observations(experiment_id,trial_id)',
        'CREATE INDEX IF NOT EXISTS idx_usage_operation ON usage_observations(experiment_id,operation_id)',
        'CREATE INDEX IF NOT EXISTS idx_usage_session ON usage_observations(cli_session_id)',
        'CREATE TABLE IF NOT EXISTS usage_cli_requests('
        'request_key TEXT PRIMARY KEY, session_id TEXT, payload TEXT)',
        'CREATE INDEX IF NOT EXISTS idx_usage_cli_session ON usage_cli_requests(session_id)',
    ):
        conn.execute(statement)
    _ensure_column(conn, 'usage_cli_requests', 'path', 'TEXT')
    conn.execute(
        'CREATE TABLE IF NOT EXISTS usage_projection_gaps('
        'path TEXT, day TEXT, project TEXT, reason TEXT)'
    )
    conn.execute(
        'CREATE TABLE IF NOT EXISTS usage_daily_events(event_key TEXT PRIMARY KEY, payload TEXT)'
    )
    return conn


# ---------------------------------------------------------------------------
# Execution attribution (Teams, improvement trials)
# ---------------------------------------------------------------------------


def _attributable(execution: dict) -> bool:
    if execution.get('team_id'):
        return True
    return bool(
        execution.get('experiment_id')
        and (execution.get('trial_id') or execution.get('operation_id'))
    )


def _store_observation(conn, event) -> None:
    """Bills come from the event file; this rebuildable copy only says WHO ran the call."""
    execution = event.get('execution') or {}
    if 'operation_id' in execution:
        import turn_context

        execution = turn_context.execution_metadata(execution)
        if execution is None:
            return
    if not execution or not _attributable(execution) or not event.get('event_id'):
        return
    key = up.observation_key(event)
    earlier = conn.execute(
        'SELECT payload FROM usage_observations WHERE event_key=?', (key,)
    ).fetchone()
    if earlier:
        # Every update of one request keeps the timestamp and day it was first seen with.
        first = json.loads(earlier[0])
        event = {**event, 'ts': first.get('ts'), 'day': first.get('day')}
    conn.execute(
        'INSERT INTO usage_observations'
        '(event_key,team_id,task_id,experiment_id,trial_id,operation_id,cli_session_id,payload) '
        'VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(event_key) DO UPDATE SET '
        'cli_session_id=excluded.cli_session_id,payload=excluded.payload',
        (
            key,
            execution.get('team_id'),
            execution.get('task_id'),
            execution.get('experiment_id'),
            execution.get('trial_id'),
            execution.get('operation_id'),
            execution.get('cli_session_id'),
            json.dumps(event),
        ),
    )


def _sync_observations(conn) -> int:
    """Catch the observation table up with usage-events.jsonl.

    It keeps its own cursor, so backfilling execution metadata never disturbs the daily rows.
    """
    events_file = _EVENTS_PATH
    if not events_file.exists():
        return 0
    cursor_key = '__execution_events_v3__:' + str(events_file)
    row = conn.execute('SELECT offset FROM files_seen WHERE path=?', (cursor_key,)).fetchone()
    position = row[0] if row else 0
    if events_file.stat().st_size < position:
        position = 0  # truncated or rotated: start over
    stored = 0
    with open(events_file, 'rb') as handle:
        handle.seek(position)
        for line in handle:
            if not line.endswith(b'\n'):
                break  # still being written
            position += len(line)
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if isinstance(event, dict):
                _store_observation(conn, event)
                stored += 1
    _remember_file(conn, cursor_key, 0, 0, position)
    return stored


def _observation_payloads(conn, where: str, args) -> list:
    query = 'SELECT payload FROM usage_observations WHERE ' + where
    return [json.loads(row[0]) for row in conn.execute(query, args)]


def execution_events(team_id, task_id=None):
    """Read the existing usage projection; no engine or Team execution ledger is a billing source."""
    conn = _connect()
    try:
        _sync_observations(conn)
        conn.commit()
        if task_id is None:
            events = _observation_payloads(conn, 'team_id=?', [team_id])
        else:
            events = _observation_payloads(conn, 'team_id=? AND task_id=?', [team_id, task_id])
        return events, _fresh_session_requests(conn, events)
    finally:
        conn.close()


def improvement_events(experiment_id, trial_id=None, *, operation_id=None):
    """Read improvement attribution from the same rebuildable observation/request tables."""
    if operation_id is not None:
        if trial_id is not None or type(operation_id) is not str or not operation_id:
            raise ValueError('invalid_improvement_usage_selection')
    conn = _connect()
    try:
        _sync_observations(conn)
        conn.commit()
        if operation_id is not None:
            where = 'experiment_id=? AND operation_id=? AND trial_id IS NULL'
            args = [experiment_id, operation_id]
        elif trial_id is not None:
            where = 'experiment_id=? AND trial_id IS NOT NULL AND trial_id=?'
            args = [experiment_id, trial_id]
        else:
            where, args = 'experiment_id=? AND trial_id IS NOT NULL', [experiment_id]
        events = _observation_payloads(conn, where, args)
        return events, _fresh_session_requests(conn, events)
    finally:
        conn.close()


def _fresh_session_requests(conn, events):
    """Raw CLI requests of the fresh sessions these events opened.

    A session claimed by more than one attempt cannot be split honestly, so it is reported as
    ambiguous instead.
    """
    from usage_execution import _attempt_key

    opened = set()
    for event in events:
        execution = event.get('execution', {})
        if execution.get('cli_session_new'):
            opened.add(execution.get('cli_session_id'))
    found = []
    for session_id in opened - {None, ''}:
        claimants = {
            _attempt_key(json.loads(row[0]))
            for row in conn.execute(
                'SELECT payload FROM usage_observations WHERE cli_session_id=?', (session_id,)
            )
        }
        if len(claimants) == 1:
            found.extend(
                json.loads(row[0])
                for row in conn.execute(
                    'SELECT payload FROM usage_cli_requests WHERE session_id=?', (session_id,)
                )
            )
        else:
            found.append({'session_id': session_id, 'ambiguous_session': True})
    return found


# ---------------------------------------------------------------------------
# Chat or background
# ---------------------------------------------------------------------------

# Opening words of the prompt compaction.py sends when it moves a long chat onto a fresh Claude
# thread. A thread starting with them IS a user chat even when conversations.db no longer names
# it (that database keeps only each conversation's CURRENT thread). Kept in step with
# compaction.py by tests/python/test_usage_index.py.
CHAT_RESUME_MARKER = '[KHÔI PHỤC NGỮ CẢNH HỘI THOẠI]'


def _chat_sessions() -> set:
    """cli_session_ids of sessions the OWNER opened: each conversation's current thread
    (sessions.cli_session_id) plus every earlier thread it had (cli_session_history). An older
    database without the history table yields the current threads only; a missing file or any
    error yields an empty set."""
    found: set = set()
    db_file = _conversations_db()
    try:
        if not db_file.exists():
            return found
        ro = sqlite3.connect('file:%s?mode=ro' % db_file, uri=True)
        try:
            current = ro.execute(
                "SELECT cli_session_id FROM sessions WHERE cli_session_id IS NOT NULL AND cli_session_id<>''"
            )
            found.update(sid for (sid,) in current if sid)
            try:
                history = ro.execute('SELECT cli_session_id FROM cli_session_history')
                found.update(sid for (sid,) in history if sid)
            except sqlite3.OperationalError:
                pass  # older database: no history table yet
        finally:
            ro.close()
    except Exception:
        pass
    return found


def _mo_dau_khoi_phuc(obj) -> bool:
    """A user line whose prompt opens with CHAT_RESUME_MARKER (see above)."""
    if not isinstance(obj, dict) or obj.get('type') != 'user':
        return False
    content = (obj.get('message') or {}).get('content')
    if isinstance(content, list):
        first_text = ''
        for block in content:
            if isinstance(block, dict) and block.get('type') == 'text':
                first_text = block.get('text')
                break
        content = first_text
    return isinstance(content, str) and content.lstrip().startswith(CHAT_RESUME_MARKER)


# ---------------------------------------------------------------------------
# Bookkeeping per source file
# ---------------------------------------------------------------------------


def _same_as_seen(conn, path, size, mtime) -> bool:
    stored = conn.execute('SELECT size, mtime FROM files_seen WHERE path=?', (path,)).fetchone()
    if not stored:
        return False
    return stored[0] == size and abs((stored[1] or 0) - mtime) < 1e-6


def _seen_record(conn, path):
    """(size, mtime, offset) stored for this file, or None if it was never scanned."""
    row = conn.execute(
        'SELECT size, mtime, offset FROM files_seen WHERE path=?', (path,)
    ).fetchone()
    if row is None:
        return None
    return row[0] or 0, row[1] or 0, row[2] or 0


def _remember_file(conn, path, size, mtime, offset=0) -> None:
    conn.execute(
        'INSERT INTO files_seen(path,size,mtime,offset) VALUES(?,?,?,?) ON CONFLICT(path) DO UPDATE '
        'SET size=excluded.size, mtime=excluded.mtime, offset=excluded.offset',
        (path, size, mtime, offset),
    )


def _clear_file(conn, path) -> None:
    for table in ('file_daily', 'file_hourly', 'usage_cli_requests'):
        conn.execute(f'DELETE FROM {table} WHERE path=?', (path,))
    if path == str(_EVENTS_PATH):
        conn.execute('DELETE FROM usage_daily_events')


def _hour_key(event) -> str:
    """Local hour 'YYYY-MM-DDTHH' of an event; '' (skipped) when it carries no timestamp."""
    stamp = int(event.get('ts') or 0)
    if stamp <= 0:
        return ''
    return datetime.fromtimestamp(stamp, _tz()).strftime(_HOUR_FMT)


def _insert_events(conn, path, events) -> None:
    """Aggregate one file's events and store them at both grains.

    Daily rows are keyed (day, provider, source, activity, model, project); hourly rows
    (hour, provider). Two tables from one pass over the file: the 5-hour sliding window cannot
    use file_daily, whose finest grain is a DAY, and "how much is left in this window" makes no
    sense by the day.
    """
    daily: dict = {}
    hourly: dict = {}
    for event in events:
        if (
            event.get('provider') == 'claude'
            and event.get('request_id')
            and event.get('session_id')
        ):
            request_key = 'claude:' + event['session_id'] + ':' + event['request_id']
            conn.execute(
                'INSERT INTO usage_cli_requests(request_key,session_id,payload,path) VALUES(?,?,?,?) '
                'ON CONFLICT(request_key) DO UPDATE SET payload=excluded.payload,path=excluded.path',
                (request_key, event['session_id'], json.dumps(event), path),
            )
        parts = (event['input'], event['output'], event['cache_read'], event['cache_create'])
        turns = int(event.get('turns') or 0)
        day_key = (
            event.get('day') or '',
            event['provider'],
            event['source'],
            event['activity'],
            event['model'],
            event['project'],
        )
        sums = daily.get(day_key)
        if sums is None:
            sums = daily[day_key] = [0, 0, 0, 0, 0]
        for slot, amount in enumerate(parts):
            sums[slot] += amount
        sums[4] += turns
        hour = _hour_key(event)
        if hour:
            bucket = hourly.setdefault((hour, event['provider']), [0, 0])
            bucket[0] += sum(parts)
            bucket[1] += turns
    if daily:
        conn.executemany(
            'INSERT INTO file_daily(path,day,provider,source,activity,model,project,'
            'input,output,cache_read,cache_create,turns) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
            [(path, *key, *sums) for key, sums in daily.items()],
        )
    if hourly:
        conn.executemany(
            'INSERT INTO file_hourly(path,hour,provider,tokens,turns) VALUES(?,?,?,?,?)',
            [(path, *key, *sums) for key, sums in hourly.items()],
        )


# ---------------------------------------------------------------------------
# Scanning the sources
# ---------------------------------------------------------------------------


def _scan_claude(conn, chat, brains) -> int:
    """Index Claude Code transcripts, READING ON from where the previous pass stopped.

    Why (measured on a real machine): ~/.claude/projects held 651 files, 602 MB, the largest
    25 MB. The old scanner saw size/mtime change, cleared the file and parsed it again from the
    first line, although a transcript only ever GROWS at the end. So a running Claude Code
    session got its whole file re-parsed after every appended line: a full pass took 27 SECONDS
    and the Usage page, which waits for it, sat on "Dang dung chi so token..." long enough to
    look frozen.

    It reads on from a BYTE offset (files_seen.offset, which already existed for
    usage-events.jsonl). Three rules keep the counts right:
      - Read on only when the file really GREW (size above the stored size). A file that
        shrank (cleaned or rotated) or kept its size with a new mtime (rewritten in place) is
        scanned whole again to be safe.
      - Reading on does NOT clear the file: its old rows stay valid and the new part is added.
        `_insert_events` aggregates then INSERTs, and every query SUMs, so several rows with
        the same key add up correctly.
      - A LAST LINE WITHOUT \\n is COUNTED, but the offset does not move past it, and the next
        pass scans the file whole (the condition `offset == stored size`). This is the easiest
        place to go wrong, and `test_usage_index` caught it: not every file ends with a
        newline. Skipping the cut line would lose a session's final turn FOREVER; counting it
        and then reading on would count it TWICE once it is completed. Counting it, noting the
        file did not stop on a line boundary, and rescanning whole if it grows avoids both.
    A file with no offset yet (everything indexed before this change) takes the full path once
    and has an offset from then on: no migration and no full rescan needed.
    """
    scanned = 0
    for path in glob.glob(os.path.join(_claude_dir(), '**', '*.jsonl'), recursive=True):
        try:
            info = os.stat(path)
        except OSError:
            continue
        known = _seen_record(conn, path)
        if known and known[0] == info.st_size and abs(known[1] - info.st_mtime) < 1e-6:
            continue
        # offset == stored size: the last pass stopped exactly on a line boundary. Anything
        # else means a cut line was already counted, and reading on would count it again.
        resume = (
            known is not None and known[2] > 0 and known[2] == known[0] and info.st_size > known[0]
        )
        position = known[2] if resume else 0
        if not resume:
            _clear_file(conn, path)
        found = []
        try:
            # Binary mode: text mode refuses tell() while iterating, and summing len(line)
            # gives the exact byte position without asking the file.
            with open(path, 'rb') as handle:
                if position:
                    handle.seek(position)
                for line in handle:
                    if line.endswith(b'\n'):
                        position += len(line)
                    text = line.decode('utf-8', 'replace').strip()
                    if not text:
                        continue
                    try:
                        record = json.loads(text)
                    except Exception:
                        continue
                    if _mo_dau_khoi_phuc(record) and record.get('sessionId'):
                        chat.add(record['sessionId'])
                    parsed = up.parse_claude_line(record, chat, brains)
                    if parsed:
                        found.append(parsed)
        except OSError:
            continue
        _insert_events(conn, path, found)
        _remember_file(conn, path, info.st_size, info.st_mtime, position)
        scanned += 1
    return scanned


def _scan_codex_rollouts(conn) -> int:
    scanned = 0
    for path in glob.glob(os.path.join(_codex_dir(), '**', 'rollout-*.jsonl'), recursive=True):
        try:
            info = os.stat(path)
        except OSError:
            continue
        if _same_as_seen(conn, path, info.st_size, info.st_mtime):
            continue
        _clear_file(conn, path)
        session = up.parse_codex_file(path)
        if session:
            _insert_events(conn, path, [session])
        _remember_file(conn, path, info.st_size, info.st_mtime)
        scanned += 1
    return scanned


def _route_event_provider(provider: str):
    """(index provider, project label) for an event provider, or None when it is not mapped."""
    for names, column, project in _EVENT_ROUTES:
        if provider in names:
            return column, project
    return None


def _read_usage_events(conn) -> int:
    """Load usage-events.jsonl (append-only; a LINE offset is kept in files_seen.offset).

    - API providers (openrouter/openai/anthropic...) become provider='api': this file is their
      ONLY source, they have no raw log.
    - The cli/codex lines are loaded too (as 'claude'/'codex') as a FALLBACK: the engine writes
      real token counts here every turn, so when the raw logs are missing or unreadable (Docker
      or VPS builds, a different HOME, a fresh volume) the report still has numbers instead of
      0. No double counting: after every refresh _dedup_events_vs_raw() drops event rows on any
      DAY the raw logs cover, so raw logs always win and events only fill their gaps.

    Returns how many events this pass loaded.
    """
    events_file = _EVENTS_PATH
    path = str(events_file)
    if not events_file.exists():
        return 0
    try:
        text = events_file.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return 0
    lines = text.splitlines()
    ready = len(lines)
    if text and not text.endswith('\n'):
        ready -= 1  # the last line is still being written: next time

    row = conn.execute('SELECT offset FROM files_seen WHERE path=?', (path,)).fetchone()
    first = row[0] if row else 0
    if first > ready:
        # Truncated or rotated: load again from the top. BOTH tables must be cleared: clearing
        # only file_daily and re-reading from line 0 would keep file_hourly's old rows AND add
        # new ones, inflating the 5-hour window and its peak for good with nothing to clean it.
        _clear_file(conn, path)
        first = 0

    rows = []
    unmapped = set()
    for line in lines[first:ready]:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except Exception:
            continue
        provider = (entry.get('provider') or '').lower()
        execution = entry.get('execution') or {}
        if execution.get('experiment_id') and provider in _EVENT_CLAUDE:
            continue  # rebuilt by request/session identity, outside the provider/day dedup
        tokens_in = int(entry.get('in') or 0)
        tokens_out = int(entry.get('out') or 0)
        if tokens_in + tokens_out <= 0:
            continue
        day, model = entry.get('day') or '', entry.get('model') or '?'
        # One line is one usage_store.record() call, one model call, with its real timestamp:
        # what the raw logs cannot give for the API routes, so the only usable source of their
        # "turns" and "sliding window".
        base = {
            'day': day,
            'ts': int(entry.get('ts') or 0),
            'model': model,
            'input': tokens_in,
            'output': tokens_out,
            'cache_read': 0,
            'cache_create': 0,
            'turns': 1,
        }
        if entry.get('execution') and entry.get('event_id'):
            if entry.get('event_kind') in ('execution', 'cli_detail'):
                continue
            event_key = up.observation_key(entry)
            earlier = conn.execute(
                'SELECT payload FROM usage_daily_events WHERE event_key=?', (event_key,)
            ).fetchone()
            if earlier:
                first_seen = json.loads(earlier[0])
                unchanged = (tokens_in, tokens_out, model, provider) == (
                    first_seen.get('in'),
                    first_seen.get('out'),
                    first_seen.get('model'),
                    first_seen.get('provider'),
                )
                if unchanged:
                    continue
                # Every update of one request keeps its original dimensions and timestamp and
                # adds only the difference.
                base['day'] = first_seen.get('day') or day
                base['ts'] = int(first_seen.get('ts') or 0)
                base['input'] -= int(first_seen.get('in') or 0)
                base['output'] -= int(first_seen.get('out') or 0)
                base['turns'] = 0
            conn.execute(
                'INSERT INTO usage_daily_events(event_key,payload) VALUES(?,?) '
                'ON CONFLICT(event_key) DO UPDATE SET payload=excluded.payload',
                (event_key, json.dumps(entry)),
            )
        route = _route_event_provider(provider)
        if route is not None:
            column, project = route
            rows.append(
                {
                    **base,
                    'provider': column,
                    'source': 'naota',
                    'activity': 'chat',
                    'project': project,
                }
            )
        elif provider:
            # Never drop a line silently: a provider added later without a mapping here used to
            # vanish from every report. Logged once per refresh so it gets noticed.
            unmapped.add(provider)
    if unmapped:
        print(
            f'[usage index] usage-events provider not mapped, skipped: {sorted(unmapped)}',
            file=sys.stderr,
        )
    if rows:
        _insert_events(conn, path, rows)
    conn.execute(
        'INSERT INTO files_seen(path,size,mtime,offset) VALUES(?,?,?,?) '
        'ON CONFLICT(path) DO UPDATE SET offset=excluded.offset',
        (path, 0, 0, ready),
    )
    return len(rows)


def _dedup_events_vs_raw(conn) -> None:
    """Raw logs ALWAYS win: drop the event-sourced claude/codex rows (path = usage-events.jsonl)
    on every DAY a raw log of that provider also covers. Run on every refresh, so it does not
    matter which arrives first; when the raw logs contribute nothing, nothing is dropped and the
    events stay, which is the whole point of the fallback.

    BOTH tables. file_hourly feeds the sliding window, and one Claude Code turn is written
    TWICE: in the raw log (~/.claude/projects) and in usage-events.jsonl by usage_store.record().
    Cleaning file_daily alone leaves the daily table right and the 5-hour window DOUBLED, the
    very number used to guess how close the plan limit is, wrong in the most dangerous
    direction. Reproduced: one 1000-token turn gave file_daily 1000 and file_hourly 2000.

    Matched by DAY (substr(hour,1,10)), not hour: the raw log and the event stamp the same turn
    at slightly different moments (the assistant line versus when record() ran), so matching by
    hour slips for turns that straddle an hour boundary.
    """
    events_path = str(_EVENTS_PATH)
    covered = (
        '(SELECT DISTINCT day FROM file_daily '
        'WHERE provider=? AND path<>? AND substr(path,1,?)<>?)'
    )
    prefix = _IMPROVEMENT_PREFIX
    for provider in ('claude', 'codex'):
        args = (events_path, provider, provider, events_path, len(prefix), prefix)
        conn.execute(
            'DELETE FROM file_daily WHERE path=? AND provider=? AND day IN ' + covered, args
        )
        conn.execute(
            'DELETE FROM file_hourly WHERE path=? AND provider=? AND substr(hour,1,10) IN '
            + covered,
            args,
        )


def _split_usage(event):
    """(fresh input, output, cache read, cache create), or None when a part is unknown.

    A missing cache component must never be quietly counted as uncached input.
    """
    parts = [event.get(name) for name in ('in', 'out', 'cache_read', 'cache_create')]
    if not event.get('tokens_known'):
        return None
    if any(type(value) is not int or value < 0 for value in parts):
        return None
    total_in, total_out, read, create = parts
    if total_in < read + create:
        return None
    return total_in - read - create, total_out, read, create


def _rebuild_improvement_rows(conn):
    """Rebuild trial contributions in this index; usage-events remains the billing source.

    Raw requests already count globally. A summary contributes only what is left of it once the
    exact fresh session's requests are subtracted, component by component. Unrelated chat never
    removes trial usage.
    """
    from usage_execution import _attempts

    _sync_observations(conn)
    observations = [
        json.loads(row[0])
        for row in conn.execute('SELECT payload FROM usage_observations ORDER BY rowid')
    ]
    indexed_requests = [
        json.loads(row[0])
        for row in conn.execute(
            'SELECT r.payload FROM usage_cli_requests r WHERE r.path IS NOT NULL '
            'AND EXISTS(SELECT 1 FROM file_daily d WHERE d.path=r.path)'
        )
    ]
    prefix = _IMPROVEMENT_PREFIX
    for table in ('file_daily', 'file_hourly', 'usage_projection_gaps'):
        conn.execute(f'DELETE FROM {table} WHERE substr(path,1,?)=?', (len(prefix), prefix))
    project = '(improvement)'
    added = 0
    for attempt in _attempts(observations, indexed_requests):
        group = attempt['group']
        last = group[-1]
        if not (last.get('execution') or {}).get('experiment_id'):
            continue
        if last.get('provider') not in _EVENT_CLAUDE:
            continue
        digest = hashlib.sha256(json.dumps(attempt['key']).encode()).hexdigest()
        path = prefix + digest

        def gap(day, reason):
            conn.execute(
                'INSERT INTO usage_projection_gaps VALUES(?,?,?,?)',
                (path, day or '', project, reason),
            )

        if any(e.get('telemetry_errors') or e.get('usage_complete') is False for e in group):
            gap(last.get('day'), 'incomplete_telemetry')
        if attempt['ambiguous_session']:
            gap(last.get('day'), 'ambiguous_session')
            continue
        summary_line = attempt['fallback'][-1:]
        use_summary = bool(summary_line) and _split_usage(summary_line[0]) is not None
        if use_summary:
            chosen = summary_line
        else:
            chosen = [r for r in attempt['requests'] if not r.get('raw_observation')]
            if summary_line:
                gap(summary_line[0].get('day'), 'unknown_summary_components')
        if not chosen:
            if not attempt['requests']:
                gap(last.get('day'), 'missing_usage')
            continue
        rows = []
        for event in chosen:
            parts = _split_usage(event)
            reason = 'unknown_components'
            if parts is not None and use_summary:
                reason = 'summary_request_conflict'
                already = [
                    sum(raw[field] for raw in attempt['raw'])
                    for field in ('input', 'output', 'cache_read', 'cache_create')
                ]
                parts = tuple(value - seen for value, seen in zip(parts, already))
                if min(parts) < 0:
                    parts = None
            if parts is None:
                gap(event.get('day'), reason)
                continue
            fresh, out, read, create = parts
            rows.append(
                {
                    'day': event.get('day') or '',
                    'ts': event.get('ts') or 0,
                    'model': event.get('model') or '?',
                    'provider': 'claude',
                    'source': 'naota',
                    'activity': 'background',
                    'project': project,
                    'input': fresh,
                    'output': out,
                    'cache_read': read,
                    'cache_create': create,
                    'turns': int(bool(sum(parts))) if use_summary else 1,
                }
            )
        _insert_events(conn, path, rows)
        added += len(rows)
    return added


# ---------------------------------------------------------------------------
# One-time migrations
# ---------------------------------------------------------------------------

# Older builds loaded only the API providers from usage-events.jsonl (cli/codex skipped) and
# moved the offset past every old cli line. After the upgrade the events are read once more
# from the TOP to backfill cli/codex history; the old event rows and offset are dropped first
# so the API branch is not counted twice.
_EVENTS_MIGRATE_MARK = '__events_migrate_v2__'

# Older builds had no `turns` column and no hourly table. The new column defaults to 0 and every
# already scanned file is skipped as unchanged, so just adding it would leave the turn count at
# 0 for all history ("0 turns" next to 560 million tokens). A schema change therefore RESCANS:
# the scan bookkeeping is wiped once and the next refresh rebuilds from disk. A one-off cost of
# seconds to tens of seconds, incremental again afterwards.
# v4: rotated chat threads were counted as background; a rescan reclassifies whatever history
# the disk still holds (see _chat_sessions and CHAT_RESUME_MARKER).
_SCHEMA_MARK = '__schema_v6_improvement_projection__'


def _has_marker(conn, marker: str) -> bool:
    found = conn.execute('SELECT offset FROM files_seen WHERE path=?', (marker,)).fetchone()
    return found is not None


def _set_events_marker(conn) -> None:
    conn.execute(
        'INSERT INTO files_seen(path,size,mtime,offset) VALUES(?,0,0,1) ON CONFLICT(path) DO NOTHING',
        (_EVENTS_MIGRATE_MARK,),
    )


def _backfill_events_once(conn) -> None:
    if _has_marker(conn, _EVENTS_MIGRATE_MARK):
        return
    events_path = str(_EVENTS_PATH)
    conn.execute('DELETE FROM file_daily WHERE path=?', (events_path,))
    conn.execute('DELETE FROM usage_daily_events')
    conn.execute('DELETE FROM files_seen WHERE path=?', (events_path,))
    _set_events_marker(conn)


def _rescan_after_schema_change(conn) -> bool:
    """Grain changed: rescan everything once. True when the bookkeeping was just wiped."""
    if _has_marker(conn, _SCHEMA_MARK):
        return False
    # file_daily is NOT wiped. Claude Code deletes transcripts after `cleanupPeriodDays`
    # (30 days by default), so a row whose file is gone would be LOST FOREVER, a rescan cannot
    # rebuild it. Only the scan bookkeeping (files_seen) goes, so every file STILL ON DISK is
    # parsed again, and _clear_file drops that file's old rows as it does, with no double count.
    # Orphan rows (source file gone) stay with turns=0: missing an old period's turn count beats
    # losing its tokens.
    events_path = str(_EVENTS_PATH)
    conn.execute('DELETE FROM file_daily WHERE path=?', (events_path,))
    conn.execute('DELETE FROM file_hourly WHERE path=?', (events_path,))
    conn.execute('DELETE FROM usage_daily_events')
    conn.execute('DELETE FROM files_seen')
    conn.execute('INSERT INTO files_seen(path,size,mtime,offset) VALUES(?,0,0,1)', (_SCHEMA_MARK,))
    # Wiping files_seen also wiped the v2 events marker; it goes straight back so the next
    # refresh does not reload usage-events.jsonl from the top again (double counting this
    # pass). The event file itself is back at offset 0 with its rows just deleted, so it is
    # reloaded exactly once, as intended: it is the ONLY source of the API branch.
    _set_events_marker(conn)
    return True


def _run_source(name, conn, fn, *args):
    """Run one refresh source; on error log it, keep what earlier sources wrote, return 0."""
    try:
        result = fn(*args)
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        try:
            conn.rollback()  # only this source's half-written rows; earlier ones are committed
        except Exception:  # noqa: BLE001
            pass
        print(f'[usage index] {name} scan failed: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 0
    return result or 0


def refresh() -> dict:
    """Incremental pass over all sources. Returns the files/events actually processed."""
    report = {'claude_files': 0, 'codex_files': 0, 'api_events': 0, 'quet_lai': False}
    conn = _connect()
    try:
        report['quet_lai'] = _rescan_after_schema_change(conn)
        _backfill_events_once(conn)
        conn.commit()  # a failing source below must not undo these
        chat = _chat_sessions()
        brains = session_brain.mapping()  # which brain each session belongs to: the right project
        # Each source runs in its own guard. Once, one bad transcript line in ~/.claude/projects
        # (or a Codex rollout) raised out of refresh() before usage-events.jsonl was read and
        # before the commit, so the API branch (whose ONLY source is that file) stayed at 0
        # tokens for good while /usage/refresh swallowed the error. Now a broken source only
        # costs its own numbers.
        report['claude_files'] = _run_source('claude', conn, _scan_claude, conn, chat, brains)
        report['codex_files'] = _run_source('codex', conn, _scan_codex_rollouts, conn)
        report['api_events'] = _run_source('events', conn, _read_usage_events, conn)
        # A day the raw logs cover drops its event rows.
        _run_source('dedup', conn, _dedup_events_vs_raw, conn)
        report['improvement_events'] = _run_source(
            'improvement', conn, _rebuild_improvement_rows, conn
        )
        conn.commit()
    finally:
        conn.close()
    return report


# ---------------------------------------------------------------------------
# Periods
# ---------------------------------------------------------------------------


def _today_local() -> date:
    return datetime.now(_tz()).date()


def _first_of_month(day: date) -> date:
    return day.replace(day=1)


def _last_of_month(day: date) -> date:
    next_month = (day.replace(day=28) + timedelta(days=4)).replace(day=1)
    return next_month - timedelta(days=1)


def _first_of_previous_month(day: date) -> date:
    return _first_of_month(_first_of_month(day) - timedelta(days=1))


def resolve_period(period: str, today: date = None):
    """((cur_start, cur_end), (prev_start, prev_end)) as local dates; prev is the matching
    period just before, for the comparison."""
    ref = today or _today_local()
    one_day, one_week = timedelta(days=1), timedelta(days=7)
    if period in ('today', 'yesterday'):
        day = ref if period == 'today' else ref - one_day
        return (day, day), (day - one_day, day - one_day)
    if period in ('this_week', 'last_week'):
        monday = ref - timedelta(days=ref.weekday())
        if period == 'this_week':
            start, end = monday, ref
        else:
            start, end = monday - one_week, monday - one_day
        return (start, end), (start - one_week, end - one_week)
    if period == 'this_month':
        start = _first_of_month(ref)
        prev_start = _first_of_previous_month(ref)
        prev_end = min(prev_start + (ref - start), _last_of_month(prev_start))
        return (start, ref), (prev_start, prev_end)
    if period == 'last_month':
        start = _first_of_previous_month(ref)
        before = _first_of_previous_month(start)
        return (start, _last_of_month(start)), (before, _last_of_month(before))
    if period == 'last_3_months':
        start = ref - timedelta(days=89)
        return (start, ref), (start - timedelta(days=90), start - one_day)
    if period == 'this_year':
        try:
            same_day_last_year = ref.replace(year=ref.year - 1)
        except ValueError:  # 29 February
            same_day_last_year = ref.replace(year=ref.year - 1, day=28)
        return (date(ref.year, 1, 1), ref), (date(ref.year - 1, 1, 1), same_day_last_year)
    raise ValueError('period khong hop le: %s' % period)


# ---------------------------------------------------------------------------
# Reading file_daily
# ---------------------------------------------------------------------------

# New columns go at the END, after 'path': the row readers below use positions, so inserting
# one in the middle would silently shift every number on the page.
_ROW_COLS = (
    'day,provider,source,activity,model,project,input,output,cache_read,cache_create,path,turns'
)
_DIM_IDX = {'day': 0, 'provider': 1, 'source': 2, 'activity': 3, 'model': 4, 'project': 5}
_MODEL, _IN, _OUT, _CREAD, _CCREATE, _PATH, _TURNS = 4, 6, 7, 8, 9, 10, 11


def _row_parts(row) -> tuple:
    return row[_IN] or 0, row[_OUT] or 0, row[_CREAD] or 0, row[_CCREATE] or 0


def _row_tokens(row) -> int:
    return sum(_row_parts(row))


def _row_cost(row, prices) -> float:
    fresh, out, read, create = _row_parts(row)
    usage = {
        'model': row[_MODEL],
        'input': fresh,
        'output': out,
        'cache_read': read,
        'cache_create': create,
    }
    return up.estimate_cost(usage, prices)


def _period_filter(start, end, provider=None, project=None):
    clauses, args = ['day BETWEEN ? AND ?'], [start, end]
    for column, value in (('provider', provider), ('project', project)):
        if value:
            clauses.append(column + '=?')
            args.append(value)
    return ' AND '.join(clauses), args


def _rows_between(conn, start, end, provider=None, project=None):
    where, args = _period_filter(start, end, provider, project)
    return conn.execute(f'SELECT {_ROW_COLS} FROM file_daily WHERE {where}', args).fetchall()


def _tokens_between(conn, start, end, provider=None, project=None) -> int:
    where, args = _period_filter(start, end, provider, project)
    query = (
        'SELECT COALESCE(SUM(input+output+cache_read+cache_create),0) FROM file_daily WHERE '
        + where
    )
    return conn.execute(query, args).fetchone()[0] or 0


def _group(rows, dim, prices):
    """Rows grouped on one dimension: [{key, tokens, input, output, cache_read, cache_create,
    sessions, cost, turns}], most tokens first."""
    position = _DIM_IDX[dim]
    buckets: dict = {}
    session_paths: dict = {}
    for row in rows:
        key = row[position] or '(?)'
        entry = buckets.get(key)
        if entry is None:
            entry = buckets[key] = {
                'key': key,
                'tokens': 0,
                'input': 0,
                'output': 0,
                'cache_read': 0,
                'cache_create': 0,
                'cost': 0.0,
                'turns': 0,
            }
            session_paths[key] = set()
        fresh, out, read, create = _row_parts(row)
        entry['tokens'] += fresh + out + read + create
        entry['input'] += fresh
        entry['output'] += out
        entry['cache_read'] += read
        entry['cache_create'] += create
        entry['turns'] += row[_TURNS] or 0
        entry['cost'] += _row_cost(row, prices)
        session_paths[key].add(row[_PATH])
    grouped = []
    for key, entry in buckets.items():
        entry['sessions'] = len(session_paths[key])
        entry['cost'] = round(entry['cost'], 4)
        grouped.append(entry)
    grouped.sort(key=lambda item: -item['tokens'])
    return grouped


# ---------------------------------------------------------------------------
# summary(), memoised
# ---------------------------------------------------------------------------

# Opening the Usage page computes the SAME summary(this_month) three times: /usage/summary,
# /usage/insights (which calls summary) and /usage/tong-quan, three threads fighting over one
# Python interpreter. Measured on 15 thousand rows: 0.05 s each alone, 0.7-1.7 s for the page
# when they ran together. summary() is a PURE function of the index file, the price table and
# the period, so the key holds the resolved period (a new day is a new key) and a fingerprint
# of the .db file, its -wal file and the price table: any write (refresh, a test inserting
# rows, another process) changes the fingerprint and recomputes. Entries also expire after 30
# seconds so filesystems with coarse mtimes (whole seconds) cannot keep old numbers longer.
# A thread that arrives while the same key is being computed waits for it instead of
# computing it again.
_NHO_SUMMARY: dict = {}
_SUMMARY_LOCK = threading.Lock()
_SUMMARY_INFLIGHT: dict = {}
_NHO_SONG = 30.0
_SUMMARY_MAX = 32


def _index_fingerprint():
    marks = []
    for name in (str(DB_PATH), str(DB_PATH) + '-wal', str(getattr(up, '_PRICING_PATH', ''))):
        try:
            info = os.stat(name)
        except OSError:
            marks.append(None)
            continue
        # An EMPTY -wal counts as absent: SQLite creates it on connect and removes it when the
        # last connection closes, so one concurrent reader alone would change the fingerprint
        # while no data changed at all.
        marks.append((info.st_mtime_ns, info.st_size) if info.st_size else None)
    return tuple(marks)


def _fresh_cached(key):
    """Deep copy of a cached summary still within _NHO_SONG, or None. Caller holds the lock."""
    hit = _NHO_SUMMARY.get(key)
    if hit and time.monotonic() - hit[0] < _NHO_SONG:
        return copy.deepcopy(hit[1])
    return None


def summary(
    period: str = 'this_month', provider: str = None, project: str = None, today: date = None
) -> dict:
    """Token report for one period (see _summary_that), memoised on the index fingerprint."""
    key = (resolve_period(period, today), provider or None, project or None, _index_fingerprint())
    with _SUMMARY_LOCK:
        cached = _fresh_cached(key)
        if cached is not None:
            return cached
        gate = _SUMMARY_INFLIGHT.setdefault(key, threading.Lock())
    with gate:
        with _SUMMARY_LOCK:
            cached = _fresh_cached(key)
            if cached is not None:
                return cached
        report = None
        try:
            report = _summary_that(period, provider, project, today)
        finally:
            # Store the result and drop the "in progress" gate under ONE lock: dropping first
            # would leave a gap where a thread arriving right then finds nothing and computes
            # it all over again.
            with _SUMMARY_LOCK:
                if report is not None:
                    if len(_NHO_SUMMARY) >= _SUMMARY_MAX:
                        _NHO_SUMMARY.clear()
                    _NHO_SUMMARY[key] = (time.monotonic(), report)
                _SUMMARY_INFLIGHT.pop(key, None)
        return copy.deepcopy(report)


def _summary_that(
    period: str = 'this_month', provider: str = None, project: str = None, today: date = None
) -> dict:
    """Token report for one period: KPIs, breakdowns and a daily series, against the period before."""
    (cur_start, cur_end), (prev_start, prev_end) = resolve_period(period, today)
    start_s, end_s = cur_start.isoformat(), cur_end.isoformat()
    prev_s, prev_e = prev_start.isoformat(), prev_end.isoformat()
    prices = up.load_prices()
    claude_scope = provider in (None, '', 'all', 'claude')
    conn = _connect()
    try:
        rows = _rows_between(conn, start_s, end_s, provider, project)
        tokens_prev = _tokens_between(conn, prev_s, prev_e, provider, project)
        if claude_scope:
            waste = _waste_block(conn, start_s, end_s, project)
            where, args = 'day BETWEEN ? AND ?', [start_s, end_s]
            if project:
                where += ' AND project=?'
                args.append(project)
            gaps = conn.execute(
                'SELECT COUNT(*) FROM usage_projection_gaps WHERE ' + where, args
            ).fetchone()[0]
        else:
            waste = usage_waste.classify([], start_s, end_s)
            gaps = 0
    finally:
        conn.close()

    fresh = out = read = create = turns = 0
    cost = 0.0
    for row in rows:
        r_in, r_out, r_read, r_create = _row_parts(row)
        fresh += r_in
        out += r_out
        read += r_read
        create += r_create
        turns += row[_TURNS] or 0
        cost += _row_cost(row, prices)
    tokens = fresh + out + read + create
    billable_in = fresh + read + create
    sessions = len({row[_PATH] for row in rows})
    days = (cur_end - cur_start).days + 1
    change = round((tokens - tokens_prev) * 100.0 / tokens_prev, 1) if tokens_prev > 0 else None

    # Daily series from start to end, split by provider (anything else counts as 'api').
    series = {}
    cursor = cur_start
    while cursor <= cur_end:
        label = cursor.isoformat()
        series[label] = {
            'day': label,
            'claude': 0,
            'codex': 0,
            'api': 0,
            'total': 0,
            'turns': 0,
        }
        cursor += timedelta(days=1)
    for row in rows:
        cell = series.get(row[0])
        if cell is None:
            continue
        amount = _row_tokens(row)
        cell[row[1] if row[1] in _CHART_PROVIDERS else 'api'] += amount
        cell['total'] += amount
        cell['turns'] += row[_TURNS] or 0

    return {
        'period': period,
        'range': [start_s, end_s],
        'range_prev': [prev_s, prev_e],
        'filter': {'provider': provider, 'project': project},
        'coverage': {
            'improvement': {
                'status': 'partial' if gaps else 'no_known_gaps',
                'unresolved_observations': gaps,
                'totals': 'known_lower_bound' if gaps else 'observed',
                'scope': 'improvement_projection',
            }
        },
        'kpi': {
            'tokens': tokens,
            'tokens_prev': tokens_prev,
            'delta_pct': change,
            'per_day_avg': round(tokens / days, 1) if days else 0,
            'sessions': sessions,
            # Model calls in the period and the average tokens per call: the denominator of
            # every saving figure, since the context that is saved is paid PER CALL.
            'turns': turns,
            'avg_per_turn': round(tokens / turns) if turns else 0,
            'avg_per_session': round(tokens / sessions) if sessions else 0,
            'cache_hit': round(read / billable_in, 4) if billable_in else 0,
            'out_in_ratio': round(out / fresh, 3) if fresh else None,
            'cost_est': round(cost, 4),
            'input': fresh,
            'output': out,
            'cache_read': read,
            'cache_create': create,
        },
        'by_provider': _group(rows, 'provider', prices),
        'by_source': _group(rows, 'source', prices),
        'by_activity': _group(rows, 'activity', prices),
        'by_model': _group(rows, 'model', prices),
        'by_project': _group(rows, 'project', prices),
        'timeseries': [series[label] for label in sorted(series)],
        'waste': waste,
    }


def _waste_block(conn, start: str, end: str, project=None) -> dict:
    """The summary's "waste" block: Claude Code cache rebuilt after a long break or a model
    switch, and the share of input in long contexts (usage_waste.py). Read from the
    per-request rows starting one day before the period, so its first request still has the
    one before it. Never raises: a missing JSON1 extension or a broken row only empties it."""
    try:
        day_before = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
        try:
            payloads = conn.execute(
                'SELECT payload FROM usage_cli_requests '
                "WHERE json_extract(payload, '$.day') BETWEEN ? AND ?",
                (day_before, end),
            ).fetchall()
        except sqlite3.OperationalError:
            payloads = conn.execute('SELECT payload FROM usage_cli_requests').fetchall()
        requests = []
        for (payload,) in payloads:
            try:
                request = json.loads(payload)
            except (TypeError, ValueError):
                continue
            if not day_before <= str(request.get('day') or '') <= end:
                continue
            if project and request.get('project') != project:
                continue
            requests.append(request)
        return usage_waste.classify(requests, start, end)
    except Exception as exc:  # noqa: BLE001 - the page must open even if this block cannot be built
        print(f'[usage_index] waste: {type(exc).__name__}: {exc}', file=sys.stderr)
        return usage_waste.classify([], start, end)


def _short_tokens(count: int) -> str:
    count = int(count or 0)
    if count >= 1_000_000:
        return '%.1fM' % (count / 1_000_000)
    if count >= 1_000:
        return '%.0fk' % (count / 1_000)
    return str(count)


def _heaviest_session(start: str, end: str):
    conn = _connect()
    try:
        return conn.execute(
            'SELECT path, SUM(input+cache_read+cache_create) t FROM file_daily '
            'WHERE day BETWEEN ? AND ? GROUP BY path ORDER BY t DESC LIMIT 1',
            (start, end),
        ).fetchone()
    finally:
        conn.close()


def insights(period: str = 'this_month', today: date = None) -> list:
    """Suggested actions from a period's data, each {code, level, title, detail}; warn (act on
    it) comes before info (a hint)."""
    report = summary(period, today=today)
    kpi = report['kpi']
    total = kpi['tokens']
    billable = kpi['input'] + kpi['cache_read'] + kpi['cache_create']
    found = []

    def add(code, level, title, detail):
        found.append({'code': code, 'level': level, 'title': title, 'detail': detail})

    if billable >= MIN_BILLABLE_FOR_CACHE and kpi['cache_hit'] < CACHE_LOW:
        add(
            'cache_low',
            'warn',
            localefmt.chu('Cache hit thấp (%.0f%%)', 'Low cache hit (%.0f%%)')
            % (kpi['cache_hit'] * 100),
            localefmt.chu(
                'Đang nạp lại ngữ cảnh nhiều, tốn token. Cân nhắc /compact hoặc chia phiên để tận dụng cache.',
                'Context is being reloaded a lot, which costs tokens. Consider /compact or splitting the session to make use of the cache.',
            ),
        )

    background = next((x['tokens'] for x in report['by_activity'] if x['key'] == 'background'), 0)
    if total > 0 and background / total >= BACKGROUND_SHARE:
        add(
            'background_heavy',
            'warn',
            localefmt.chu(
                'Hoạt động ngầm chiếm %.0f%% token', 'Background activity uses %.0f%% of tokens'
            )
            % (background / total * 100),
            localefmt.chu(
                'Loop/lịch chạy nền đang ngốn nhiều (%s). Xem lại tần suất các loop hoặc tắt bớt.',
                'Background loops/schedules are using a lot (%s). Review how often the loops run or turn some off.',
            )
            % _short_tokens(background),
        )

    opus = sum(x['tokens'] for x in report['by_model'] if str(x['key']).startswith('claude-opus'))
    if total > 0 and opus / total >= EXPENSIVE_SHARE:
        add(
            'expensive_model',
            'info',
            localefmt.chu('Opus chiếm %.0f%% token', 'Opus uses %.0f%% of tokens')
            % (opus / total * 100),
            localefmt.chu(
                'Opus đắt gấp nhiều lần sonnet/haiku. Việc nhẹ cân nhắc hạ model ở trang Model.',
                'Opus costs many times more than sonnet/haiku. For light work, consider a smaller model on the Models page.',
            ),
        )

    heaviest = _heaviest_session(*report['range'])
    if heaviest and (heaviest[1] or 0) >= SESSION_BLOAT:
        size = _short_tokens(heaviest[1])
        add(
            'session_bloat',
            'warn',
            localefmt.chu(
                'Có phiên phình to (%s token vào)', 'A session has grown large (%s input tokens)'
            )
            % size,
            localefmt.chu(
                'Một phiên nạp %s token đầu vào. Cân nhắc tách phiên để giảm chi phí ngữ cảnh.',
                'One session loaded %s input tokens. Consider splitting the session to cut context cost.',
            )
            % size,
        )

    waste = report.get('waste') or {}
    cold = waste.get('cold') or {}
    if (cold.get('pct') or 0) >= COLD_WASTE_PCT:
        add(
            'cache_cold',
            'warn',
            localefmt.chu(
                'Cache nguội ngốn %.0f%% token vào Claude',
                'Cold cache took %.0f%% of Claude input tokens',
            )
            % cold['pct'],
            localefmt.chu(
                '%d lần quay lại chat sau hơn 1 giờ nghỉ phải đọc lại cả mạch (%s token). Naota tự mở mạch mới '
                'cho chat dài sau khi nghỉ; muốn giữ mạch thì bật Giữ ấm bộ nhớ đệm trong Đặt ngân sách.',
                '%d times a chat was resumed after more than an hour and re-read its whole thread (%s tokens). '
                'Naota opens a fresh thread for long chats after a break; to keep the thread, switch on cache keep-warm under Set a budget.',
            )
            % (cold.get('count') or 0, _short_tokens(cold.get('tokens') or 0)),
        )
    switch = waste.get('model_switch') or {}
    if (switch.get('pct') or 0) >= SWITCH_WASTE_PCT:
        add(
            'cache_model_switch',
            'info',
            localefmt.chu(
                'Đổi model giữa chat tốn %.0f%% token vào Claude',
                'Switching models mid-chat cost %.0f%% of Claude input tokens',
            )
            % switch['pct'],
            localefmt.chu(
                'Mỗi model có bộ nhớ đệm riêng, đổi model là đọc lại cả mạch (%d lần, %s token). Chọn model trước khi bắt đầu chat.',
                'Each model has its own cache, so a switch re-reads the whole thread (%d times, %s tokens). Pick the model before the chat starts.',
            )
            % (switch.get('count') or 0, _short_tokens(switch.get('tokens') or 0)),
        )

    previous = kpi['tokens_prev']
    if previous > 0 and total > 0:
        now_per_day = total / _span_days(report['range'])
        before_per_day = previous / _span_days(report['range_prev'])
        if before_per_day > 0 and now_per_day / before_per_day >= SPIKE_RATIO:
            add(
                'spike',
                'warn',
                localefmt.chu(
                    'Token/ngày tăng %.0f%% so kỳ trước',
                    'Tokens/day up %.0f%% on the previous period',
                )
                % ((now_per_day / before_per_day - 1) * 100),
                localefmt.chu(
                    'Mức tiêu thụ tăng đột biến. Kiểm tra nguồn tăng chính ở phần breakdown.',
                    'Usage spiked. Check the main source of the increase in the breakdown.',
                ),
            )

    found.sort(key=lambda item: item['level'] != 'warn')
    return found


def _span_days(bounds) -> int:
    first, last = (date.fromisoformat(value) for value in bounds)
    return max(1, (last - first).days + 1)


def nhip_engine(period: str = 'this_month', today: date = None) -> list:
    """Tokens PER TURN of each provider, split by activity, most expensive first.

    The question it answers: "for the same kind of work, which brain costs more?". Totals cannot
    tell, since the brain that runs more work naturally spends more; only dividing by the
    NUMBER OF TURNS compares them. And it is split by activity because a chat turn and a
    background turn carry very different context sizes.
    """
    (start, end), _previous = resolve_period(period, today)
    prices = up.load_prices()
    conn = _connect()
    try:
        rows = _rows_between(conn, start.isoformat(), end.isoformat())
    finally:
        conn.close()
    per_pair: dict = {}
    for row in rows:
        provider, activity = row[1] or '?', row[3] or '?'
        entry = per_pair.get((provider, activity))
        if entry is None:
            entry = per_pair[(provider, activity)] = {
                'provider': provider,
                'activity': activity,
                'tokens': 0,
                'turns': 0,
                'cost': 0.0,
            }
        entry['tokens'] += _row_tokens(row)
        entry['turns'] += row[_TURNS] or 0
        entry['cost'] += _row_cost(row, prices)
    ranked = []
    for entry in per_pair.values():
        if entry['turns'] <= 0:
            continue  # no denominator, nothing to compare
        entry['moi_luot'] = round(entry['tokens'] / entry['turns'])
        entry['cost_moi_luot'] = round(entry['cost'] / entry['turns'], 6)
        entry['cost'] = round(entry['cost'], 4)
        ranked.append(entry)
    ranked.sort(key=lambda item: -item['moi_luot'])
    return ranked


def _window_hours(hours) -> tuple:
    """(clamped hours as float, whole hour count >= 1) for the sliding-window helpers."""
    clamped = max(1.0, min(float(hours or 5.0), 24 * 7.0))
    return clamped, max(1, int(round(clamped)))


def cua_so(gio: float = 5.0, provider: str = None, now: datetime = None) -> dict:
    """Usage inside the SLIDING WINDOW of the last `gio` hours: {tokens, turns, gio, tu, den}.

    Not from file_daily: "how much is left in this window" answered by the DAY would say almost
    0 at 8am on the 1st even if the previous 5 hours burnt the whole quota. Claude and ChatGPT
    plans are metered over a sliding window of a few hours, so this is the right unit.

    The grain is the HOUR, so the window edge rounds out to the start of an hour, a slightly
    GENEROUS figure (it includes part of an older hour). Reporting more use than real beats
    the opposite.
    """
    gio, slots = _window_hours(gio)
    now = now or datetime.now(_tz())
    # Exactly `slots` HOUR MARKS, as dinh_cua_so counts. This once took now-5h and BETWEEN on
    # both ends, 6 marks against the peak's 5; dividing one by the other (main does, for the
    # ratio) inflated it by about 20%, and a steady pace read "120% of the highest", a
    # number that cannot be.
    first = now - timedelta(hours=slots - 1)
    hour_from, hour_to = first.strftime(_HOUR_FMT), now.strftime(_HOUR_FMT)
    query = (
        'SELECT COALESCE(SUM(tokens),0), COALESCE(SUM(turns),0) FROM file_hourly '
        'WHERE hour BETWEEN ? AND ?'
    )
    args = [hour_from, hour_to]
    if provider:
        query += ' AND provider=?'
        args.append(provider)
    conn = _connect()
    try:
        tokens, turns = conn.execute(query, args).fetchone()
    finally:
        conn.close()
    return {
        'tokens': tokens or 0,
        'turns': turns or 0,
        'gio': gio,
        'tu': hour_from,
        'den': hour_to,
        'moc_reset': (first + timedelta(hours=slots)).isoformat(),
    }


def luot_theo_ngay(
    period: str = 'this_month',
    nguon: tuple = ('naota',),
    bo_subagent: bool = True,
    today: date = None,
) -> list:
    """[{day, turns}] of the turns NAOTA itself ran: the denominator of the savings figures.

    Not `summary()["timeseries"]["turns"]`: that adds the turns of EVERY row, source='manual'
    included, i.e. sessions the owner opened with `claude` in a terminal in any repo on the same
    machine. Those turns never pass through Naota's prompt, so Naota's saving mode makes none of
    them cheaper. Counting them inflates the saving many times over, and on a machine used for
    both Naota and hand-run Claude Code the inflated part can exceed the real one.

    'subagent' is left out as well: sub-agents an engine spawns carry their own prompt, not the
    context Naota's saving trims. Undercounting beats boasting.
    """
    (start, end), _previous = resolve_period(period, today)
    clauses, args = ['day BETWEEN ? AND ?'], [start.isoformat(), end.isoformat()]
    if nguon:
        clauses.append('source IN (%s)' % ','.join('?' * len(nguon)))
        args += list(nguon)
    if bo_subagent:
        clauses.append("activity<>'subagent'")
    query = 'SELECT day, COALESCE(SUM(turns),0) FROM file_daily WHERE %s GROUP BY day ORDER BY day'
    conn = _connect()
    try:
        rows = conn.execute(query % ' AND '.join(clauses), args).fetchall()
    finally:
        conn.close()
    return [{'day': day, 'turns': turns or 0} for day, turns in rows]


def dinh_cua_so(gio: float = 5.0, ngay_gan_day: int = 60, now: datetime = None) -> dict:
    """The HEAVIEST `gio`-hour window seen in the last `ngay_gan_day` days: {tokens, hour}.

    The only way to say "where you are against yourself" when the vendor does NOT publish the
    limit as a number. The highest level reached without being blocked is a real lower bound:
    less exact than an official figure, but real and specific to each owner.
    """
    gio, slots = _window_hours(gio)
    now = now or datetime.now(_tz())
    since = (now - timedelta(days=max(1, int(ngay_gan_day)))).strftime(_HOUR_FMT)
    conn = _connect()
    try:
        rows = conn.execute(
            'SELECT hour, SUM(tokens) FROM file_hourly WHERE hour>=? GROUP BY hour ORDER BY hour',
            (since,),
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        return {'tokens': 0, 'hour': '', 'gio': gio}
    # Slide over a CONTINUOUS run of hours: the database has holes (an idle hour has no row), so
    # they are filled first, or "5 hours" would become 5 active hours spread over a week and
    # inflate the peak absurdly.
    per_hour = {hour: amount or 0 for hour, amount in rows}
    cursor = datetime.strptime(rows[0][0], _HOUR_FMT).replace(tzinfo=_tz())
    last = datetime.strptime(rows[-1][0], _HOUR_FMT).replace(tzinfo=_tz())
    labels, amounts = [], []
    while cursor <= last:
        label = cursor.strftime(_HOUR_FMT)
        labels.append(label)
        amounts.append(per_hour.get(label, 0))
        cursor += timedelta(hours=1)
    running, peak, peak_hour = 0, 0, ''
    for index, amount in enumerate(amounts):
        running += amount
        if index >= slots:
            running -= amounts[index - slots]
        if running > peak:
            peak, peak_hour = running, labels[index]
    return {'tokens': peak, 'hour': peak_hour, 'gio': gio}


def theo_gio(gio_cua_so: float = 5.0, now: datetime = None) -> dict:
    """Three HOURLY views for the Usage page (asked for as "make the usage part more useful",
    with a picture of an hourly token tracker).

    - `gio_24`: the last 24 hours, tokens per hour split by provider. A DAILY chart cannot say
      "what burnt tokens this morning", and the "Today" chip shows a single bar.
    - `cua_so`: the `gio_cua_so`-hour sliding-window total at EACH of those 24 hours. The current
      window figure is a single point; this line shows whether it is rising or falling and when
      it last peaked.
    - `nhiet_7`: average tokens per day for each HOUR OF THE DAY (0..23) over the last 7 whole
      days, to see when the AI is busy and when it is quiet (good slots for background work).

    Same grain and source as `cua_so` and `dinh_cua_so`: local hours of file_hourly.
    """
    now = now or datetime.now(_tz())
    slots = max(1, int(round(float(gio_cua_so or 5.0))))
    this_hour = now.replace(minute=0, second=0, microsecond=0)
    last_24 = [this_hour - timedelta(hours=23 - offset) for offset in range(24)]
    midnight = this_hour.replace(hour=0)
    week_start = midnight - timedelta(days=7)
    since = min(last_24[0] - timedelta(hours=slots - 1), week_start).strftime(_HOUR_FMT)
    conn = _connect()
    try:
        rows = conn.execute(
            'SELECT hour, provider, COALESCE(SUM(tokens),0), COALESCE(SUM(turns),0) FROM file_hourly '
            'WHERE hour>=? GROUP BY hour, provider',
            (since,),
        ).fetchall()
    finally:
        conn.close()
    by_hour: dict = {}
    for hour, provider, tokens, turns in rows:
        cell = by_hour.get(hour)
        if cell is None:
            cell = by_hour[hour] = {'claude': 0, 'codex': 0, 'api': 0, 'total': 0, 'turns': 0}
        cell[provider if provider in _CHART_PROVIDERS else 'api'] += tokens or 0
        cell['total'] += tokens or 0
        cell['turns'] += turns or 0

    def hour_total(moment) -> int:
        return by_hour.get(moment.strftime(_HOUR_FMT), {}).get('total', 0)

    per_hour = []
    window = []
    for moment in last_24:
        label = moment.strftime(_HOUR_FMT)
        cell = by_hour.get(label) or {}
        per_hour.append(
            {
                'hour': label,
                'gio': moment.hour,
                'claude': cell.get('claude', 0),
                'codex': cell.get('codex', 0),
                'api': cell.get('api', 0),
                'total': cell.get('total', 0),
                'turns': cell.get('turns', 0),
            }
        )
        window.append(
            {
                'hour': label,
                'gio': moment.hour,
                'tokens': sum(hour_total(moment - timedelta(hours=back)) for back in range(slots)),
            }
        )

    # 7 WHOLE days: today is still in progress and its morning would drag the averages down.
    per_clock_hour = [0] * 24
    active_days = set()
    for label, cell in by_hour.items():
        try:
            moment = datetime.strptime(label, _HOUR_FMT).replace(tzinfo=_tz())
        except ValueError:
            continue
        if week_start <= moment < midnight:
            per_clock_hour[moment.hour] += cell['total']
            if cell['total']:
                active_days.add(moment.date())
    day_count = len(active_days)
    averages = [round(amount / day_count) if day_count else 0 for amount in per_clock_hour]
    return {
        'gio_cua_so': slots,
        'gio_24': per_hour,
        'cua_so': window,
        'nhiet_7': {'tb_moi_gio': averages, 'so_ngay': day_count},
    }


def totals_by(dim: str, provider: str = None) -> dict:
    """All-time token totals on one dimension, for tests and a raw breakdown:
    {value: {input, output, cache_read, cache_create, sessions}}."""
    if dim not in _TOTAL_DIMS:
        raise ValueError('dim khong hop le: %s' % dim)
    query = (
        f'SELECT {dim}, SUM(input), SUM(output), SUM(cache_read), SUM(cache_create), '
        'COUNT(DISTINCT path) FROM file_daily'
    )
    args = []
    if provider:
        query += ' WHERE provider=?'
        args.append(provider)
    query += f' GROUP BY {dim}'
    conn = _connect()
    try:
        rows = conn.execute(query, args).fetchall()
    finally:
        conn.close()
    totals = {}
    for value, fresh, out, read, create, sessions in rows:
        totals[value] = {
            'input': fresh or 0,
            'output': out or 0,
            'cache_read': read or 0,
            'cache_create': create or 0,
            'sessions': sessions or 0,
        }
    return totals
