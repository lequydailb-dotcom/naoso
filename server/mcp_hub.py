"""The NAOTA tool hub: one MCP endpoint that every engine talks to.

CLI engines (Claude Code, Codex, Grok, Antigravity) see it as a single http MCP server named
"naota"; API engines call `discover_all()` and `handle_http()` in process. The hub merges the
tools of every connection under namespaced names, enforces the three permission levels and the
loop mode in code (never in the prompt), keeps the audit log, caches tool tables, rate limits
connections and serves the built-in `naota_*` tools.

Permission check: `mcp_catalog.allowed(connector, connection perm, run mode, tool, args)`. The
mode arrives in the X-Naota-Mode header (CLI engines) or as an argument (API engines).
"""

import asyncio
import contextlib
import contextvars
import fnmatch
import hashlib
import json
import os
import re
import secrets as _secrets  # mints and compares the hub token
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, unquote

import agent_recall
import chatbot_doc_tools
import code_mode
import coding_files

# NAOTA modules, grouped by area
import config
import default_brain
import delivery_ledger
import doc_text
import hub_trace
import job_recipes
import kept
import localefmt
import main_prompt_rendering
import mcp_catalog
import mcp_client
import mcp_store
import once_ledger
import order_receipt
import scout
import secret_guard
import section_select
import send_receipt
import skill_finder
import skill_router
import skill_usage
import team_gate
import tool_finder
import tool_images
import tool_pins
import tool_result_reuse
import tool_result_shaper
import tool_result_tools
import turn_context
import turn_ledger
import wiki_recall
import zalo_sent_ledger
import zalo_voice_history
from config import STATE_DIR
from fastapi.responses import JSONResponse, Response

_TOKEN_PATH = STATE_DIR / '.hub_token'
_AUDIT_PATH = STATE_DIR / 'mcp_audit.jsonl'

# Tool table cache lifetimes, in seconds.
#   _CACHE_TTL              a complete table is fresh this long.
#   _CACHE_TTL_THIEU        a table that misses a source (timed out or failed) is fresh only this
#                           long, so the next turn gets another chance to reach that source. CLI
#                           engines read the tool list once per session, so freezing a partial list
#                           for a whole minute would cost a whole chat its missing tools.
#   _CACHE_STALE_MAX        a complete table older than its TTL is still handed out (up to this
#                           age) while a background refresh dials the sources again.
#   _CACHE_STALE_THIEU_MAX  once two dials in a row miss the same sources, the partial table is
#                           handed out (up to this age) and the next dial runs in the background.
#                           A dead source that accepts the connection would otherwise add its full
#                           timeout to every turn.
# A change to the connection store (its mtime) or invalidate_cache() drops entries at once.
_CACHE_TTL = 60
_CACHE_TTL_THIEU = 10
_CACHE_STALE_MAX = 900
_CACHE_STALE_THIEU_MAX = 300
# Most entries kept. One entry is a whole tool table and keys that carry a session id never come
# back, so the oldest entries are evicted past this count.
_CACHE_MAX = 48

_refreshing: set = set()  # cache keys with a background refresh in flight
# (mode, vault root, ...) -> {'tools', 'route', 'ts', 'mtime', ...}
_cache = {}
_cache_epoch = 0  # bumped by invalidate_cache(), so a discovery already running drops its result
# connection id -> deque of call timestamps
_rate = {}
_IMAGE_SUFFIXES = {'.heic', '.bmp', '.webp', '.gif', '.jpeg', '.jpg', '.png'}


# ---- hub bearer token and address ----

# Used only when the state directory cannot be written. It is random per process, never a constant.
_mem_token = None


def _token_on_disk():
    if not _TOKEN_PATH.exists():
        return ''
    return _TOKEN_PATH.read_text(encoding='utf-8').strip()


# Every /hub/mcp request checks its Bearer against this value; keeping it in memory spares the
# event loop a file read per request (a stalled disk used to freeze the hub).
_TOKEN = kept.Value(lambda: _token_on_disk(), key=lambda: str(_TOKEN_PATH), name='hub token')


def _fresh_token_on_disk() -> str:
    """Create a new bearer, store it with owner-only permissions and return it."""
    minted = _secrets.token_urlsafe(32)
    _TOKEN_PATH.write_text(minted, encoding='utf-8')
    _TOKEN.drop()
    with contextlib.suppress(Exception):
        os.chmod(_TOKEN_PATH, 0o600)
    return minted


def hub_token() -> str:
    global _mem_token
    try:
        return _TOKEN.get() or _fresh_token_on_disk()
    except Exception as exc:
        print(f'[hub] token: {exc}', file=sys.stderr)
        _mem_token = _mem_token or _secrets.token_urlsafe(32)
        return _mem_token


def hub_port() -> int:
    raw_port = os.getenv('NAOTA_PORT', '7777')
    try:
        return int(raw_port)
    except ValueError:
        return 7777


def hub_url() -> str:
    return 'http://127.0.0.1:%d/hub/mcp' % hub_port()


def hide_hub_token(text: str) -> str:
    """Mask the hub bearer inside `text`.

    Some engine configs written by Naota live inside a brain and carry the bearer. File tools may
    still return those files, but never the key to the whole hub."""
    if not text or not isinstance(text, str):
        return text
    try:
        secret = hub_token()
    except Exception:  # noqa: BLE001
        return text
    if not secret or secret not in text:
        return text
    return text.replace(secret, '[hub token hidden]')


_STATE_CODE_FOLDERS = ('plugins', 'packs', '.staging', '__pycache__')


def vault_header_refused(p: 'str | Path') -> bool:
    """True when a vault path sent by a client points at Naota's own state rather than a brain.

    The state directory, any folder above it, and its code or secret folders (plugins, packs,
    dot folders) are refused, since the hub would otherwise read session stores or write files
    the server loads as Python. Brains under BRAINS_DIR stay valid even when BRAINS_DIR lives
    inside the state directory; BRAINS_DIR itself is not a brain."""
    try:
        target = Path(p).resolve()
        state_root = Path(STATE_DIR).resolve()
    except (OSError, ValueError):
        return True
    if target == state_root or target in state_root.parents:
        return True
    if state_root not in target.parents:
        return False
    with contextlib.suppress(OSError, ValueError):
        brains_root = _brains_dir().resolve()
        brains_inside_state = brains_root == state_root or state_root in brains_root.parents
        under_brains = target == brains_root or brains_root in target.parents
        if brains_root != state_root and under_brains and brains_inside_state:
            return target == brains_root
    try:
        first_part = target.relative_to(state_root).parts[0].lower()
    except (ValueError, IndexError):
        return True
    return first_part.startswith('.') or first_part in _STATE_CODE_FOLDERS


def allow_patterns() -> list:
    """--allowedTools pattern for loops: every hub tool is named mcp__naota__*."""
    return ['mcp__naota']


# Tools only the owner's own sessions may see. A dedicated bot with write or full rights gets hub
# tools while a stranger steers its model, so these are removed by `discover_all(for_bot=True)`
# before the lazy tier (a customer cannot reach them through `naota_run_tool` either). Bot paths
# pass that flag directly (API engines) or through the X-Naota-Bot header (Claude Code).
OWNER_ONLY_TOOLS = frozenset(
    {
        # reads every logged customer chat and retunes the bot itself
        'naota_reply_policy',
        'naota_reply_policy_tune',
        # team chats and assistant files
        'naota_team',
        'naota_memory',
        # fetches addresses on a schedule and messages the owner
        'naota_watch',
        # browses signed in as the owner; discover_all also hides that browser's tools from bots
        'naota_login',
        # decides which notices reach the owner
        'naota_notify',
        # renames Naota Core in the owner's brain
        'naota_core_name',
        # picks the model background jobs run on
        'naota_tune',
        # rewrites assistants, skills and memory, updates and restarts the install
        'naota_improve',
        # rewrites a project's instructions, notes, files and links
        'naota_project',
        # writes code that runs inside the server
        'naota_plugin',
        # a bot must not turn the owner's server into a web reader for anyone who writes in
        'naota_web_search',
        'naota_web_fetch',
        # lists, reads and messages every customer of the shop
        'inbox_find',
        'inbox_reply',
        # adds an MCP server to the store every brain shares
        'naota_add_mcp',
    }
)


# ---- audit log ----

_AUDIT_ROTATE_BYTES = 5_000_000


def _audit_append(rec) -> None:
    try:
        if _AUDIT_PATH.exists() and _AUDIT_PATH.stat().st_size > _AUDIT_ROTATE_BYTES:
            _AUDIT_PATH.replace(_AUDIT_PATH.with_suffix('.jsonl.1'))
        line = json.dumps(rec, ensure_ascii=False)
        with _AUDIT_PATH.open('a', encoding='utf-8') as handle:
            handle.write(line + '\n')
    except Exception as exc:
        print(f'[hub audit] {exc}', file=sys.stderr)


def forget_rate(conn_id: str) -> None:
    """Drop the rate counter of a deleted connection so its id does not linger in memory."""
    _rate.pop(conn_id, None)


def _scrubbed_lines(raw_lines, conn_id, drop):
    """(kept lines, count of lines that belonged to `conn_id`)."""
    kept_lines = []
    hits = 0
    for raw in raw_lines:
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            kept_lines.append(raw)  # a broken line is not ours to judge
            continue
        if entry.get('conn_id') != conn_id:
            kept_lines.append(raw)
            continue
        hits += 1
        if not drop:
            entry['label'] = ''
            kept_lines.append(json.dumps(entry, ensure_ascii=False))
    return kept_lines, hits


def audit_scrub(conn_id: str, drop: bool = False) -> int:
    """Clean the audit log for a deleted connection; return how many lines it touched.

    By default only the label (the one field naming a person or shop) is blanked and the line
    stays, so the log still shows that the connection called a tool at that time. Removing the
    lines needs `drop=True`, which only the user may choose. The file is rewritten through a temp
    file and replace, because `_audit_append` writes without a lock."""
    if not conn_id or not _AUDIT_PATH.exists():
        return 0
    try:
        raw_lines = _AUDIT_PATH.read_text(encoding='utf-8').splitlines()
    except OSError as exc:
        print(f'[hub audit] doc de don: {exc}', file=sys.stderr)
        return 0
    remaining, hits = _scrubbed_lines(raw_lines, conn_id, drop)
    if hits == 0:
        return 0
    body = '\n'.join(remaining) + '\n' if remaining else ''
    try:
        staging = _AUDIT_PATH.with_suffix('.jsonl.tmp')
        staging.write_text(body, encoding='utf-8')
        staging.replace(_AUDIT_PATH)
    except OSError as exc:
        print(f'[hub audit] ghi lai: {exc}', file=sys.stderr)
        return 0
    return hits


def audit_tail(limit=50, conn_id=None) -> list:
    try:
        if not _AUDIT_PATH.exists():
            return []
        newest_first = reversed(_AUDIT_PATH.read_text(encoding='utf-8').splitlines())
        picked = []
        for raw in newest_first:
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if conn_id and entry.get('conn_id') != conn_id:
                continue
            picked.append(entry)
            if len(picked) >= limit:
                break
        return picked
    except Exception:
        return []


def _now_stamp() -> str:
    return datetime.now().isoformat(timespec='seconds')


def note_query_answer(tool: str, sent_chars: int):
    """Log one naota_query answer: what the model read instead of the pages it queried."""
    entry = dict(ts=_now_stamp(), conn_id='naota-query', label='naota_query')
    entry.update(tool=tool or 'naota_query', raw_chars=0)
    entry.update(sent_chars=int(sent_chars or 0), shape='query')
    _sizes_append(entry)


# Shapes that count as "handed to a model" in the size report. 'repeat' is an identical result
# given back as a reference (tool_result_reuse); 'raw' and 'query' are naota_query's own pages and
# answers; 'sections' is a skill loaded in parts.
_REPORTED_SHAPES_EXTRA = frozenset({'sections', 'repeat', 'query', 'raw'})
_STORED_SHAPES = ('table', 'preview', 'text_preview')


def _fold_size_line(entry, totals, per_source):
    raw_len = int(entry.get('raw_chars') or 0)
    sent_len = int(entry.get('sent_chars') or 0)
    source = str(entry.get('label') or entry.get('conn_id') or '')
    bucket = per_source.setdefault(
        (source, str(entry.get('tool') or '')), {'calls': 0, 'raw_chars': 0, 'sent_chars': 0}
    )
    for target in (totals, bucket):
        target['calls'] = target['calls'] + 1
        target['raw_chars'] = target['raw_chars'] + raw_len
        target['sent_chars'] = target['sent_chars'] + sent_len
    # results too small to log one by one ride along on this line and were handed over whole
    small_len = int(entry.get('small_chars') or 0)
    totals['calls'] += int(entry.get('small_calls') or 0)
    totals['raw_chars'] += small_len
    totals['sent_chars'] += small_len
    if entry.get('shape') in _STORED_SHAPES:
        totals['stored'] += 1
    if raw_len > tool_result_shaper.INLINE_MAX_DEFAULT:
        totals['over_cap'] += 1


def _chars_per_token() -> float:
    try:
        runtime = config.read_settings().get('context_runtime') or {}
        return float(runtime.get('estimate_chars_per_token') or 3.0)
    except Exception:  # noqa: BLE001
        return 3.0


def result_size_stats(days: int = 7, top: int = 10):
    """Summarise the sizes log: how big connection results were and how much a model got.

    Counts only results a model read (tool_result_shaper.MODEL_KINDS) plus naota_query's own pages
    and answers. The log keeps two files of up to 5 MB, so a busy install may cover fewer than
    `days`; `since` reports the oldest line used."""
    days = min(90, max(1, int(days or 7)))
    # compared as text against the log's own `ts` strings
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec='seconds')
    wanted = tool_result_shaper.MODEL_KINDS | _REPORTED_SHAPES_EXTRA
    totals = dict.fromkeys(('calls', 'raw_chars', 'sent_chars', 'stored', 'over_cap'), 0)
    per_source = {}
    oldest = ''
    for log_file in (_SIZES_PATH.with_suffix('.jsonl.1'), _SIZES_PATH):
        try:
            if not log_file.exists():
                continue
            with log_file.open('r', encoding='utf-8') as handle:
                for raw in handle:
                    try:
                        entry = json.loads(raw)
                    except ValueError:
                        continue
                    stamp = str(entry.get('ts') or '')
                    if entry.get('shape') not in wanted or stamp < cutoff:
                        continue
                    if not oldest or stamp < oldest:
                        oldest = stamp
                    _fold_size_line(entry, totals, per_source)
        except OSError:
            continue
    # small results not yet flushed to the log
    with _small_lock:
        pending_calls = _small_tally['calls']
        pending_chars = _small_tally['chars']
    totals['calls'] += pending_calls
    totals['raw_chars'] += pending_chars
    totals['sent_chars'] += pending_chars
    saved = max(0, totals['raw_chars'] - totals['sent_chars'])

    def savings(item):
        return item[1]['raw_chars'] - item[1]['sent_chars']

    biggest = sorted(per_source.items(), key=savings, reverse=True)[:top]
    report = {'days': days, 'since': oldest}
    report.update(totals)
    report['saved_chars'] = saved
    report['saved_pct'] = (
        round(saved * 100 / totals['raw_chars'], 1) if totals['raw_chars'] else 0.0
    )
    report['saved_tokens_est'] = int(saved / max(1.0, _chars_per_token()))
    report['shaping_on'] = bool(tool_result_shaper.settings().get('on'))
    report['by_tool'] = [{'source': pair[0], 'tool': pair[1], **counts} for pair, counts in biggest]
    return report


# ---- per-connection rate limit (catalog rate_limit.calls_per_min, e.g. Zalo anti-spam) ----


def _rate_ok(conn_id, connector) -> bool:
    per_minute = ((connector or {}).get('rate_limit') or {}).get('calls_per_min')
    if not per_minute:
        return True
    recent = _rate.setdefault(conn_id, deque())
    moment = time.time()
    while recent and moment - recent[0] > 60:
        recent.popleft()
    has_room = len(recent) < int(per_minute)
    if has_room:
        recent.append(moment)
    return has_room


# ---- guarded calls: hard permission layer, audit and result shaping ----

_SIZES_PATH = STATE_DIR / 'tool_result_sizes.jsonl'


def _sizes_append(rec) -> None:
    """Append one size line (how big a result was, how much a model got). Kept apart from the
    audit log so that log stays about who called what. A meter never fails a tool call."""
    try:
        if _SIZES_PATH.exists() and _SIZES_PATH.stat().st_size > _AUDIT_ROTATE_BYTES:
            _SIZES_PATH.replace(_SIZES_PATH.with_suffix('.jsonl.1'))
        line = json.dumps(rec, ensure_ascii=False)
        with _SIZES_PATH.open('a', encoding='utf-8') as handle:
            handle.write(line + '\n')
    except Exception as exc:  # noqa: BLE001
        print(f'[hub sizes] {exc}', file=sys.stderr)


# Small results are counted in memory instead of costing a file write each on the event loop;
# the counts are flushed with the next line that does get written.
_small_tally = {'calls': 0, 'chars': 0}
_small_lock = threading.Lock()
_SHAPE_POOL = ThreadPoolExecutor(max_workers=3, thread_name_prefix='naota-shape')


def _shape_and_log(text: str, fn, conn, tool, scope):
    """Runs on a worker thread for `_shaped_call`: shape (maybe store) and log the size line."""
    shaped = tool_result_shaper.shape(text, tool=fn, conn_id=conn['id'], scope=scope)
    with _small_lock:
        pending = (_small_tally['calls'], _small_tally['chars'])
        _small_tally['calls'] = 0
        _small_tally['chars'] = 0
    # 'raw' means naota_query read the pages for itself: nothing reached a model
    handed = 0 if shaped.kind == 'raw' else shaped.sent_chars
    entry = {
        'ts': _now_stamp(),
        'conn_id': conn['id'],
        'label': conn.get('label'),
        'tool': tool,
        'raw_chars': shaped.raw_chars,
        'sent_chars': handed,
        'shape': shaped.kind,
    }
    if pending[0]:
        entry['small_calls'] = pending[0]
        entry['small_chars'] = pending[1]
    _sizes_append(entry)
    return shaped  # the caller reads .text / .kind / .ref


# One-line mentions placed in the tool search description, so a model knows these exist.
SCOUT_HINT = (
    ' naota_scout(task): giao model nền ĐỌC dữ liệu nặng (nhiều nguồn, '
    'nhiều trang, kỳ dài) rồi chỉ trả về kết luận; gọi qua {run}.'
)
CODE_MODE_HINT = (
    ' naota_code(code): a Python script that chains tool reads (writes only via a '
    'Full-access custom API) and returns only what it prints; call via {run}.'
)


def _shape_view(result, name, scope) -> str:
    """Shape an explicit `result_view` of naota_run_tool and count it as read by the model."""
    view = tool_result_shaper.shape(result, tool=name, scope=scope)
    _sizes_append(
        {
            'ts': _now_stamp(),
            'conn_id': 'naota-view',
            'label': 'result_view',
            'tool': name,
            'raw_chars': 0,
            'sent_chars': view.sent_chars,
            'shape': 'query',
        }
    )
    return view.text


def _note_recipe_read(ent, fn, args, text, ref):
    """Record a plain read made inside a recurring job, for its replay recipe (job_recipes)."""
    job_name = str((turn_context.current() or {}).get('job') or '')
    if not job_name or not tool_result_tools.is_plain_read(ent, args):
        return
    succeeded = not text.lstrip().startswith('ERROR:')
    job_recipes.note_call(job_name, fn, args, ok=succeeded, ref=ref)


def _shaped_call(call, ent: dict, fn, scope):
    """Outermost wrapper of a connection tool: shape its result for whoever reads it.

    It sits outside the permission guard and plugin hooks so `post_tool_call` hooks still see the
    real result. Internal callers get the result untouched. A model's loop gets errors and small
    results verbatim and large results stored and replaced by a referenced view, parsed off the
    event loop. `scope` is the brain the tool list belongs to; only its turns can read a stored
    result back."""
    conn = ent['conn']
    tool = ent['tool']

    async def invoke(args):
        reader = tool_result_shaper.audience()
        # during a model turn, images the tool returns are saved to the brain and shown in chat
        with tool_images.saving_to(scope if reader else '', tool):
            outcome = await call(args)
        if reader == '':
            return outcome
        if tool == zalo_voice_history.TOOL:
            # add what each Zalo voice message said
            outcome = await zalo_voice_history.enrich(outcome)
        text = str(outcome) if not isinstance(outcome, str) else outcome
        if len(text) >= tool_result_shaper.MIN_SHAPE_CHARS:
            # a small dedicated pool: parsing holds the GIL, and many parses at once on the shared
            # pool starved the event loop (see test_tool_result_scale)
            snapshot = contextvars.copy_context()
            loop = asyncio.get_running_loop()
            shaped = await loop.run_in_executor(
                _SHAPE_POOL, snapshot.run, _shape_and_log, text, fn, conn, tool, scope
            )
        else:
            shaped = tool_result_shaper.shape(text, tool=fn, conn_id=conn['id'], scope=scope)
            with _small_lock:
                _small_tally['calls'] += 1
                _small_tally['chars'] += len(text)
        if shaped.kind in tool_result_shaper.MODEL_KINDS:
            _note_recipe_read(ent, fn, args, text, shaped.ref)
        if shaped.kind not in tool_result_shaper.CHANGED_KINDS:
            return outcome
        return shaped.text

    return invoke


def _wraps_outside_call(ent) -> bool:
    """A callable entry that belongs to a connection or a plugin."""
    if not ent.get('call'):
        return False
    return bool(ent.get('conn')) or ent.get('source_type') == 'plugin'


def add_send_receipts(route: dict) -> dict:
    """Make sending tools end their result with a delivery line (sent, failed or unknown), so a
    bot never guesses whether a message went out (send_receipt). Applied outside shaping, the
    guard and plugin hooks."""
    for route_key, ent in route.items():
        tool_name = ent.get('tool') or route_key
        if not _wraps_outside_call(ent) or ent.get('effect') == 'read':
            continue
        if send_receipt.is_send_tool(tool_name):
            ent['call'] = send_receipt.wrap(ent['call'], tool_name)
    return route


def add_order_receipts(route: dict) -> dict:
    """Let order tools note the orders the POS confirmed or returned, so a bot turn can attach
    this customer's orders to the profile (order_receipt). Results are left unchanged."""
    for route_key, ent in route.items():
        tool_name = ent.get('tool') or route_key
        if not _wraps_outside_call(ent):
            continue
        creates = ent.get('effect') != 'read' and order_receipt.is_order_tool(tool_name)
        if creates:
            ent['call'] = order_receipt.wrap(ent['call'], tool_name)
        elif order_receipt.is_order_lookup_tool(tool_name):
            ent['call'] = order_receipt.wrap_lookup(ent['call'], tool_name)
    return route


def _audit_record(conn, tool, mode, cls, ok, ms, err, args):
    record = {
        'ts': _now_stamp(),
        'conn_id': conn['id'],
        'connector': conn.get('connector_id'),
        'label': conn.get('label'),
        'tool': tool,
        'mode': mode,
        'cls': cls,
        'ok': ok,
        'ms': ms,
        'err': err,
        'args_keys': sorted((args or {}).keys()),
    }
    record.update(team_gate.audit_fields())
    return record


def _rate_refusal(conn) -> str:
    label = conn.get('label')
    return (
        f"Kết nối '{label}' vượt giới hạn tần suất (chống spam/khoá tài khoản). "
        'Chờ 1 phút rồi thử lại.'
    )


def _guard(ent: dict, fn, mode):
    """Wrap one MCP route entry in an async call that checks permissions and writes the audit."""
    conn = ent['conn']
    tool = ent['tool']
    server_url = (ent.get('spec') or {}).get('url') or conn.get('url')
    # a server that enforces read-only itself (Supabase read_only=true) may run a plain SELECT
    connector = mcp_catalog.with_server_read_only(
        mcp_catalog.get(conn.get('connector_id')), {'url': server_url}
    )

    def _direct(call_args):
        return mcp_client.call_route({fn: {'spec': ent['spec'], 'tool': tool}}, fn, call_args)

    async def _send(call_args):
        # a Zalo message sent by a model is noted first so the inbox files it as Naota's work,
        # not the owner typing (zalo_sent_ledger)
        if not zalo_sent_ledger.is_send_tool(tool):
            return await _direct(call_args)
        return await zalo_sent_ledger.sending(conn['id'], tool, call_args, _direct)

    async def invoke(args):
        cls = mcp_catalog.classify(connector, tool, args)
        ok, why = mcp_catalog.allowed(connector, conn.get('perm'), mode, tool, args)
        needs_owner = False
        if cls != 'read' and mode == team_gate.HUB_MODE:
            # A gated Team step: anything but a read is an outside action. The connection must
            # allow it at full, and then only the owner's approval of this exact call lets it
            # through (team_gate). No live gate means refused.
            full_ok, full_why = mcp_catalog.allowed(connector, conn.get('perm'), 'full', tool, args)
            ok = False
            why = '' if full_ok else full_why
            needs_owner = bool(full_ok)
        if (ok or needs_owner) and not _rate_ok(conn['id'], connector):
            ok = needs_owner = False
            why = _rate_refusal(conn)
        if needs_owner:
            # asked only after the rate check, so a refused call never spends the approval
            where = conn.get('label') or conn.get('connector_id') or ''
            ok, why = await asyncio.to_thread(team_gate.hub_check, fn, args, f'{where}: {tool}')
            if why.startswith('ERROR: '):
                why = why[len('ERROR: ') :]
        if not ok:
            _audit_append(_audit_record(conn, tool, mode, cls, False, 0, why[:200], args))
            return 'ERROR: ' + why
        started = time.time()
        if cls == 'read':
            outcome = await _send(args)
        else:
            # outside action: mark the turn (turn_ledger), act once (once_ledger), note deliveries
            session = (turn_context.current() or {}).get('session_id') or ''
            turn_ledger.mark_acted(str(session))
            outcome = await once_ledger.run(fn, args, _send)
            delivery_ledger.note_call(args, outcome)
        as_text = str(outcome)
        failed = as_text.startswith('ERROR:')
        elapsed_ms = int((time.time() - started) * 1000)
        _audit_append(
            _audit_record(
                conn, tool, mode, cls, not failed, elapsed_ms, as_text[:200] if failed else '', args
            )
        )
        if cls == 'read' and not failed:
            # product photos a read returns may be sent to a dedicated bot's chat (bot_images);
            # never links that came in through the arguments
            import bot_images as images_for_bot

            images_for_bot.note_tool_result(outcome, args)
        if failed:
            # Keep the service's own words but add a diagnosis for familiar error families: a bare
            # "caller does not have permission" once led a model to blame Naota's hub.
            diagnosis = chan_doan_loi(as_text.split('ERROR:', 1)[1].strip(), conn['id'])
            if diagnosis:
                return f'{outcome}\n\n[Naota chẩn đoán] {diagnosis}'
        return outcome

    return invoke


# ---- account MCP servers (connectors attached to the Claude account: Drive, Gmail, calendar) ----
# These never pass through the hub: the Claude engine loads them itself as native
# mcp__<server>__* tools. The hub only lists them (from `claude mcp list`, refreshed in the
# background because it is slow) so the lazy layer and naota_connections can tell the model they
# exist and that they are called natively, not through naota_run_tool.
_AMBIENT_TTL = 300  # seconds; account connectors rarely change
_ambient_cache = {'ts': 0.0, 'servers': [], 'refreshing': False}


def _outside_plugin_call(fn: str, call):
    """Wrap a plugin tool whose strongest level is `full` (it sends, posts or orders).

    Like a connector call that is not a read: the chat turn is marked as having acted
    (turn_ledger), and inside a team step chain the call is recorded once (once_ledger with the
    `team:` keys) so a replayed step does not act twice. Kanban jobs call straight through. The
    turn is looked up when the call happens, because routes are cached across turns."""

    async def run_once(args):
        session = (turn_context.current() or {}).get('session_id') or ''
        turn_ledger.mark_acted(str(session))
        if not once_ledger.current_job().startswith('team:'):
            return await call(args)
        return await once_ledger.run(fn, args, call)

    return run_once


def _ambient_enabled() -> bool:
    """Whether hints about the Claude account's own connectors are on (mcp.ambient_hint)."""
    try:
        mcp_settings = config.read_settings().get('mcp', {})
        return bool(mcp_settings.get('ambient_hint', True))
    except Exception:
        return True


def _ambient_prefix(name) -> str:
    """The prefix Claude gives native tools of one MCP server ('Google Drive' -> 'Google_Drive')."""
    cleaned = re.sub('[^0-9A-Za-z]+', '_', str(name or '')).strip('_')
    return cleaned or 'mcp'


def _ambient_refresh() -> None:
    """Reload the account MCP list (`claude mcp list`). Slow, so it only ever runs on a background
    thread; any failure (no CLI, timeout) leaves an empty list."""
    found = []
    try:
        import claude_cli as claude_cli_mod

        for item in claude_cli_mod.mcp_native_list() or []:
            server_name = str(item.get('name') or '').strip()
            if not server_name or not item.get('connected'):
                continue
            found.append({'name': server_name, 'url': item.get('url') or ''})
    except Exception as exc:
        print(f'[hub ambient] {type(exc).__name__}: {exc}', file=sys.stderr)
    finally:
        _ambient_cache.update(servers=found, ts=time.time(), refreshing=False)


def _ambient_kind(include_ambient) -> str:
    """Which engine's own connectors to describe: 'claude', 'codex', 'grok', 'antigravity' or ''.

    `include_ambient` is True for Claude (the original meaning) or an engine name. The CLI engines
    also load MCP servers from their own configs, outside the hub; without naming them, tool search
    and naota_connections would claim those tools do not exist."""
    if include_ambient is True:
        return 'claude'
    engine = str(include_ambient or '').strip().lower()
    if engine == 'claude' or engine in _NATIVE_SOURCES:
        return engine
    return ''


def _codex_config_files() -> list:
    import claude_cli as claude_cli_mod

    return [claude_cli_mod._codex_home() / 'config.toml']


def _grok_config_files() -> list:
    # the user's own Grok config; Naota writes only its `naota` entry into <brain>/.grok
    return [Path.home() / '.grok' / 'config.toml']


def _agy_config_files() -> list:
    import antigravity_cli as agy_cli

    return [*agy_cli._duong_mcp_home()]


# engine -> (function listing its config files, key that holds the servers, source label).
# Codex and Grok use TOML, Antigravity uses JSON.
_NATIVE_SOURCES = {
    'codex': (_codex_config_files, 'mcp_servers', 'codex_config'),
    'grok': (_grok_config_files, 'mcp_servers', 'grok_config'),
    'antigravity': (_agy_config_files, 'mcpServers', 'agy_config'),
}
_native_cache = {}


def _file_signature(paths) -> tuple:
    stamps = []
    for path in paths:
        try:
            info = path.stat()
        except OSError:
            stamps.append((str(path), 0, 0))
        else:
            stamps.append((str(path), info.st_mtime_ns, info.st_size))
    return tuple(stamps)


def _servers_in_config(path, kind, key) -> dict:
    """Server entries declared in one config file (Codex profiles included). Raises on bad files."""
    body = path.read_text(encoding='utf-8')
    if path.suffix == '.toml':
        import tomllib

        parsed = tomllib.loads(body)
    else:
        parsed = json.loads(body or '{}')
    declared = dict(parsed.get(key) or {})
    if kind == 'codex':
        for profile in (parsed.get('profiles') or {}).values():
            declared.update((profile or {}).get(key) or {})
    return declared


def _native_servers(kind: str) -> list:
    """MCP servers from one CLI engine's own config: [{'name', 'prefix', 'source'}].

    Cached against each file's mtime and size; the `naota` entry and disabled servers are skipped;
    unreadable files give nothing."""
    list_files, key, source = _NATIVE_SOURCES[kind]
    try:
        paths = [Path(item) for item in list_files()]
    except Exception:
        return []
    signature = _file_signature(paths)
    cached = _native_cache.get(kind)
    if cached and cached['sig'] == signature:
        return list(cached['servers'])
    collected = []
    taken = set()
    for path in filter(Path.is_file, paths):
        try:
            declared = _servers_in_config(path, kind, key)
        except Exception as exc:
            print(f'[hub {kind} ambient] {path}: {type(exc).__name__}: {exc}', file=sys.stderr)
            continue
        for server_name, settings in declared.items():
            if not isinstance(settings, dict):
                settings = {}
            switched_off = settings.get('enabled') is False or settings.get('disabled') is True
            if server_name == 'naota' or server_name in taken or switched_off:
                continue
            taken.add(server_name)
            safe_prefix = re.sub('[^A-Za-z0-9_-]', '_', str(server_name))
            collected.append({'name': str(server_name), 'prefix': safe_prefix, 'source': source})
    _native_cache[kind] = {'sig': signature, 'servers': collected}
    return list(collected)


def _codex_native_servers() -> list:
    return _native_servers('codex')


# source -> (where the connector lives, its key in a search answer, what to check when its
# tools are missing)
_AMB_SOURCES = {
    'claude': (
        'tài khoản Claude',
        'tai_khoan_claude',
        'chưa được engine nạp (kiểm tra kết nối ở trang Model/Kết nối).',
    ),
    'codex_config': (
        'cấu hình Codex riêng',
        'codex_rieng',
        'chưa bật trong ~/.codex/config.toml hoặc Codex chưa khởi động lại.',
    ),
    'grok_config': (
        'cấu hình Grok riêng',
        'grok_rieng',
        'chưa bật trong ~/.grok/config.toml hoặc Grok chưa khởi động lại.',
    ),
    'agy_config': (
        'cấu hình Antigravity riêng',
        'antigravity_rieng',
        'chưa bật trong ~/.gemini/config/mcp_config.json hoặc agy chưa khởi động lại.',
    ),
}


def _amb_prefix(s) -> str:
    return s.get('prefix') or _ambient_prefix(s.get('name'))


def _amb_where(s) -> str:
    entry = _AMB_SOURCES.get(s.get('source') or 'claude') or _AMB_SOURCES['claude']
    return entry[0]


def _amb_tools(s) -> str:
    """How the engine names this connector's tools. Claude Code and Codex use a pattern; Grok and
    Antigravity name MCP tools their own way, so only the server name is given."""
    origin = s.get('source') or 'claude'
    if origin not in ('claude', 'codex_config'):
        return "tool của MCP '%s'" % s.get('name')
    return 'mcp__' + _amb_prefix(s) + '__*'


def _ambient_for(kind) -> list:
    """The engine's own connectors: Claude account connectors (through _ambient_servers, which
    tests replace) or the servers in a CLI engine's config."""
    if kind == 'claude':
        return _ambient_servers()
    if kind not in _NATIVE_SOURCES or not _ambient_enabled():
        return []
    return _native_servers(kind)


def _ambient_servers() -> list:
    """Connected Claude account connectors, never blocking: the cached list is returned and a
    background refresh starts when it is stale (so the first call returns []). Off with
    mcp.ambient_hint=false."""
    if not _ambient_enabled():
        return []
    state = _ambient_cache
    stale = time.time() - state['ts'] > _AMBIENT_TTL
    if stale and not state['refreshing']:
        state['refreshing'] = True
        try:
            threading.Thread(target=_ambient_refresh, daemon=True).start()
        except Exception:
            state['refreshing'] = False
    return list(state['servers'])


def _ambient_matches(server, lowered_query, query_words, query_apps) -> bool:
    label = str(server.get('name') or '')
    lowered_label = label.lower()
    label_words = set(_WORD_RE.findall(lowered_label))
    named_outright = bool(lowered_label) and lowered_label in lowered_query
    if named_outright or label_words & query_words or _amb_prefix(server).lower() in lowered_query:
        return True
    if tool_finder.fold(label).replace(' ', '') in tool_finder.GATEWAY_NAMES:
        # a gateway (Composio and the like) reaches any app the request names
        return bool(query_apps)
    label_apps = tool_finder.apps_in(label)
    return bool(label_apps) and bool(
        set(label_apps) & set(query_apps) or tool_finder.related_apps(lowered_query, label_apps)
    )


def _match_ambient(ambient, query) -> list:
    """Account connectors that fit a request, for naota_search_tools to point at native tools.

    A connector fits by name, by a shared word, by what its app is for ('đọc email mới nhất'
    finds Gmail) or, for a gateway connector, by any app the request names. Empty query -> []."""
    lowered_query = (query or '').strip().lower()
    if not ambient or not lowered_query:
        return []
    query_words = set(_WORD_RE.findall(lowered_query))
    query_apps = tool_finder.apps_in(lowered_query)
    return [
        server
        for server in ambient
        if _ambient_matches(server, lowered_query, query_words, query_apps)
    ]


# ---- built-in tools for API engines: vault files, skills, connection meta tools ----


def _trong_goc(root, p) -> 'Path | None':
    """`p` resolved under `root`, or None when it escapes. Never raises."""
    try:
        base = Path(root).resolve()
        candidate = (base / str(p or '')).resolve()
    except (OSError, ValueError):
        return None
    if candidate == base or base in candidate.parents:
        return candidate
    return None


def _goc_lam_viec(workspace_root) -> list:
    """`workspace_root` as a list of roots in priority order.

    Accepts one path or a list (a coding session may attach several folders); empty or None
    gives [], which is the behaviour from before the parameter existed."""
    if not workspace_root:
        return []
    if isinstance(workspace_root, (Path, str)):
        return [workspace_root]
    return list(filter(None, workspace_root))


def _ten_goc(workspace_root) -> str:
    """The workspace roots as text for error messages ('' when there are none)."""
    return ', '.join(map(str, _goc_lam_viec(workspace_root)))


def _first_with_parent(candidates):
    for candidate in candidates:
        try:
            if candidate.parent.is_dir():
                return candidate
        except OSError:
            continue
    return None


def _safe_path(vault_root, p, workspace_root=None) -> Path:
    """Resolve `p` inside the vault or inside one of the coding session's workspace roots.

    The workspace roots let engines without native file tools (API and web engines) work on a
    source tree during a coding session. Without them (the default) only the vault is allowed,
    exactly as before.

    Every relative path is textually inside every root, so the root is picked in this order:
      1. a root where the file already exists, vault first, then workspaces in order;
      2. a root where its parent folder exists, workspaces BEFORE the vault, so a new file in a
         coding session lands in the repo (a folder only the brain has still wins for the brain);
      3. otherwise the vault, so the error talks about the brain."""
    in_vault = _trong_goc(vault_root, p)
    roots = _goc_lam_viec(workspace_root)
    if not roots:
        if in_vault is None:
            raise ValueError(f"đường dẫn '{p}' nằm ngoài vault")
        return in_vault
    resolved = [
        hit for hit in [in_vault, *(_trong_goc(root, p) for root in roots)] if hit is not None
    ]
    if not resolved:
        raise ValueError(f"đường dẫn '{p}' nằm ngoài cả bộ não lẫn thư mục làm việc")
    existing = next((hit for hit in resolved if hit.exists()), None)
    if existing is not None:
        return existing
    workspace_first = [hit for hit in resolved if hit is not in_vault]
    if in_vault is not None:
        workspace_first.append(in_vault)
    with_parent = _first_with_parent(workspace_first)
    if with_parent is not None:
        return with_parent
    return resolved[0] if in_vault is None else in_vault


def _vung_nhan_file() -> 'Path | None':
    """The chat upload area (`STATE_DIR/.staging`), resolved; None when unavailable.

    Everything dropped or pasted into the dashboard chat (files, images, long pasted text saved as
    `van-ban-dan-*.txt`) lands here first. It sits outside the vault, so `_safe_path` cannot see it."""
    try:
        staging = Path(STATE_DIR) / '.staging'
        return staging.resolve()
    except Exception:
        return None


def _own_upload(path: 'str | Path') -> bool:
    """True when `path` is a file inside the chat upload area (`_vung_nhan_file`)."""
    upload_root = _vung_nhan_file()
    if not path or not upload_root:
        return False
    try:
        resolved = Path(str(path)).resolve()
    except (OSError, ValueError):
        return False
    return upload_root in resolved.parents and resolved.is_file()


def owner_upload(path: 'str | Path') -> bool:
    """`_own_upload`, limited to the owner's own turn (dashboard or the owner's Telegram).

    Tools not built per chat (plugins such as naota_describe_image) ask this before opening an
    uploaded file. Customer bots, background jobs and calls outside any turn get False."""
    try:
        active_turn = turn_context.current() or {}
    except Exception:  # noqa: BLE001
        return False
    return bool(active_turn.get('la_chu')) and _own_upload(path)


def _upload_candidates(upload_root, requested):
    """Where a requested path may sit in the upload area: as given (absolute on this machine) or
    relative to the area, then by bare file name (paths from another machine, e.g. Docker)."""
    as_path = Path(requested)
    first = as_path if as_path.is_absolute() else upload_root / as_path
    return (first, upload_root / as_path.name)


def _safe_read_path(vault_root, p, cho_phep_staging=False, workspace_root=None) -> Path:
    """`_safe_path` for reading, which may also open the chat upload area.

    The dashboard tells the model to read attachments by their absolute path in `.staging`; API
    engines have only naota_read_file, so without this every attachment failed as "outside the
    vault". Only reading is widened, and only on request (`cho_phep_staging`): bots that talk to
    strangers use the same tools and must not guess their way into the owner's uploads. A real
    vault file always wins over an upload with the same name."""
    vault_hit = None
    refusal = None
    try:
        vault_hit = _safe_path(vault_root, p, workspace_root=workspace_root)
        if vault_hit.exists():
            return vault_hit
    except ValueError as exc:
        refusal = exc
    upload_root = _vung_nhan_file() if cho_phep_staging else None
    requested = str(p or '').strip().replace('\\', '/')
    if upload_root and requested:
        for option in _upload_candidates(upload_root, requested):
            try:
                resolved = option.resolve()
            except OSError:
                continue
            inside = resolved == upload_root or upload_root in resolved.parents
            if inside and resolved.is_file():
                return resolved
    if refusal:
        raise refusal
    # inside the vault but missing: the caller reports it
    return vault_hit


_CONNECTIONS_NOTE = (
    "Kết nối là của CẢ Naota, dùng chung cho MỌI brain. Không có chuyện 'gắn nguồn vào brain' - "
    'đừng bao giờ nói vậy. Nguồn có mặt ở danh sách này mà không thấy tool của nó thì xem '
    'trang_thai: đang TẮT (bật lại ở trang Kết nối) hoặc đang HỎNG lúc dò (bảo người dùng bấm '
    'Kiểm tra ở trang Kết nối). Sai ở nguồn, không phải ở brain.'
)
_STATUS_OFF = 'ĐANG TẮT - bật lại ở trang Kết nối là mọi brain dùng được ngay.'
_STATUS_UNREACHED = (
    'KHÔNG DÒ ĐƯỢC lúc này nên tool của nguồn này đang vắng. Nói thẳng là nguồn đang '
    'hỏng/không nối được, bảo người dùng bấm Kiểm tra ở trang Kết nối. '
)
_ACCOUNT_ONLY_REASON = (
    'Kết nối này gắn với TÀI KHOẢN Claude của chủ, chỉ có khi model chat là Claude Code. '
    'Model đang chạy bằng API key nên không gọi được. Nói đúng lý do đó, rồi chỉ hai cách: '
    'nối nguồn này ở trang Kết nối của Naota (mọi model đều dùng được), hoặc đổi model chat '
    'sang Claude Code.'
)


def _health_snapshot() -> dict:
    # imported here: connect_health imports mcp_client and mcp_store
    try:
        import connect_health as health

        return health.snapshot()
    except Exception:
        return {}


def _connection_entry(item, health, hidden, skipped) -> dict:
    """One hub connection as naota_connections describes it."""
    conn_id = item.get('id')
    catalog_entry = mcp_catalog.get(item.get('connector_id')) or {}
    entry = {
        'connector': catalog_entry.get('name') or item.get('connector_id'),
        'label': item.get('label'),
        'namespace': item.get('slug'),
        'perm': item.get('perm'),
        'enabled': item.get('enabled'),
        'is_default': item.get('is_default'),
        'transport': item.get('transport'),
        'source': 'naota_hub',
    }
    probe = health.get(conn_id) or {}
    # A missing tool has only two real causes, a disabled source or one that failed its dial;
    # say which, because "the source is not attached to this brain" is never true.
    if not item.get('enabled'):
        entry['trang_thai'] = _STATUS_OFF
    elif conn_id in skipped:
        entry['trang_thai'] = _STATUS_UNREACHED + (probe.get('message') or '')
    elif probe:
        if probe.get('ok'):
            entry['trang_thai'] = 'ổn'
        else:
            entry['trang_thai'] = 'lỗi: %s' % (probe.get('message') or probe.get('kind'))
    # Tools hidden by the permission level are named, so the model does not conclude the source
    # cannot do the job (a read-only calendar loses create_event).
    concealed = hidden.get(conn_id) or {}
    if concealed.get('tools'):
        entry['tool_bi_an_do_quyen'] = sorted(concealed['tools'])[:15]
        entry['cach_mo'] = (
            "Các tool này CÓ THẬT nhưng bị ẩn vì kết nối đang ở mức '%s'. Muốn dùng thì bảo user "
            'tự nâng mức ở trang Kết nối - Naota KHÔNG tự nâng quyền.' % concealed.get('perm')
        )
    return entry


def _connections_json(include_ambient=False, hidden=None, bo_qua=None, owner_chat=False) -> str:
    hidden = hidden or {}
    skipped = set(bo_qua or ())
    health = _health_snapshot()
    listing = [{'ghi_chu': _CONNECTIONS_NOTE}]
    listing.extend(
        _connection_entry(item, health, hidden, skipped) for item in mcp_store.list_connections()
    )
    engine_kind = _ambient_kind(include_ambient)
    if engine_kind:
        # the engine already holds these as native tools: point the model straight at them
        for server in _ambient_for(engine_kind):
            how = 'Đã có sẵn trong danh sách tool: %s - GỌI THẲNG, không qua naota_run_tool.'
            listing.append(
                {
                    'connector': server['name'],
                    'label': server['name'],
                    'source': server.get('source') or 'claude_account',
                    'goi_the_nao': how % _amb_tools(server),
                }
            )
    elif owner_chat:
        # API engines never get the Claude account's connectors. Name them with the two real fixes
        # instead of letting the model say the tool does not exist. Owner chats only: a customer
        # bot must not learn which accounts the owner connected.
        for server in _ambient_servers():
            listing.append(
                {
                    'connector': server['name'],
                    'label': server['name'],
                    'source': 'claude_account',
                    'dung_duoc_o_luot_nay': False,
                    'ly_do': _ACCOUNT_ONLY_REASON,
                }
            )
    # compact separators: every engine reads this list
    return json.dumps(listing, separators=(',', ':'), ensure_ascii=False)


def _skills_dir(vault_root: 'str | Path'):
    """The canonical <vault>/skills folder (shared logic in skill_router)."""
    return skill_router.skills_base(vault_root, canonical=True)


def _list_skills(vault_root: 'str | Path') -> list:
    """Slugs of the enabled skills, as a list of str."""
    return skill_router.enabled_slugs(vault_root)


# naota_use_skill's own description names skills up to this many characters (about 60); the rest
# are counted and reachable through find=. The system prompt router has its own budget.
SKILL_TOOL_NAMES_CHARS = 1500
SKILL_SEARCH_LIMIT = 5


def _skill_hit_line(hit) -> str:
    display = hit['name'] if hit['name'] != hit['slug'] else ''
    tag = ' · '.join(part for part in (display, hit['group']) if part)
    suffix = f' ({tag})' if tag else ''
    summary = hit['description'] or '(no description)'
    return f"- `{hit['slug']}`{suffix}: {summary}"


def _skill_search_text(vault_root, query: str, lang: str = '') -> str:
    """Answer for naota_use_skill(find=...) or an unknown name: the best fitting skills with their
    full descriptions (skill_finder.search). Blocking, so run it in a thread."""
    found = skill_finder.search(vault_root, query, limit=SKILL_SEARCH_LIMIT, lang=lang)
    if found:
        header = (
            f"Skills for '{query}', best first. "
            'Load one with naota_use_skill(name=<slug>) only if it fits:'
        )
        return '\n'.join([header, *map(_skill_hit_line, found)])
    enabled = ', '.join(_list_skills(vault_root)) or '(none yet)'
    return (
        f"No skill matches '{query}'. Enabled skills: {enabled}. "
        'If none of them fits, do the job without a skill.'
    )


def _all_roots(vault_root, workspace_root) -> list:
    """The brain first, then the workspace root(s) (one path or a list/tuple)."""
    if isinstance(workspace_root, (list, tuple)):
        extra = list(workspace_root)
    else:
        extra = [workspace_root] if workspace_root else []
    return [vault_root, *extra]


def _relative_to_any(path, bases):
    for base in bases:
        try:
            return Path(path).resolve().relative_to(Path(base).resolve())
        except (ValueError, TypeError, OSError):
            continue
    return None


def _rel_trong_goc(p, vault_root, workspace_root) -> 'Path | None':
    """`p` relative to the brain or a workspace folder; None when it is in neither."""
    return _relative_to_any(p, [base for base in _all_roots(vault_root, workspace_root) if base])


_PROTECTED_WRITE_TAIL = (
    "'. Thư mục plugins/, Naota/ (loop, script, .naota), .git, .claude và cấu hình engine là "
    'nơi CHỨA MÃ CHẠY hoặc việc chạy toàn quyền, nên chỉ chủ ở mức Toàn quyền mới ghi được. '
    'Đây là rào bảo mật, không phải lỗi ổ đĩa. Ghi nội dung vào chỗ khác (ví dụ drafts/) hoặc '
    'đưa nội dung vào câu trả lời để chủ tự xem.'
)


def _ghi_vung_bao_ve(p, vault_root, workspace_root, mode: str, for_bot: bool = False) -> str:
    """Refusal text when a run below Full access, or any customer bot, writes where code runs.

    plugins/ is loaded as Python, Naota/ loops, scripts and reminders later run at Full access,
    .git/config and .claude/settings.json run commands. Letting a lower run write there would let
    a stranger or untrusted text climb to Full access. Owner runs at Full access write as before;
    a gated Team step has its own approval path and is not refused here."""
    if mode == team_gate.HUB_MODE:
        return ''
    below_full = mcp_catalog.effective_perm('full', mode) != 'full'
    if not for_bot and not below_full:
        return ''
    relative = _rel_trong_goc(p, vault_root, workspace_root)
    if relative is not None and not team_gate.protected_rel(relative):
        return ''
    if for_bot:
        who = 'chatbot trả lời khách'
    else:
        who = "việc chạy ở mức '%s' (dưới Toàn quyền)" % mode
    shown = p if relative is None else relative
    return f"ERROR: {who} không được ghi vào '{shown}" + _PROTECTED_WRITE_TAIL


def _skill_folder_line(root, asset) -> str:
    """'Base directory for this skill: ...' for a skill that ships files beside its SKILL.md.

    Such skills name scripts/, references/ or rules/ relative to their folder, and Claude Code's
    own loader states where that folder is; engines here get the same line. A skill that is only
    its SKILL.md gets nothing."""
    try:
        relative = Path(str(asset.relative_path))
        if relative.is_absolute() or '..' in relative.parts or relative.name != 'SKILL.md':
            return ''
        folder = Path(root).resolve() / relative.parent
        if all(entry.name == 'SKILL.md' for entry in folder.iterdir()):
            return ''
        return 'Base directory for this skill: %s\n\n' % folder
    except (OSError, ValueError, TypeError):
        return ''


def _required_mode(effect) -> str:
    if effect in ('none', 'read'):
        return 'readonly'
    return 'safe' if effect == 'write' else 'full'


def _string_props(*names) -> dict:
    return {key: {'type': 'string'} for key in names}


_READONLY_WRITE_REFUSAL = (
    "ERROR: KHÔNG ghi được file vì việc này đang chạy ở mức 'Chỉ đọc' (suggest). Đây là GIỚI HẠN "
    'QUYỀN do người dùng đặt, KHÔNG phải lỗi ổ đĩa, không phải lỗi sandbox, không phải thiếu '
    'quyền hệ điều hành - đừng báo cáo sai nguyên nhân. Muốn ghi thật: mở trang Việc, nâng mức '
    "của việc này lên 'Ghi nháp' (auto) rồi chạy lại. Ngay bây giờ: ĐỪNG thử ghi lại, hãy đưa "
    'TRỌN nội dung file vào câu trả lời để người dùng tự lưu.'
)
_LOOKS_LIKE_NUMBERED_READ = (
    'ERROR: nội dung trông như output của naota_read_file (mỗi dòng mở đầu bằng '
    "'số|'). Ghi vậy là ghi cả số dòng vào file. Bỏ tiền tố số dòng, hoặc dùng naota_edit_file "
    'để sửa đúng đoạn cần.'
)


class _BuiltinKit:
    """State shared by the built-in file, skill, web and terminal tools of one tool list.

    `coding_sid` is the coding session using these tools ('' in an ordinary chat). Line numbers,
    the read-before-overwrite rule and restore points apply only to workspace folders OUTSIDE the
    brain; notes and memory in the brain are written as they always were."""

    def __init__(self, mode, vault_root, workspace_root, session_ctx, for_bot, staging, lang):
        self.mode = mode
        self.vault_root = vault_root
        self.workspace_root = workspace_root
        self.session_ctx = session_ctx
        self.for_bot = for_bot
        self.staging = staging
        self.lang = lang
        self.tools = []
        self.route = {}
        sid = getattr(session_ctx, 'session_id', '') if workspace_root else ''
        self.coding_sid = str(sid or '') if workspace_root else ''
        self.roots = [str(Path(root).resolve()) for root in _goc_lam_viec(workspace_root)]
        try:
            vault_text = str(Path(vault_root).resolve()) if vault_root else ''
        except (OSError, ValueError):
            vault_text = ''
        self.outside_roots = [root for root in self.roots if root != vault_text]

    # -- helpers --

    def register(self, name, description, props, required, call, effect='read'):
        schema = {'type': 'object', 'properties': props, 'required': required}
        self.tools.append(
            {
                'fn': name,
                'server': 'naota',
                'name': name,
                'description': description,
                'schema': schema,
            }
        )
        self.route[name] = {
            'call': call,
            'source_type': 'builtin',
            'source_id': 'naota-core',
            'effect': effect,
            'required_mode': _required_mode(effect),
            'health': 'healthy',
        }

    @staticmethod
    def _covers(resolved, root) -> bool:
        anchor = Path(root)
        return resolved == anchor or anchor in resolved.parents

    def in_workspace(self, path) -> bool:
        try:
            resolved = Path(path).resolve()
        except (OSError, ValueError):
            return False
        return any(self._covers(resolved, root) for root in self.outside_roots)

    def tracked(self, path) -> bool:
        """Inside a coding session and inside one of its own workspace folders."""
        return bool(self.coding_sid) and self.in_workspace(path)

    def root_of(self, path) -> str:
        try:
            resolved = Path(path).resolve()
        except (OSError, ValueError):
            return ''
        for root in self.roots:
            if self._covers(resolved, root):
                return root
        return ''

    def checkpoint(self, path, reason) -> str:
        """Restore point before the turn's first change, inside workspace folders only."""
        if path is None:
            root = self.roots[0] if self.roots else ''
        else:
            root = self.root_of(path)
        if not self.coding_sid or not root:
            return ''
        try:
            import coding_checkpoint as checkpoints

            return checkpoints.tao_neu_can(self.coding_sid, root, reason)
        except Exception:
            return ''

    def touched(self, path=None) -> None:
        if not self.coding_sid:
            return
        with contextlib.suppress(Exception):
            import coding_checkpoint as checkpoints

            checkpoints.ghi_nhan_hoat_dong(self.coding_sid, path)

    def _outside_read_error(self, requested) -> str:
        # Name the boundary and what does work; a bare "outside the vault" once led a model to
        # tell the user to copy files into the brain folder.
        if self.workspace_root:
            places = _ten_goc(self.workspace_root)
            return (
                f"ERROR: '{requested}' nằm ngoài MỌI nơi tool này được phép đọc, nên không đọc "
                'được. Những nơi đó là: bộ não đang làm việc, và thư mục làm việc của phiên này '
                f'({places}). Dùng đường dẫn tương đối so với một trong số đó, hoặc file vừa '
                'đính kèm vào khung chat.'
            )
        return (
            f"ERROR: '{requested}' nằm ngoài bộ não đang làm việc nên tool này không đọc được. "
            'Naota khoá tool file trong brain để một lượt chat không đọc lung tung trên máy. '
            'Đọc được: đường dẫn tương đối trong brain, và file người dùng vừa đính kèm vào '
            'khung chat.'
        )

    def _outside_write_error(self, requested) -> str:
        if self.workspace_root:
            places = _ten_goc(self.workspace_root)
            return (
                f"ERROR: '{requested}' nằm ngoài MỌI nơi được phép ghi: bộ não đang làm việc, "
                f'và thư mục làm việc của phiên này ({places}). Dùng đường dẫn tương đối so với '
                'một trong số đó.'
            )
        return (
            f"ERROR: '{requested}' nằm ngoài bộ não đang làm việc nên tool này không ghi được. "
            'Dùng đường dẫn tương đối trong brain.'
        )

    @staticmethod
    def _image_notice(requested, path) -> str:
        size_kb = path.stat().st_size // 1024
        return (
            f"'{requested}' là file ẢNH ({size_kb} KB), tool này chỉ đọc chữ nên không cho bạn "
            'thấy ảnh. Muốn biết trong ảnh có gì, gọi tool naota_describe_image với '
            f"images=['{requested}'] (ChatGPT nhìn ảnh thật rồi tả lại). Muốn người dùng xem "
            f'ảnh thì nhúng ![]({requested}) vào câu trả lời.'
        )

    # -- file tools --

    async def read_file(self, args):
        params = args or {}
        requested = params.get('path')
        start_line = params.get('offset')
        line_count = params.get('limit')
        try:
            path = _safe_read_path(
                self.vault_root,
                requested,
                cho_phep_staging=self.staging,
                workspace_root=self.workspace_root,
            )
        except ValueError:
            return self._outside_read_error(requested)
        if not path.is_file():
            return f"ERROR: không có file '{requested}'"
        # the shell's secret tripwire covers this tool too
        secret_hit = secret_guard.check_text(str(path))
        if secret_hit:
            secret_guard.note_blocked('naota_read_file', secret_hit, str(requested or ''))
            return secret_guard.refusal(secret_hit)
        extension = path.suffix.lower()
        if extension in _IMAGE_SUFFIXES:
            # a photo read as text is mojibake a model would then describe with confidence
            return self._image_notice(requested, path)
        if extension in doc_text.SUFFIXES:
            # PDF, Word and Excel are turned into text first
            content = await asyncio.to_thread(doc_text.extract, path)
        else:
            content = path.read_text(encoding='utf-8', errors='replace')
        content = hide_hub_token(content)
        # Numbered lines ("N|...") when a range is asked for or the file is in a coding workspace;
        # otherwise the plain text chatbots and brain flows rely on.
        in_workspace = self.tracked(path)
        if start_line or line_count or in_workspace:
            numbered, last_line, total_lines = coding_files.doc_theo_dong(
                content, start_line or 1, line_count or coding_files.DOC_DONG_MAC_DINH
            )
            if in_workspace:
                first = str(start_line or 1)
                first_line = int(first) if first.isdigit() else 1
                coding_files.ghi_nhan_doc(self.coding_sid, path, last_line, total_lines, first_line)
            return numbered
        if len(content) <= 100_000:
            return content
        return content[:100_000] + f'\n… [cắt, file dài {len(content):,} ký tự]'

    async def list_dir(self, args):
        params = args or {}
        folder = _safe_path(
            self.vault_root, params.get('path') or '.', workspace_root=self.workspace_root
        )
        if not folder.is_dir():
            return "ERROR: không có thư mục '%s'" % (params.get('path'),)
        shown = [
            ('[d] ' if entry.is_dir() else '    ') + entry.name
            for entry in sorted(folder.iterdir())[:300]
        ]
        return '\n'.join(shown) or '(trống)'

    def _memory_refusal(self, path) -> str:
        """The learning switch and forgotten list belong to the person; with learning off nothing
        new goes under memory/."""
        with contextlib.suppress(Exception):
            import memory_control as memory_switch

            memory_root = (Path(self.vault_root) / 'memory').resolve()
            resolved = path.resolve()
            switch_files = (memory_switch.LEARNING, memory_switch.FORGOTTEN)
            if resolved.parent == memory_root and resolved.name in switch_files:
                return (
                    'ERROR: công tắc ghi nhớ và danh sách đã quên do người dùng quản lý, '
                    'tool không ghi được.'
                )
            in_memory = resolved == memory_root or memory_root in resolved.parents
            if in_memory and not memory_switch.learning_enabled(memory_root):
                return (
                    'ERROR: người dùng đã TẮT việc lưu ghi nhớ mới cho brain này nên không ghi '
                    'vào memory/. Nói với người dùng rằng ghi nhớ đang tắt (bật lại ở Naota Core '
                    '> Trí nhớ).'
                )
        return ''

    async def _write_gate(self, args, tool_name='naota_write_file'):
        """(approved path, error text): every check that runs before a write or an edit."""
        if mcp_catalog.effective_perm('full', self.mode) == 'readonly':
            # say plainly it is Naota's permission level, not a disk or sandbox fault
            return None, _READONLY_WRITE_REFUSAL
        params = args or {}
        # an error sentence instead of a raised ValueError, so a text tool loop survives it
        try:
            path = _safe_path(
                self.vault_root, params.get('path'), workspace_root=self.workspace_root
            )
        except ValueError:
            return None, self._outside_write_error(params.get('path'))
        refusal = self._memory_refusal(path) or _ghi_vung_bao_ve(
            path, self.vault_root, self.workspace_root, self.mode, self.for_bot
        )
        if refusal:
            return None, refusal
        if self.mode == team_gate.HUB_MODE:
            # a gated Team step writes deliverables; code and config files need the owner's approval
            relative = _relative_to_any(path, _all_roots(self.vault_root, self.workspace_root))
            if relative is None or team_gate.protected_rel(relative):
                approved, why = await asyncio.to_thread(
                    team_gate.hub_check, tool_name, dict(params), f"ghi {params.get('path')}"
                )
                if not approved:
                    return None, why
        return path, ''

    async def write_file(self, args):
        path, refusal = await self._write_gate(args)
        if refusal:
            return refusal
        params = args or {}
        body = str(params.get('content') or '')
        notice = ''
        if self.tracked(path):
            # no pasted numbered output and no blind overwrite inside a workspace
            if coding_files.giong_output_doc(body):
                return _LOOKS_LIKE_NUMBERED_READ
            blocked = coding_files.chan_ghi_de(self.coding_sid, path)
            if blocked:
                return blocked
            notice = self.checkpoint(path, f"ghi {params.get('path')}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding='utf-8')
        if self.tracked(path):
            coding_files.ghi_nhan_ghi(self.coding_sid, path)
            self.touched(path)
        reply = f'Đã ghi {path.name} ({len(body)} ký tự)'
        return f'{reply}\n{notice}' if notice else reply

    async def edit_file(self, args):
        params = args or {}
        path, refusal = await self._write_gate(params, 'naota_edit_file')
        if refusal:
            return refusal
        if not path.is_file():
            return (
                f"ERROR: không có file '{params.get('path')}'. "
                'Tạo file mới thì dùng naota_write_file.'
            )
        notice = ''
        if self.tracked(path):
            notice = self.checkpoint(path, f"sửa {params.get('path')}")
        owner_sid = self.coding_sid if self.in_workspace(path) else ''
        report = await asyncio.to_thread(
            coding_files.sua_file,
            path,
            str(params.get('old_string') or ''),
            str(params.get('new_string') or ''),
            bool(params.get('replace_all')),
            owner_sid,
            str(params.get('path') or path.name),
        )
        if self.tracked(path) and not report.startswith('ERROR'):
            self.touched(path)
        return f'{report}\n{notice}' if notice else report

    async def search_files(self, args):
        params = args or {}
        default_root = self.roots[0] if self.roots else str(self.vault_root)
        requested = str(params.get('path') or '').strip()
        try:
            if requested:
                target = _safe_path(self.vault_root, requested, workspace_root=self.workspace_root)
            else:
                target = Path(default_root)
        except ValueError:
            if self.workspace_root:
                where = f' (bộ não và thư mục làm việc: {_ten_goc(self.workspace_root)}).'
            else:
                where = ' (bộ não đang làm việc).'
            return f"ERROR: '{requested}' nằm ngoài nơi tool này được phép tìm" + where
        display_root = self.root_of(target)
        if not display_root:
            display_root = str(self.vault_root) if self.vault_root else str(target)
        return await asyncio.to_thread(
            coding_files.tim,
            target,
            str(params.get('pattern') or ''),
            str(params.get('target') or 'content'),
            str(params.get('file_glob') or ''),
            params.get('limit') or coding_files.TIM_MAC_DINH,
            params.get('offset') or 0,
            params.get('context') or 0,
            Path(display_root),
        )

    # -- skills --

    async def use_skill(self, args):
        params = args or {}
        wanted = str(params.get('name') or '').strip()
        query = str(params.get('find') or '').strip()
        if query or not wanted:
            if not query:
                return (
                    'ERROR: pass name=<slug> to load a skill, '
                    'or find=<the job, a few words> to search for one.'
                )
            return await asyncio.to_thread(_skill_search_text, self.vault_root, query, self.lang)
        # A long menu-style skill loads only the parts this task needs (section_select);
        # `section` and `full` fetch more, and any doubt loads the whole skill.
        section_wanted = str(params.get('section') or '').strip()
        whole_wanted = bool(params.get('full'))
        task_text = str(params.get('task') or '').strip()
        import sqlite3

        from improvement_blobs import AssetUnavailable
        from improvement_task_skill_scope import ScopeUnavailable, current

        vault_root = self.vault_root
        unavailable = (ScopeUnavailable, AssetUnavailable, OSError, sqlite3.Error)

        def load_asset():
            task_scope = current(vault_root)
            import improvement_activation as activation

            if task_scope is None:
                return task_scope, activation.effective_skill_asset(vault_root, wanted)
            return task_scope, task_scope.read(wanted)

        def ensure_same_scope(task_scope):
            if task_scope is not None and current(vault_root) is not task_scope:
                raise ScopeUnavailable('task_skill_scope_changed')

        try:
            task_scope, asset = await asyncio.to_thread(load_asset)
            ensure_same_scope(task_scope)
        except unavailable:
            return 'ERROR: task_skill_scope_unavailable'
        if asset is None:
            # a wrong or half-remembered slug: suggest the closest skills
            closest = await asyncio.to_thread(
                _skill_search_text, vault_root, wanted.replace('-', ' '), self.lang
            )
            return f"ERROR: no enabled skill is named '{wanted}'. {closest}"
        header = _skill_folder_line(vault_root, asset)
        answer = header + asset.text[:60_000]
        chat_key = section_select.session_key()
        if section_wanted:
            piece = section_select.find_section(asset.text, section_wanted)
            if piece is None:
                titles = '; '.join(section_select.section_titles(asset.text))
                return (
                    f"ERROR: skill `{asset.slug}` has no section matching '{section_wanted}'. "
                    f'Its sections: {titles}'
                )
            title = section_select.resolve_title(asset.text, section_wanted) or section_wanted
            await asyncio.to_thread(section_select.note_fetch, 'skill', asset.slug, chat_key, title)
            return header + piece
        if whole_wanted:
            await asyncio.to_thread(section_select.note_fetch, 'skill', asset.slug, chat_key, '*')
        else:
            chosen = await asyncio.to_thread(
                section_select.for_skill, asset.slug, asset.text, task_text, None, chat_key
            )
            if chosen:
                answer = header + chosen
        # The one place every engine's skill load passes: count only successful loads of the
        # verified slug. bump does disk I/O with fsync, so it runs on a thread; it never raises.
        await asyncio.to_thread(skill_usage.bump, vault_root, asset.slug)
        # skill routing learns from what was loaded after a suggestion (owner turns only)
        if chat_key:
            await asyncio.to_thread(skill_finder.note_load, vault_root, asset.slug, chat_key)
        with contextlib.suppress(Exception):
            # automatic learning remembers which skill this chat turn used
            import auto_learning as learner

            session = (turn_context.current() or {}).get('session_id')
            if session:
                await asyncio.to_thread(
                    learner.note_skill_use_hook, vault_root, session, asset.slug
                )
        try:
            ensure_same_scope(task_scope)
        except unavailable:
            return 'ERROR: task_skill_scope_unavailable'
        return answer

    def skill_menu(self) -> str:
        """Every enabled skill slug in router order, within SKILL_TOOL_NAMES_CHARS."""
        metas = skill_router.list_enabled_meta(self.vault_root, self.lang)
        named = []
        spent = 0
        overflow = 0
        for meta in main_prompt_rendering.skill_router_order(metas):
            slug = str(meta.get('slug') or '')
            cost = len(slug) + 2
            if spent + cost > SKILL_TOOL_NAMES_CHARS:
                overflow += 1
            else:
                named.append(slug)
                spent += cost
        text = ', '.join(named)
        if overflow:
            text += f' (+{overflow} more: find= searches them)'
        return text

    # -- web (API engines; CLI engines have their own) --

    @staticmethod
    async def web_search(args):
        import web_tools as web

        params = args or {}
        return await web.tim(
            str(params.get('query') or ''), params.get('limit') or web.TIM_MAC_DINH
        )

    @staticmethod
    async def web_fetch(args):
        import web_tools as web

        params = args or {}
        return await web.doc(
            str(params.get('url') or ''),
            params.get('offset') or 0,
            params.get('limit') or web.DOC_MAC_DINH,
        )

    # -- coding session commands --

    def chip_allows(self, levels) -> bool:
        if not self.workspace_root or self.session_ctx is None:
            return False
        return getattr(self.session_ctx, 'permission_mode', '') in levels

    async def run_command(self, args):
        params = args or {}
        try:
            import run_command as shell_runner
        except Exception as exc:  # pragma: no cover
            return f'ERROR: không nạp được run_command: {type(exc).__name__}: {exc}'
        outcome = shell_runner.chay(
            str(params.get('command') or ''),
            self.session_ctx,
            cwd=str(params.get('cwd') or '.'),
            timeout_s=params.get('timeout_s'),
        )
        return shell_runner.ket_qua_cho_model(outcome)

    def chat_id(self) -> str:
        return str(getattr(self.session_ctx, 'chat_id', '') or 'web:' + self.coding_sid)

    def log_terminal(self, command, output, risky) -> None:
        with contextlib.suppress(Exception):
            text = str(output)
            _audit_append(
                {
                    'ts': _now_stamp(),
                    'conn_id': 'naota-terminal',
                    'tool': 'naota_terminal',
                    'session': self.coding_sid,
                    'cmd': str(command)[:500],
                    'nguy_hiem': bool(risky),
                    'ok': not text.startswith('ERROR'),
                    'head': text[:80],
                }
            )

    async def terminal(self, args):
        import coding_terminal as term

        params = args or {}
        command = str(params.get('command') or '')
        risky = term.la_nguy_hiem(command)
        notice = ''
        if risky or not term.la_chi_doc(command):
            label = 'NGUY HIỂM: ' if risky else 'lệnh: '
            notice = self.checkpoint(None, label + command[:80])
        workdir = str(params.get('workdir') or '')
        brain = str(self.vault_root or '')
        if params.get('background'):
            output = await asyncio.to_thread(
                term.chay_nen,
                command,
                self.coding_sid,
                self.roots,
                workdir,
                brain,
                self.chat_id(),
            )
        else:
            output = await asyncio.to_thread(
                term.chay,
                command,
                self.coding_sid,
                self.roots,
                params.get('timeout'),
                workdir,
                brain,
                self.chat_id(),
            )
        self.log_terminal(command, output, risky)
        if not output.startswith('ERROR'):
            self.touched()
        return f'{output}\n{notice}' if notice else output

    async def process(self, args):
        import coding_terminal as term

        params = args or {}
        return await asyncio.to_thread(
            term.quan_ly,
            str(params.get('action') or 'list'),
            self.coding_sid,
            str(params.get('process_id') or ''),
            params.get('offset') or 0,
            params.get('limit') or 0,
            params.get('timeout') or 0,
        )


_DESC_CONNECTIONS = (
    'Liệt kê các nguồn dữ liệu (connector/tài khoản MCP) đang đấu vào Naota, kèm mức quyền, '
    'trạng thái sống/hỏng, và các tool đang bị mức quyền ẩn (tool_bi_an_do_quyen). Kết nối '
    'DÙNG CHUNG cho mọi brain - không có khái niệm gắn nguồn vào brain. Gồm cả connector đấu vào TÀI '
    "KHOẢN Claude (Drive/Gmail/lịch...) - loại source='claude_account' gọi THẲNG qua tool native "
    'mcp__<tên>__*, KHÔNG qua naota_run_tool. Dùng khi cần biết đang có nguồn nào / tài khoản '
    'nào là mặc định, hoặc khi không tìm thấy tool tưởng phải có.'
)
_DESC_READ = (
    'Đọc 1 file trong vault (Second Brain). path tương đối so với gốc vault; nhận CẢ đường dẫn '
    'tuyệt đối của file người dùng vừa đính kèm/dán vào khung chat. PDF, Word, Excel (.xlsx: mọi '
    'sheet, giá trị công thức, ô lỗi) được bóc thành chữ. File dài: đọc từng đoạn bằng '
    'offset/limit (có số dòng).'
)
_DESC_LIST = 'Liệt kê file/thư mục trong vault. path tương đối, bỏ trống = gốc vault.'
_DESC_WRITE = (
    'Ghi/tạo file trong vault (ghi đè nếu có). Dùng khi cần lưu ghi chú, báo cáo, nháp. '
    'KHÔNG dùng cho hành động ra ngoài.'
)
_DESC_EDIT = (
    'Sửa MỘT đoạn trong file có sẵn: thay old_string (chép nguyên văn từ file, đủ dài để chỉ '
    'khớp một chỗ) bằng new_string. Sửa vài dòng thì LUÔN dùng tool này, đừng ghi đè cả file '
    'bằng naota_write_file. replace_all=true để thay mọi chỗ khớp. Trả về diff.'
)
_DESC_SEARCH = (
    "Tìm trong file: target='content' tìm theo nội dung (regex), target='files' tìm theo tên "
    "file (glob như '*.py' hoặc một đoạn tên). path: thư mục để tìm (bỏ trống = thư mục làm "
    'việc, hoặc gốc brain). file_glob lọc loại file, context = số dòng kèm quanh chỗ khớp.'
)
_DESC_WEB_SEARCH = (
    'Tìm trên web (tin mới, giá cả, tài liệu, bất cứ thứ gì cần thông tin hiện tại). Trả danh '
    'sách tiêu đề, địa chỉ, đoạn trích; đọc kỹ trang nào thì gọi naota_web_fetch.'
)
_DESC_WEB_FETCH = (
    'Đọc một trang web hoặc file PDF theo url, trả nội dung dạng chữ (markdown). Trang dài thì '
    'gọi lại với offset để đọc tiếp. Trang cần đăng nhập thì dùng naota_login.'
)
_DESC_USE_SKILL = (
    'Load a skill (in-depth instructions) and FOLLOW it. Pass name=<slug> and task=<what you '
    "are about to do, in a few words, in the language of the skill's description: translate "
    'the request if needed>; a long skill may come back as the parts this task needs, listing '
    'the rest: read one with section=<title>, or all with full=true. Not sure which skill fits? '
    'Pass find=<the job, a few words, any language> instead of name: it searches every skill '
    'by its whole description and returns the best matches. Skills: '
)
_DESC_RUN_COMMAND = (
    'Chạy MỘT lệnh trong thư mục làm việc của phiên (chạy test, lint, git chỉ đọc). KHÔNG qua '
    "shell: '&&', ';', '|', '$(...)' đều không có tác dụng, tách thành nhiều lời gọi. Trả về "
    'mã thoát rồi tới output đã cắt bớt.'
)
_DESC_TERMINAL = (
    'Terminal thật (bash) trong thư mục làm việc của phiên: pipe, &&, cd đều được, nhớ thư mục '
    'và biến export giữa các lệnh. Dev server hay lệnh chạy mãi thì background=true rồi xem '
    'bằng naota_process. timeout mặc định 180 giây, tối đa 600 (xin lâu hơn thì tự chạy nền). '
    'workdir: thư mục con chỉ cho lệnh này. Trước lệnh thay đổi file Naota tự tạo mốc khôi '
    'phục.'
)
_DESC_PROCESS = (
    'Quản lý tiến trình nền do naota_terminal bật: action=list | poll (trạng thái + vài dòng '
    'cuối) | log (offset/limit dòng, mặc định 200 dòng cuối) | wait (chờ tới timeout giây, tối '
    'đa 600) | kill.'
)


def _register_file_tools(kit) -> None:
    def integer():
        return {'type': 'integer'}

    kit.register(
        'naota_read_file',
        _DESC_READ,
        {'path': {'type': 'string'}, 'offset': integer(), 'limit': integer()},
        ['path'],
        kit.read_file,
    )
    kit.register('naota_list_dir', _DESC_LIST, _string_props('path'), [], kit.list_dir)
    kit.register(
        'naota_write_file',
        _DESC_WRITE,
        _string_props('path', 'content'),
        ['path', 'content'],
        kit.write_file,
        effect='write',
    )
    edit_props = _string_props('path', 'old_string', 'new_string')
    edit_props['replace_all'] = {'type': 'boolean'}
    kit.register(
        'naota_edit_file',
        _DESC_EDIT,
        edit_props,
        ['path', 'old_string', 'new_string'],
        kit.edit_file,
        effect='write',
    )
    search_props = {
        'pattern': {'type': 'string'},
        'target': {'type': 'string', 'enum': ['content', 'files']},
        'path': {'type': 'string'},
        'file_glob': {'type': 'string'},
        'limit': integer(),
        'offset': integer(),
        'context': integer(),
    }
    kit.register('naota_search_files', _DESC_SEARCH, search_props, ['pattern'], kit.search_files)


def _register_web_tools(kit) -> None:
    # not part of the core set: with the lazy tier on a model finds them through search
    kit.register(
        'naota_web_search',
        _DESC_WEB_SEARCH,
        {
            'query': {'type': 'string'},
            'limit': {'type': 'integer', 'description': 'số kết quả, mặc định 5'},
        },
        ['query'],
        kit.web_search,
    )
    kit.register(
        'naota_web_fetch',
        _DESC_WEB_FETCH,
        {
            'url': {'type': 'string'},
            'offset': {'type': 'integer'},
            'limit': {
                'type': 'integer',
                'description': 'số ký tự, mặc định 15000, tối đa 50000',
            },
        },
        ['url'],
        kit.web_fetch,
    )


def _register_coding_tools(kit) -> None:
    """Command tools exist only in a coding session with a workspace.

    naota_run_command needs the Auto or Full chip and a turn ceiling above read-only (a /plan
    turn never sees it); run_command enforces the chip again itself. The real terminal needs the
    Full chip and a full turn ceiling."""
    ceiling = mcp_catalog.effective_perm('full', kit.mode)
    if kit.chip_allows(('auto', 'full')) and ceiling != 'readonly':
        kit.register(
            'naota_run_command',
            _DESC_RUN_COMMAND,
            {
                'command': {'type': 'string'},
                'cwd': {
                    'type': 'string',
                    'description': 'thư mục con, mặc định gốc thư mục làm việc',
                },
                'timeout_s': {'type': 'number'},
            },
            ['command'],
            kit.run_command,
            effect='full',
        )
    if not (kit.coding_sid and kit.chip_allows(('full',))):
        return
    if mcp_catalog.effective_perm('full', kit.mode) != 'full':
        return
    import coding_terminal  # noqa: F401  (loaded with the tools, as before)

    kit.register(
        'naota_terminal',
        _DESC_TERMINAL,
        {
            'command': {'type': 'string'},
            'background': {'type': 'boolean'},
            'timeout': {'type': 'number'},
            'workdir': {'type': 'string'},
        },
        ['command'],
        kit.terminal,
        effect='full',
    )
    kit.register(
        'naota_process',
        _DESC_PROCESS,
        {
            'action': {'type': 'string', 'enum': ['list', 'poll', 'log', 'wait', 'kill']},
            'process_id': {'type': 'string'},
            'offset': {'type': 'integer'},
            'limit': {'type': 'integer'},
            'timeout': {'type': 'number'},
        },
        ['action'],
        kit.process,
        effect='full',
    )


def _builtin_tools(
    mode,
    vault_root,
    include_ambient=False,
    hidden=None,
    lang='',
    staging=False,
    bo_qua=None,
    workspace_root=None,
    coding_ctx_cua_phien=None,
    for_bot=False,
):
    """(tool specs, route) of the built-in tools for API engines.

    CLI engines have native file tools, so over HTTP the hub serves only naota_connections.
    - include_ambient: naota_connections also lists the engine's own connectors.
    - hidden: {conn_id: {perm, tools}} tools filtered out by the permission level, named in
      naota_connections so the model gives the real reason.
    - staging: naota_read_file may open chat uploads (owner chats only; bots keep False).
    - workspace_root: extra root(s) for FILE tools in a coding session; MCP, cron and reminders
      still belong to the brain.
    - coding_ctx_cua_phien: the session's CodingToolContext; with a workspace it unlocks the
      command tools. Ordinary chats never see a tool that runs commands."""
    kit = _BuiltinKit(
        mode, vault_root, workspace_root, coding_ctx_cua_phien, for_bot, staging, lang
    )

    def connections(args):
        return _async_const(_connections_json(include_ambient, hidden, bo_qua, owner_chat=staging))

    kit.register('naota_connections', _DESC_CONNECTIONS, {}, [], connections)
    if not vault_root:
        return kit.tools, kit.route
    _register_file_tools(kit)
    if kit.coding_sid:
        for core_name in CORE_CODING_FNS:
            kit.route[core_name]['hat_nhan'] = True
    _register_web_tools(kit)
    # Names every skill by slug like the system prompt router; find= searches whole descriptions.
    kit.register(
        'naota_use_skill',
        _DESC_USE_SKILL + (kit.skill_menu() or '(none yet)'),
        {
            'name': {'type': 'string'},
            'task': {'type': 'string'},
            'section': {'type': 'string'},
            'full': {'type': 'boolean'},
            'find': {'type': 'string'},
        },
        [],
        kit.use_skill,
    )
    _register_coding_tools(kit)
    return kit.tools, kit.route


async def _async_const(value):
    return value


# ---- lazy tools: keep the context small when many connectors are attached ----
# Instead of every MCP schema on every turn, the model sees the built-ins, plugins and two meta
# tools: naota_search_tools (find tools for the need at hand) and naota_run_tool (call one). A
# turn that needs no connector pays almost nothing for tools. naota_run_tool goes through the
# FULL guarded route, so permissions, audit and rate limits stay exactly as for direct calls, and
# the model cannot reach pool tools any other way.
_LAZY_SEARCH = 'naota_search_tools'
_LAZY_RUN = 'naota_run_tool'
# keywords of two or more letters, any script
_WORD_RE = re.compile('[^\\W_]{2,}', re.UNICODE)

# Core tools: always shown directly, never moved to the lazy tier. Listed by name so built-ins
# and plugins whose schemas grow with what the user installs do not escape the lazy tier.
# A core tool must have a small fixed schema AND be needed on most turns. naota_use_skill is NOT
# core (its description lists every skill, so it grows with the brain; search still finds it by
# description), and neither is naota_connections (a tool for when the model is stuck).
CORE_TOOL_FNS = frozenset(
    {
        'naota_read_file',
        'naota_list_dir',
        'naota_write_file',
        # the three below exist only in coding sessions, where nearly every turn uses them
        'naota_run_command',
        'naota_terminal',
        'naota_process',
    }
)

# Core only inside a coding session (their routes carry `hat_nhan`, read by `_apply_lazy`). In
# ordinary chats the two schemas (about 1,000 characters) would break the budget of the smallest
# model plans on every turn, so there they stay in the pool.
CORE_CODING_FNS = frozenset({'naota_search_files', 'naota_edit_file'})

# Menu descriptions for local groups, which have no catalog connector to describe them. Shown
# cut at 70 characters; names what the prompt promises so the model searches here.
_LOCAL_GROUP_DESC = {
    'naota': 'việc nền, lịch nhắc, nhóm chat, trợ lý, skill của brain, tiện ích',
    'plugin': 'tool do plugin cài thêm',
}


def _positive_int(value, fallback) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return fallback


def _lazy_config() -> tuple:
    """(mode, threshold, top_k) from the mcp.* settings; mode is 'auto', True or False.
    Unreadable settings give ('auto', 40, 8)."""
    try:
        section = config.read_settings().get('mcp') or {}
    except Exception:
        section = {}
    threshold = _positive_int(section.get('lazy_threshold'), 40)
    top_k = min(50, _positive_int(section.get('lazy_top_k'), 8))
    return section.get('lazy_tools', 'auto'), threshold, top_k


def _lazy_char_budget() -> int:
    """Characters of tool schema allowed on screen before the lazy tier switches on.

    Counting tools alone misjudges cost: one tool can be huge (naota_use_skill grows with the
    skills) while ten compact ones are cheap. Default 6000 characters (about 1.7k tokens)."""
    try:
        section = config.read_settings().get('mcp') or {}
        return max(500, int(section.get('lazy_char_budget', 6000)))
    except (TypeError, ValueError, AttributeError):
        return 6000


def _pool_chars(pool: list) -> int:
    """Characters the pool's schemas would cost if shown directly."""
    try:
        return sum(len(json.dumps(spec, ensure_ascii=False)) for spec in pool)
    except (TypeError, ValueError):
        return 0


_LAZY_ALWAYS = ('true', 'on', '1', 'always')
_LAZY_NEVER = ('false', 'off', '0', 'never')


def _lazy_on(pool_n, pool_chars=0) -> bool:
    """Whether this discovery uses the lazy tier.

    'auto' switches it on for MANY tools (count over the threshold) or HEAVY schemas (characters
    over the budget): two independent kinds of growth. pool_chars=0 judges by count alone, as
    older callers expect."""
    setting, threshold, _top_k = _lazy_config()
    word = str(setting).strip().lower()
    if setting is True or word in _LAZY_ALWAYS:
        return True
    if setting is False or word in _LAZY_NEVER:
        return False
    return pool_n > threshold or pool_chars > _lazy_char_budget()


def _group_of(spec) -> str:
    return spec.get('namespace') or spec.get('server') or '?'


def _menu_group(spec, group) -> dict:
    """Label and one-line description of a source on the menu."""
    catalog_entry = mcp_catalog.get(spec.get('connector_id')) or {}
    blurb = (catalog_entry.get('description') or catalog_entry.get('name') or '').strip()
    # plugins carry their manifest's description; local groups use _LOCAL_GROUP_DESC
    blurb = blurb or str(spec.get('group_desc') or '').strip()
    if not blurb and group in _LOCAL_GROUP_DESC:
        blurb = _LOCAL_GROUP_DESC[group]
    label = spec.get('label') or catalog_entry.get('name') or group
    return {'label': label, 'desc': blurb, 'n': 0}


def _connector_menu(pool, ambient=None) -> str:
    """A thin menu of the attached sources (namespace, label, tool count, one-line description),
    always shown instead of every schema. `ambient` adds the engine's own native connectors so
    the model does not think the hub's sources are all there is."""
    groups = {}
    for spec in pool:
        group = _group_of(spec)
        if group not in groups:
            groups[group] = _menu_group(spec, group)
        groups[group]['n'] += 1
    behind_gateway = _gateway_apps(pool)
    entries = []
    for group, info in groups.items():
        tail = ': ' + info['desc'][:70] if info['desc'] else ''
        reachable = behind_gateway.get(group)
        if reachable:
            # a gateway's few meta tools hide hundreds; name the apps the account connected
            tail += ' [cổng tới app đã nối: %s]' % ', '.join(reachable[:15])
        entries.append('%s (%s, %d tool)%s' % (group, info['label'], info['n'], tail))
    for server in ambient or []:
        native = f"{_amb_tools(server)} ({server['name']}, {_amb_where(server)} - tool native, gọi thẳng)"
        entries.append(native)
    return '; '.join(entries)


def _gateway_apps(pool) -> dict:
    """namespace -> apps connected behind a gateway source (Composio...), read from the gateway's
    own search tool. Non-gateway sources are left out."""
    grouped = {}
    for spec in pool:
        grouped.setdefault(_group_of(spec), []).append(spec)
    connected = {}
    for group, members in grouped.items():
        try:
            info = tool_finder.gateway_info(members)
        except Exception:
            info = None
        if info and info['connected']:
            connected[group] = info['connected']
    return connected


def _gateway_steps(entry, catalog_gateway, tool, prefix) -> list:
    apps_text = ', '.join(entry['apps'])
    search_args = catalog_gateway.get('search_args') or {'query': '<việc cần làm>'}
    gate_label = str(tool.get('label') or entry['ns'])
    steps = [
        f'Tool của {apps_text} KHÔNG nằm trong danh sách Naota: chúng ẩn sau cổng {gate_label}. '
        f"Bước 1: {_LAZY_RUN}(name='{tool.get('fn')}', args="
        f'{json.dumps(search_args, ensure_ascii=False)}).'
    ]
    if catalog_gateway.get('execute_tool'):
        runner = prefix + catalog_gateway['execute_tool']
        steps.append(
            f"Bước 2: chạy tool tìm được bằng {_LAZY_RUN}(name='{runner}', args=...) "
            'đúng theo schema nó trả về.'
        )
    if catalog_gateway.get('note'):
        steps.append(str(catalog_gateway['note']))
    if not entry['named']:
        steps.append(
            'Chỉ là gợi ý: người dùng chưa nêu tên app. '
            'Nếu một tool ở trên đã làm đúng việc thì dùng nó.'
        )
    return steps


def _gateway_guide(via, pool) -> list:
    """How to reach tools hidden behind each gateway the request touches. The catalog's `gateway`
    block names the executor and search arguments; otherwise the search tool's own schema, already
    among the hits, is the guide."""
    guides = []
    for entry in via:
        tool = entry['tool']
        catalog_entry = mcp_catalog.get(tool.get('connector_id')) or {}
        catalog_gateway = catalog_entry.get('gateway') or {}
        full_name = str(tool.get('fn') or '')
        short_name = tool.get('name')
        prefix = full_name[: -len(str(short_name))] if short_name else ''
        guide = {
            'cong': str(tool.get('label') or entry['ns']),
            'ung_dung': entry['apps'],
            'tim_tool_an': tool.get('fn'),
        }
        if entry['connected']:
            guide['da_noi'] = entry['connected']
        guide['cach_goi'] = ' '.join(_gateway_steps(entry, catalog_gateway, tool, prefix))
        guides.append(guide)
    return guides


def _source_descs(pool) -> dict:
    """namespace -> one-line description of its source (catalog, plugin manifest or local group),
    the words the menu shows. tool_finder uses them to route 'doanh thu' to an English-only POS."""
    blurbs = {}
    for spec in pool:
        group = _group_of(spec)
        if group in blurbs:
            continue
        catalog_entry = mcp_catalog.get(spec.get('connector_id')) or {}
        from_catalog = str(catalog_entry.get('description') or '').strip()
        from_plugin = str(spec.get('group_desc') or '').strip()
        blurbs[group] = from_catalog or from_plugin or _LOCAL_GROUP_DESC.get(group, '')
    return blurbs


def _rank_tools(pool, query, top_k, index=None) -> list:
    """Up to top_k tools of `pool` matching `query`, best first; [] for no match or a bare browse.
    Ranking lives in tool_finder (concepts in Vietnamese and English, BM25, source names)."""
    finder = index or tool_finder.Index(pool, _source_descs(pool))
    found = finder.search(query)
    if found['browse']:
        return []
    return [spec for spec, _score in found['hits'][:top_k]]


def _hidden_hint(hidden, only_ns=None) -> str:
    """A note about tools hidden by a connection's permission level ('' when none are).

    `only_ns` limits it to those namespaces (when a search already hit some sources); None lists
    all. It stops the model concluding a source "cannot create" when the level only hides it."""
    if not hidden:
        return ''
    notes = []
    for info in hidden.values():
        names = sorted(info.get('tools') or [])
        filtered_out = only_ns is not None and info.get('ns') not in only_ns
        if not names or filtered_out:
            continue
        notes.append(
            '%s (mức %s): %s' % (info.get('ns') or '?', info.get('perm'), ', '.join(names[:8]))
        )
    if not notes:
        return ''
    return (
        'Đang bị mức quyền của kết nối ẩn khỏi danh sách - '
        + '; '.join(notes)
        + '. Các tool này CÓ THẬT: bảo user nâng mức quyền ở trang Kết nối rồi làm lại, ĐỪNG kết '
        'luận là nguồn không làm được hay kết nối hỏng.'
    )


# Tool search answer layout: the first few hits keep a long description, the rest a short one.
_SO_KQ_DAY_DU = 3
_MO_TA_DAY_DU = 4000
_MO_TA_GON = 400
# skills a tool search also returns, after the tools
_SEARCH_SKILLS = 3


def _skills_payload(hits: list) -> dict:
    """The skills part of a tool search answer: instructions to load, not tools to run."""
    listed = [
        {
            'name': hit['slug'],
            'group': hit.get('group') or '',
            'description': hit.get('description') or '',
        }
        for hit in hits
    ]
    advice = (
        'Skills are instructions, not tools: load one with naota_use_skill(name=<name>) '
        f'(through {_LAZY_RUN} when naota_use_skill is not among your tools) '
        'and follow it, only if it fits the request.'
    )
    return {'skills': listed, 'skills_note': advice}


# Size of one search answer in characters. Hits are listed in full while they fit, the rest by a
# single line (an exact-name search returns any schema). The best hit is always given in full.
_SEARCH_BUDGET_CHARS = 6000
_MO_TA_TEN = 160
# extra hits named in one line each after the top_k with arguments
_THEM_GON = 8
# one line per tool when a search names only a source and gets its whole list
_MO_TA_LIET_KE = 90


def _tool_chars(t: dict) -> int:
    """What a tool costs when shown directly: name, description and schema."""
    try:
        schema_text = json.dumps(t.get('schema') or {}, ensure_ascii=False)
        return len(str(t.get('fn') or '')) + len(str(t.get('description') or '')) + len(schema_text)
    except (TypeError, ValueError):
        return 0


def _counted(call, pins_key: str, fn: str, size: int):
    """Count calls of a pinned tool; a pin lasts only while it is really used (tool_pins)."""

    async def counted_call(args):
        tool_pins.note_run(pins_key, fn, size, direct=True)
        return await call(args)

    return counted_call


def _squash(value) -> str:
    return ' '.join(str(value or '').split())


def _source_of(spec) -> str:
    return str(spec.get('label') or spec.get('namespace') or '')


def _other_accounts(group) -> list:
    """The same tool in other accounts of one kind, named once under the first entry."""
    return [{'name': spec.get('fn'), 'source': _source_of(spec)} for spec in group[1:]]


def _note_accounts(entry: dict, group) -> dict:
    """Adds `same_tool_in` to `entry` when the tool also lives in other accounts of its kind."""
    if group[1:]:
        entry['same_tool_in'] = _other_accounts(group)
    return entry


def _browse_listing(hits) -> list:
    """Every tool of the named source(s), by name, inside the answer budget."""
    listing = []
    spent = 0
    for group in tool_finder.group_hits(hits):
        head = group[0]
        entry = {
            'name': head.get('fn'),
            'description': _squash(head.get('description'))[:_MO_TA_LIET_KE],
        }
        _note_accounts(entry, group)
        cost = len(json.dumps(entry, ensure_ascii=False))
        if spent + cost > _SEARCH_BUDGET_CHARS:
            entry = {'name': head.get('fn')}
            cost = len(head.get('fn') or '') + 12
            if spent + cost > _SEARCH_BUDGET_CHARS + 1500:
                break
        listing.append(entry)
        spent += cost
    return listing


def _hit_listing(groups, top_k):
    """(full entries with schema, one-line entries) for the ranked hit groups.

    Only the first hits keep a long description: a flat 400-character cut once hid the list of
    apps a gateway mentioned 1000 characters into its description."""
    detailed = []
    short = []
    spent = 0
    for position, group in enumerate(groups[: top_k + _THEM_GON]):
        head = group[0]
        limit = _MO_TA_DAY_DU if position < _SO_KQ_DAY_DU else _MO_TA_GON
        entry = {
            'name': head.get('fn'),
            'source': _source_of(head),
            'description': (head.get('description') or '')[:limit],
            'schema': head.get('schema') or {'type': 'object', 'properties': {}},
        }
        _note_accounts(entry, group)
        cost = len(json.dumps(entry, ensure_ascii=False))
        overflow = short or position >= top_k or spent + cost > _SEARCH_BUDGET_CHARS
        if detailed and overflow:
            line = {
                'name': head.get('fn'),
                'source': _source_of(head),
                'description': _squash(head.get('description'))[:_MO_TA_TEN],
            }
            short.append(_note_accounts(line, group))
        else:
            detailed.append(entry)
            spent += cost
    return detailed, short


def _fill_hit_sections(payload, found, hits, top_k) -> None:
    groups = tool_finder.group_hits(hits)
    detailed, short = _hit_listing(groups, top_k)
    payload['tools'] = detailed
    if short:
        payload['more_tools'] = short
        payload['more_tools_note'] = (
            f'Also match, listed without their arguments. Call {_LAZY_SEARCH} '
            'with the exact name to get the schema of one.'
        )
    shown_groups = groups[: len(detailed) + len(short)]
    shown = {group[0].get('fn') for group in shown_groups}
    # the rest of a small named source, so a tool the words missed is one exact search away
    remainder = [
        group
        for group in tool_finder.group_hits(found.get('rest') or [])
        if group[0].get('fn') not in shown
    ]
    if remainder:
        payload['rest_of_source'] = [
            {
                'name': group[0].get('fn'),
                'description': _squash(group[0].get('description'))[:_MO_TA_LIET_KE],
            }
            for group in remainder
        ]
    if found['other']:
        payload['other_sources'] = [
            {
                'name': spec.get('fn'),
                'source': _source_of(spec),
                'description': _squash(spec.get('description'))[:_MO_TA_TEN],
            }
            for spec, _score in found['other']
        ]
    if any(len(group) > 1 for group in shown_groups):
        payload['tai_khoan'] = (
            'Tool có same_tool_in tồn tại ở nhiều tài khoản/nguồn cùng loại. Chọn đúng tài khoản '
            'người dùng nói tới; chưa rõ thì hỏi lại, đừng đoán.'
        )
    payload['goi_the_nao'] = (
        f'Gọi tool bằng {_LAZY_RUN}(name=<name>, args={{...}}). Nếu cổng làm mất khoá trong args, '
        'dùng args_json là chuỗi JSON object thay args.'
    )


def _fill_native_sections(payload, matched) -> None:
    """The engine's own matching connectors: their native tools are already in the engine's
    list and are called straight, never through the hub."""
    for origin, (_where, key, missing) in _AMB_SOURCES.items():
        same_origin = [server for server in matched if (server.get('source') or 'claude') == origin]
        if not same_origin:
            continue
        payload[key] = [
            {
                'connector': server['name'],
                'goi_the_nao': (
                    f'Tool native {_amb_tools(server)} đã có sẵn - GỌI THẲNG (KHÔNG qua '
                    f'{_LAZY_RUN}). Không thấy trong danh sách tool thì nguồn này ' + missing
                ),
            }
            for server in same_origin
        ]


def _lazy_run_args(args):
    """(tool arguments as a dict, error text) from naota_run_tool's `args` / `args_json`."""
    params = args or {}
    given = params.get('args')
    encoded = params.get('args_json')
    if encoded is not None:
        if not isinstance(encoded, str):
            return None, 'ERROR: args_json must be a JSON object encoded as a string.'
        if given not in (None, {}):
            return None, 'ERROR: use either args or args_json, not both.'
        given = encoded
    if isinstance(given, str):
        # some models wrap the arguments in a JSON string
        try:
            given = json.loads(given)
        except (ValueError, TypeError):
            return None, (
                'ERROR: invalid JSON arguments; pass an object or args_json containing a JSON object.'
            )
    if isinstance(given, dict):
        return given, ''
    if given is not None:
        return None, 'ERROR: tool arguments must be a JSON object.'
    return {}, ''


def _tail_of(name) -> str:
    return name.lower().split('__')[-1]


class _LazyTier:
    """naota_search_tools and naota_run_tool over one tool list.

    `pool` is the full spec list used for ranking; `full_route` dispatches through call_route, so
    every call keeps the guard's permissions, audit and rate limit. `ambient` connectors are
    native tools of the engine: search points at them, run cannot call them."""

    def __init__(self, pool, full_route, visible_route, top_k, ambient, hidden, pins_key, scope):
        self.pool = pool
        self.full_route = full_route
        self.visible_route = visible_route
        self.top_k = top_k
        self.ambient = ambient
        self.hidden = hidden
        self.pins_key = pins_key
        self.scope = scope
        self.menu = _connector_menu(pool, ambient)
        self.specs_by_name = {spec.get('fn'): spec for spec in pool} if pins_key else {}
        self._index = None

    def index(self):
        # built on the first search, since most turns never search
        if self._index is None:
            self._index = tool_finder.Index(self.pool, _source_descs(self.pool))
        return self._index

    def _no_match_text(self) -> str:
        hint = _hidden_hint(self.hidden)
        text = (
            'Không thấy tool khớp. Nguồn đang đấu: '
            + (self.menu or '(chưa có nguồn nào)')
            + f'. Gọi lại {_LAZY_SEARCH} với TÊN NGUỒN (liệt kê mọi tool của nguồn đó) hoặc mô tả '
            'việc bằng từ khác, tiếng Việt hay tiếng Anh đều được.'
        )
        return f'{text} {hint}' if hint else text

    async def search(self, args):
        query = (args or {}).get('query') or ''
        if self.pins_key:
            tool_pins.note_search(self.pins_key)
        found = self.index().search(query)
        matched_native = _match_ambient(self.ambient, query)
        hits = found['hits']
        gateways = found.get('via') or []
        # skills answer the same search by their whole description, at the suggestion bar
        skill_hits = []
        if self.scope and 'naota_use_skill' in self.full_route and str(query).strip():
            skill_hits = await asyncio.to_thread(
                skill_finder.search,
                self.scope,
                str(query),
                _SEARCH_SKILLS,
                '',
                skill_finder.SUGGEST_MIN_UNITS,
            )
        if not (hits or matched_native or gateways):
            if skill_hits:
                return json.dumps(_skills_payload(skill_hits), ensure_ascii=False)
            return self._no_match_text()
        payload = {}
        if gateways:
            # first: for an app behind a gateway this is the answer
            payload['qua_cong'] = _gateway_guide(gateways, self.pool)
        hint = _hidden_hint(self.hidden, {spec.get('namespace') for spec, _score in hits})
        if hint:
            payload['luu_y_quyen'] = hint
        if found['browse']:
            # the request named a source and nothing else: list it by name
            sources = sorted({_source_of(spec) for spec, _score in hits})
            listing = _browse_listing(hits)
            payload['source_tools'] = listing
            payload['source_note'] = (
                f"Mọi tool của {', '.join(sources)} ({len(listing)}/{len(hits)} nhóm). "
                f'Gọi {_LAZY_SEARCH} với đúng tên một tool để lấy tham số của nó.'
            )
        elif hits:
            _fill_hit_sections(payload, found, hits, self.top_k)
        _fill_native_sections(payload, matched_native)
        if skill_hits:
            payload.update(_skills_payload(skill_hits))
        return json.dumps(payload, ensure_ascii=False)

    def _resolve_name(self, name):
        """(tool name to call, error text) for a name that is not in the route.

        A bare name without its source prefix resolves when exactly one tool ends with it; an
        explicit 'ns__tool' never silently goes to another account. Otherwise the nearest names
        are offered."""
        offered = {spec.get('fn') for spec in self.pool} | set(self.visible_route)
        eligible = [key for key in self.full_route if key in offered or not self.pool]
        nearest = [
            key
            for key in tool_finder.suggest_names(name, eligible)
            if key not in (_LAZY_SEARCH, _LAZY_RUN)
        ]
        same_tail = []
        if '__' not in name:
            same_tail = [key for key in nearest if _tail_of(key) == _tail_of(name)]
        if len(same_tail) == 1:
            return same_tail[0], ''
        if not nearest:
            return None, (
                f"ERROR: không có tool '{name}'. Dùng {_LAZY_SEARCH} để lấy đúng tên "
                '(phải khớp y hệt kết quả tìm).'
            )
        labels = {spec.get('fn'): _source_of(spec) for spec in self.pool}
        options = '; '.join(
            f'{key} ({labels[key]})' if labels.get(key) else f'{key}' for key in nearest
        )
        return None, (
            f"ERROR: không có tool '{name}'. Gần nhất: {options}. Gọi lại {_LAZY_RUN} với đúng "
            'một tên ở trên (chọn đúng tài khoản người dùng nói tới).'
        )

    async def run(self, args):
        name = str((args or {}).get('name') or '').strip()
        tool_args, problem = _lazy_run_args(args)
        if problem:
            return problem
        if not name:
            return f"ERROR: thiếu 'name'. Dùng {_LAZY_SEARCH} để tìm tên tool trước."
        if name in (_LAZY_SEARCH, _LAZY_RUN):
            return f"ERROR: '{name}' là meta-tool, không gọi qua {_LAZY_RUN}."
        if name not in self.full_route:
            name, problem = self._resolve_name(name)
            if problem:
                return problem
        if name in self.specs_by_name:
            # a call that needed a search first: what earns a tool its pin
            tool_pins.note_run(self.pins_key, name, _tool_chars(self.specs_by_name[name]))
        view = (args or {}).get('result_view')
        if not view:
            return await mcp_client.call_route(self.full_route, name, tool_args)
        return await self._run_with_view(name, tool_args, view)

    async def _run_with_view(self, name, tool_args, view):
        """Cut an explicit view from the WHOLE result (the inner call runs unshaped), then shape
        what is left like any result. Same guarded route, one execution."""
        from tool_result_view import project_result

        reader = tool_result_shaper.audience()
        with tool_result_shaper.raw_results():
            whole = await mcp_client.call_route(self.full_route, name, tool_args)
        projected = project_result(whole, view, tool_name=name)
        if projected is whole and isinstance(whole, str):
            # a status line before the JSON ('HTTP 200 OK\n---\n{...}') hides it from the view
            parsed = tool_result_shaper.parse_document(whole)
            if parsed is not None and not parsed.multi and parsed.prefix.strip():
                body = json.dumps(parsed.data, ensure_ascii=False)
                trimmed = project_result(body, view, tool_name=name)
                if trimmed is not body:
                    projected = trimmed
        if reader != 'model':
            return projected
        with tool_result_shaper.for_model():
            return await asyncio.to_thread(_shape_view, projected, name, self.scope)

    def search_spec(self) -> dict:
        has_tool = {spec.get('fn') for spec in self.pool}
        blurb = (
            'TÌM tool MCP theo NHU CẦU rồi mới nạp (tiết kiệm token: tool chỉ vào ngữ cảnh khi '
            'cần). query = mô tả việc cần làm hoặc tên nguồn. Nguồn đang đấu: '
            + (self.menu or '(chưa có nguồn nào)')
            + f'. Kết quả trả tên + tham số tool để gọi tiếp qua {_LAZY_RUN}; nếu khớp nguồn tài '
            'khoản Claude thì trả hướng dẫn gọi thẳng tool native mcp__<tên>__*.'
        )
        if scout.TOOL in has_tool:
            blurb += SCOUT_HINT.format(run=_LAZY_RUN)
        if code_mode.TOOL in has_tool:
            blurb += CODE_MODE_HINT.format(run=_LAZY_RUN)
        query_prop = {
            'type': 'string',
            'description': "Việc cần làm / nguồn / từ khoá, vd 'doanh thu POS hôm nay'",
        }
        return {
            'fn': _LAZY_SEARCH,
            'server': 'naota',
            'name': _LAZY_SEARCH,
            'description': blurb,
            'schema': {
                'type': 'object',
                'properties': {'query': query_prop},
                'required': ['query'],
            },
        }


_RUN_TOOL_DESC = (
    f'GỌI một tool MCP đã tìm được qua {_LAZY_SEARCH}. name = tên tool (đúng y hệt kết quả tìm), '
    'args = tham số (object). Quyền/audit/giới hạn tần suất áp y như gọi trực tiếp. Nếu backend '
    'làm mất khoá trong args, dùng args_json là chuỗi JSON đầy đủ, ví dụ {"op":"pending"}.'
)


def _run_tool_spec() -> dict:
    view_props = {
        'pointer': {'type': 'string', 'description': 'JSON pointer, e.g. /data/tasks'},
        'fields': {'type': 'array', 'items': {'type': 'string'}},
        'offset': {'type': 'integer', 'minimum': 0},
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200},
    }
    view_note = (
        'Optional explicit JSON view after execution. Keeps errors and source IDs. '
        'Does not cache or replay tools.'
    )
    json_note = (
        'Tham số tool dưới dạng chuỗi JSON object; dùng thay args để giữ nguyên các khoá động, '
        'ví dụ {"op":"pending"}.'
    )
    properties = {
        'name': {'type': 'string', 'description': f'Tên tool lấy từ {_LAZY_SEARCH}'},
        'args': {'type': 'object', 'description': 'Tham số tool (object)'},
        'args_json': {'type': 'string', 'description': json_note},
        'result_view': {
            'type': 'object',
            'description': view_note,
            'properties': view_props,
            'additionalProperties': False,
        },
    }
    return {
        'fn': _LAZY_RUN,
        'server': 'naota',
        'name': _LAZY_RUN,
        'description': _RUN_TOOL_DESC,
        'schema': {'type': 'object', 'properties': properties, 'required': ['name']},
    }


def _lazy_tools_and_route(
    visible_tools,
    visible_route,
    pool,
    full_route,
    top_k,
    ambient=None,
    hidden=None,
    pins_key='',
    scope='',
):
    """(tool specs, route) in lazy mode: the visible tools plus the two meta tools."""
    tier = _LazyTier(pool, full_route, visible_route, top_k, ambient or [], hidden, pins_key, scope)
    tools = [*visible_tools, tier.search_spec(), _run_tool_spec()]
    route = dict(visible_route)
    route[_LAZY_SEARCH] = {'call': tier.search}
    route[_LAZY_RUN] = {'call': tier.run}
    return tools, route


def _pin_visible(pool, route, pins, pins_key, visible_tools, visible_route) -> None:
    """Show the brain's pinned tools directly (after the core ones) while they fit the budget.

    The size limits are checked on every request, since a description can grow after the pins
    were chosen. A pinned tool stays in the pool too, so search still finds it; a pin this level
    or pool does not hold is simply skipped."""
    pool_by_name = {spec['fn']: spec for spec in pool}
    spent = 0
    for pinned_name in pins:
        entry = route.get(pinned_name) or {}
        if pinned_name not in pool_by_name or not entry.get('call'):
            continue
        cost = _tool_chars(pool_by_name[pinned_name])
        if cost > tool_pins.MAX_TOOL_CHARS or spent + cost > tool_pins.BUDGET_CHARS:
            continue
        spent += cost
        visible_tools.append(pool_by_name[pinned_name])
        counted = _counted(entry['call'], pins_key, pinned_name, cost)
        visible_route[pinned_name] = {**entry, 'call': counted}


def _apply_lazy(
    tools_spec,
    route,
    include_ambient=False,
    hidden=None,
    force=False,
    pins_key='',
    pins=(),
    scope='',
):
    """Hide the pool behind the search/run meta tools when the lazy tier is on; else unchanged.

    The pool is every tool except the core set (CORE_TOOL_FNS and routes flagged `hat_nhan`),
    built-ins and plugins included. `include_ambient` adds the engine's own native connectors to
    the menu and search. `pins_key`/`pins` (tool_pins) put the most used tools back on display."""

    def is_core(spec):
        return spec['fn'] in CORE_TOOL_FNS or (route.get(spec['fn']) or {}).get('hat_nhan')

    pool = [spec for spec in tools_spec if not is_core(spec)]
    if not force and not _lazy_on(len(pool), _pool_chars(pool)):
        return tools_spec, route
    pooled = {spec['fn'] for spec in pool}
    visible_tools = [spec for spec in tools_spec if spec['fn'] not in pooled]
    visible_route = {name: entry for name, entry in route.items() if name not in pooled}
    if pins:
        _pin_visible(pool, route, pins, pins_key, visible_tools, visible_route)
    top_k = _lazy_config()[2]
    ambient = _ambient_for(_ambient_kind(include_ambient))
    return _lazy_tools_and_route(
        visible_tools,
        visible_route,
        pool,
        route,
        top_k,
        ambient,
        hidden,
        pins_key=pins_key,
        scope=scope,
    )


# ---- discovery: connections plus built-ins, cached ----


def _store_mtime() -> float:
    """Stamp that tells whether the tool table must be rebuilt.

    Sums the connection store, the removed-pack ledger and the packs folder, since both of the
    latter change the connector list without touching mcp_servers.json. This is the slow path for
    hand-made changes (within the 60 s TTL); endpoints call invalidate_cache() directly."""
    return _STORE_MTIME.get()


def _store_mtime_now() -> float:
    stamp = 0.0
    watched = (mcp_store.STORE, STATE_DIR / 'core-off.json', STATE_DIR / 'packs')
    for item in watched:
        with contextlib.suppress(OSError):
            stamp += item.stat().st_mtime
    return stamp


# Kept in memory (kept.py) so hub requests do not stat three files on the event loop each time;
# invalidate_cache() drops it with the tool lists.
_STORE_MTIME = kept.Value(
    lambda: _store_mtime_now(),
    key=lambda: (str(mcp_store.STORE), str(STATE_DIR)),
    name='hub store mtime',
)


def _scope_tools(tools, route, allowlist) -> tuple:
    if allowlist is None:
        return tools, route
    meta_tools = ('naota_run_tool', 'naota_search_tools')
    chosen = set()
    for name in (key for key in route if key not in meta_tools):
        if any(fnmatch.fnmatchcase(name, pattern) for pattern in allowlist):
            chosen.add(name)
    kept_tools = [spec for spec in tools if spec['fn'] in chosen]
    kept_route = {name: entry for name, entry in route.items() if name in chosen}
    return kept_tools, kept_route


async def discover_all(
    mode='full',
    vault_root=None,
    include_plugins=True,
    include_ambient=False,
    force_refresh=False,
    force_lazy=False,
    staging=False,
    workspace_root=None,
    coding_ctx_cua_phien=None,
    for_bot=False,
    tool_allowlist=None,
    use_pins=True,
):
    """(tool specs, route) for one mode: the shared cached list (`_discover_all_cached`, which
    documents the arguments) plus the tools bound to the current turn (`_with_turn_tools`)."""
    tools, route = await _discover_all_cached(
        mode,
        vault_root,
        include_plugins,
        include_ambient,
        force_refresh=force_refresh,
        force_lazy=force_lazy,
        staging=staging,
        workspace_root=workspace_root,
        coding_ctx_cua_phien=coding_ctx_cua_phien,
        for_bot=for_bot,
        tool_allowlist=tool_allowlist,
        use_pins=use_pins,
    )
    if tool_allowlist is None:
        return _with_turn_tools(tools, route, mode)
    # a gated step answers with its own list only
    return tools, route


def _with_turn_tools(tools, route, mode):
    """Add the tools of ONE turn (today: `ask_staff` of a dedicated bot with a staff contact).

    They are never cached, since cached lists are shared by every turn of a mode and brain. The
    tool decides from the bound turn and the bot record (offered only at full level, checked
    again when called) and its outside actions are marked like a plugin's."""
    try:
        import staff_requests

        extra = staff_requests.turn_tool((mode or 'full').strip().lower())
    except Exception as exc:  # noqa: BLE001
        # a broken extra never costs the turn its normal tools
        print(f'[hub] turn tools: {type(exc).__name__}: {exc}', file=sys.stderr)
        extra = None
    if not extra:
        return tools, route
    spec, entry = extra
    name = spec['fn']
    if name in route:
        return tools, route
    wrapped = dict(entry, call=_outside_plugin_call(name, entry['call']))
    merged_route = dict(route)
    merged_route[name] = wrapped
    return [*tools, spec], merged_route


def _reply_language() -> str:
    try:
        import localefmt

        return localefmt.ngon_ngu_tra_loi()
    except Exception:
        return ''


def _list_class(connector, raw, spec):
    """(class used for listing, multiplexed flag) of one MCP tool.

    A multi-action tool (an `arg_rules.param` in its schema, like Pancake's `action`) lists as a
    read and is checked per call. A tool with `call_rules` lists at the lightest class its rules
    allow, so a write-only bundle does not show at read-only."""
    rules = (connector or {}).get('arg_rules') or {}
    properties = (spec.get('schema') or {}).get('properties') or {}
    per_command = mcp_catalog.call_rule(connector, raw['tool']) is not None
    by_param = bool(rules.get('param') and rules['param'] in properties)
    multiplexed = by_param or per_command
    if multiplexed and not per_command:
        return 'read', multiplexed
    return mcp_catalog.classify(connector, raw['tool'], None), multiplexed


def _hidden_by_level(level, cls) -> bool:
    if level == 'readonly':
        return cls in ('write', 'danger')
    return level == 'safe' and cls == 'danger'


# listing class -> lowest run mode that may call it (anything else needs full)
_MCP_REQUIRED_MODE = {'read': 'readonly', 'write': 'safe'}


def _mcp_tools_for_mode(raw_tools, raw_route, mode, for_bot):
    """(specs, guarded route, hidden) for the dialled MCP tools at this mode."""
    import browser_login

    specs = []
    route = {}
    # conn_id -> {'perm', 'ns', 'tools'}: tools that exist but the level hides
    hidden = {}
    # after the owner signed a browser in, no bot may drive that browser connection at all
    owner_browser = for_bot and browser_login.in_use()
    # a gated Team step lists like full, so the gate can turn an action into an approval request
    listing_mode = 'full' if mode == team_gate.HUB_MODE else mode
    for spec in raw_tools:
        raw = raw_route.get(spec['fn'])
        if not raw or (owner_browser and browser_login.is_browser_spec(raw.get('spec'))):
            continue
        conn = raw['conn']
        server_url = (raw.get('spec') or {}).get('url') or conn.get('url')
        connector = mcp_catalog.with_server_read_only(
            mcp_catalog.get(conn.get('connector_id')), {'url': server_url}
        )
        level = mcp_catalog.effective_perm(conn.get('perm'), listing_mode)
        cls, multiplexed = _list_class(connector, raw, spec)
        if _hidden_by_level(level, cls):
            bucket = hidden.setdefault(
                conn['id'], {'perm': level, 'ns': conn.get('namespace'), 'tools': []}
            )
            bucket['tools'].append(raw['tool'])
            continue
        specs.append(spec)
        # source_type, source_id and the fields after it are registry metadata, not dispatch
        route[spec['fn']] = {
            'call': _guard(raw, spec['fn'], mode),
            'conn': conn,
            'tool': raw['tool'],
            'source_type': 'mcp',
            'source_id': conn.get('id') or conn.get('namespace'),
            'effect': cls,
            'required_mode': _MCP_REQUIRED_MODE.get(cls, 'full'),
            'multiplexed': multiplexed,
            'health': 'healthy',
        }
    return specs, route, hidden


def _add_data_tools(tools_spec, route, query_route, query_specs, vault_root, mode, for_bot):
    """naota_query, naota_code, naota_scout, naota_recall and naota_wiki where they apply.

    naota_query (and naota_code) only with a connected source: nothing is ever stored without
    one. Their two dicts are filled later, once every route is final. naota_code runs code the
    model wrote, naota_scout starts a run on the owner's background model, recall and wiki read the
    owner's assistants and brain: none of them is ever given to a customer bot."""
    brain = str(vault_root or '')

    def attach(pair):
        spec, entry = pair
        tools_spec.append(spec)
        route[spec['fn']] = entry
        return entry

    if any(entry.get('conn') for entry in route.values()):
        query_entry = attach(tool_result_tools.build(query_route, query_specs, brain))
        # every route behind the tool search too (job_recipes.replay)
        query_entry['full_route'] = query_route
        if code_mode.enabled() and not for_bot:
            attach(code_mode.build(query_route, brain, mode))
    if for_bot:
        return
    if scout.available():
        attach(scout.build(vault_root, mode))
    if agent_recall.tool_available():
        attach(agent_recall.build(vault_root, mode))
    if vault_root and wiki_recall.tool_available():
        attach(wiki_recall.build(vault_root, STATE_DIR))


def _merge_plugin_tools(tools_spec, route, plugin_specs, plugin_route) -> None:
    """Add plugin tools; a name that already exists (MCP or built-in) is never shadowed."""
    for spec in plugin_specs:
        name = spec['fn']
        if name in route:
            print(f"[hub] plugin tool '{name}' trùng tool đã có - bỏ qua", file=sys.stderr)
            continue
        tools_spec.append(spec)
        route[name] = plugin_route[name]
        entry = route[name]
        if entry.get('call') and entry.get('effect') == 'danger':
            entry['call'] = _outside_plugin_call(name, entry['call'])


def _wrap_hooks(route, plugins_host, mode, vault_root) -> None:
    for name in list(route):
        inner = route[name].get('call')
        if inner:
            route[name]['call'] = plugins_host.wrap_with_hooks(name, inner, mode, vault_root)


def _drop_owner_only(tools_spec, route):
    """Owner-only tools leave a bot's list before the lazy tier, or naota_run_tool would reach them."""
    for name in OWNER_ONLY_TOOLS:
        route.pop(name, None)
    return [spec for spec in tools_spec if spec.get('fn') not in OWNER_ONLY_TOOLS]


def _finish_routes(route, brain) -> None:
    # shaping is the outermost layer of every connection tool, added after the plugin hooks
    for name, entry in route.items():
        if entry.get('conn') and entry.get('tool') and entry.get('call'):
            entry['call'] = _shaped_call(entry['call'], entry, name, brain)
    add_send_receipts(route)
    add_order_receipts(route)


def _cache_entry(tools_spec, route, skipped, previous, stamp, epoch, inventory):
    missing = frozenset(map(str, skipped))
    streak = 0
    if missing:
        repeated = bool(
            previous
            and previous.get('missing') == missing
            and previous.get('mtime') == stamp
            and previous.get('epoch') == epoch
        )
        streak = int(previous.get('missing_streak') or 0) + 1 if repeated else 1
    return {
        'tools': tools_spec,
        'route': route,
        'ts': time.time(),
        'mtime': stamp,
        'epoch': epoch,
        'ttl': _CACHE_TTL_THIEU if skipped else _CACHE_TTL,
        'missing': missing,
        'missing_streak': streak,
        'inventory_tools': inventory[0],
        'inventory_route': inventory[1],
    }


def _schedule_refresh(key, redial) -> None:
    """Rebuild one cache entry in the background, at most one refresh per key at a time."""
    if key in _refreshing:
        return
    _refreshing.add(key)

    async def refresh():
        try:
            await redial()
        except Exception as exc:  # noqa: BLE001
            # the next caller simply dials again
            print(f'[hub] background refresh failed: {type(exc).__name__}: {exc}', file=sys.stderr)
        finally:
            _refreshing.discard(key)

    try:
        asyncio.get_running_loop().create_task(refresh())
    except RuntimeError:
        _refreshing.discard(key)


async def _discover_all_cached(
    mode='full',
    vault_root=None,
    include_plugins=True,
    include_ambient=False,
    force_refresh=False,
    force_lazy=False,
    staging=False,
    workspace_root=None,
    coding_ctx_cua_phien=None,
    for_bot=False,
    tool_allowlist=None,
    use_pins=True,
):
    """The full (tool specs, route) for one mode; route entries are already guarded and audited.

    - include_plugins=False drops plugin tools (an SDK engine that loads plugins in process).
    - include_ambient: naota_connections and lazy search also name the engine's native
      connectors (the hub only points at them). API engines pass False.
    - staging: naota_read_file may open chat uploads; only owner chats pass it.
    - workspace_root: extra root(s) for file tools in a coding session. It is part of the cache
      key, as two sessions on different repos need different routes.
    - use_pins=False (Naota Gate): no pinned tools and no counting. Pins name single accounts and
      do not belong in a list given to an outside AI; search still reaches every tool."""
    mode = (mode or 'full').strip().lower()
    # the read_docs bot level gets its document tools and nothing else, decided before anything
    # else is discovered so later changes can never leak into it
    if mode == chatbot_doc_tools.MODE:
        return _scope_tools(*chatbot_doc_tools.build(vault_root), tool_allowlist)
    # The language comes from settings (cached lists are shared by turns) and is in the key, so a
    # language change in Settings shows the right skill list at once.
    lang = _reply_language()
    # The session's chip is in the key: naota_run_command's route holds the session context, so
    # sessions with different chips must not share an entry. So is the coding session id (its
    # read ledger, restore points and terminal belong to one session), kept LAST because
    # bo_cache_phien reads it there. Pins are in the key too; use_pins=False uses an empty
    # counter and None as pins, never sharing an entry with a brain that has no pins yet.
    chip = getattr(coding_ctx_cua_phien, 'permission_mode', '') or ''
    coding_session = getattr(coding_ctx_cua_phien, 'session_id', '') if workspace_root else ''
    pins_key = tool_pins.key(vault_root, bot=for_bot) if use_pins else ''
    pins = tool_pins.pinned(pins_key) if use_pins else None
    key = (
        mode,
        str(vault_root or ''),
        bool(include_plugins),
        _ambient_kind(include_ambient),
        bool(force_lazy),
        lang,
        bool(staging),
        _ten_goc(workspace_root),
        chip,
        bool(for_bot),
        pins,
        str(coding_session or ''),
    )
    if tool_allowlist is not None:
        tool_allowlist = tuple(sorted(set(tool_allowlist)))
        key = (*key[:-1], tool_allowlist, key[-1])
    from improvement_task_skill_scope import ScopeUnavailable, current

    task_scope = current(vault_root or '')
    cache = _cache if task_scope is None else task_scope._hub_cache
    epoch = _cache_epoch
    held = cache.get(key)
    stamp = _store_mtime()
    usable = bool(
        held and not force_refresh and held['mtime'] == stamp and held.get('epoch') == epoch
    )
    if usable and time.time() - held['ts'] < held.get('ttl', _CACHE_TTL):
        if task_scope is not None:
            # a private cache hit still re-checks enabled skills and sources
            task_scope.manifests(lang)
        return held['tools'], held['route']
    if usable and task_scope is None and _stale_servable(held):

        def redial():
            return _discover_all_cached(
                mode,
                vault_root,
                include_plugins,
                include_ambient,
                force_refresh=True,
                force_lazy=force_lazy,
                staging=staging,
                workspace_root=workspace_root,
                coding_ctx_cua_phien=coding_ctx_cua_phien,
                for_bot=for_bot,
                tool_allowlist=tool_allowlist,
                use_pins=use_pins,
            )

        _schedule_refresh(key, redial)
        return held['tools'], held['route']

    # The blocking parts of a dial (decrypting the store, reading every SKILL.md, loading plugins)
    # run on worker threads: a cache miss on the loop used to freeze every other request.
    connections = await asyncio.to_thread(mcp_store.resolved, enabled_only=True)
    skipped = set()
    raw_tools, raw_route = await mcp_client.discover_resolved(connections, bo_qua=skipped)
    tools_spec, route, hidden = _mcp_tools_for_mode(raw_tools, raw_route, mode, for_bot)
    built_tools, built_route = await asyncio.to_thread(
        _builtin_tools, mode, vault_root, include_ambient, hidden, lang, staging, skipped,
        workspace_root=workspace_root, coding_ctx_cua_phien=coding_ctx_cua_phien, for_bot=for_bot,
    )  # fmt: skip
    tools_spec.extend(built_tools)
    route.update(built_route)
    query_route = {}
    query_specs = {}
    _add_data_tools(tools_spec, route, query_route, query_specs, vault_root, mode, for_bot)
    # plugin tools (bundled and vault) for every engine, then pre/post tool hooks if any plugin
    # registered one (no overhead otherwise)
    try:
        import plugins_host

        if include_plugins:
            listed, routed = await asyncio.to_thread(plugins_host.plugin_tools, mode, vault_root)
            _merge_plugin_tools(tools_spec, route, listed, routed)
        if plugins_host.has_tool_hooks(vault_root):
            _wrap_hooks(route, plugins_host, mode, vault_root)
    except Exception as exc:
        print(f'[hub] plugin host lỗi: {type(exc).__name__}: {exc}', file=sys.stderr)
    if for_bot:
        tools_spec = _drop_owner_only(tools_spec, route)
    _finish_routes(route, str(vault_root or ''))
    # the full list before the lazy tier, for the capability registry (metadata only)
    inventory = (list(tools_spec), dict(route))
    query_route.update(route)
    query_specs.update((spec['fn'], spec) for spec in tools_spec)
    if tool_allowlist is not None:
        # filtered BEFORE any lazy dispatcher can capture the full table; an unlisted name also
        # fails in call_route, so a forged tools/call cannot bypass the advertised list
        tools_spec, route = _scope_tools(tools_spec, route, tool_allowlist)
    else:
        # the lazy tier sits after built-ins and plugins so they stay visible; its run tool keeps
        # the full route
        tools_spec, route = _apply_lazy(
            tools_spec,
            route,
            include_ambient,
            hidden,
            force=force_lazy,
            scope=str(vault_root or ''),
            pins_key=pins_key,
            pins=pins,
        )
    if task_scope is not None:
        if _cache_epoch != epoch or current(vault_root) is not task_scope:
            raise ScopeUnavailable('task_skill_discovery_changed')
        task_scope.manifests(lang)
    elif _cache_epoch != epoch:
        # invalidate_cache() ran during the dial: the list may predate the change, so it goes to
        # this caller only and is not stored
        return tools_spec, route
    cache[key] = _cache_entry(tools_spec, route, skipped, cache.get(key), stamp, epoch, inventory)
    if cache is _cache:
        _prune_cache()
    return tools_spec, route


def _stale_servable(ent: dict) -> bool:
    """Can this expired entry be handed out while a background refresh runs?

    A complete list: up to _CACHE_STALE_MAX old. A partial list: only after two dials in a row
    missed the same sources, and up to _CACHE_STALE_THIEU_MAX old."""
    age = time.time() - ent['ts']
    if ent.get('ttl', _CACHE_TTL) == _CACHE_TTL:
        return age < _CACHE_STALE_MAX
    if int(ent.get('missing_streak') or 0) < 2:
        return False
    return age < _CACHE_STALE_THIEU_MAX


def _entry_age_stamp(item) -> float:
    return float(item[1].get('ts') or 0)


def _prune_cache() -> int:
    """Hold the module cache to _CACHE_MAX entries: first drop entries too old to serve, then the
    oldest ones (never one being refreshed). Returns how many were removed."""
    if len(_cache) <= _CACHE_MAX:
        return 0
    moment = time.time()
    removed = 0
    expired = [
        key
        for key, entry in list(_cache.items())
        if moment - float(entry.get('ts') or 0) >= _CACHE_STALE_MAX
    ]
    for key in expired:
        if _cache.pop(key, None) is not None:
            removed += 1
    excess = len(_cache) - _CACHE_MAX
    if excess <= 0:
        return removed
    oldest_first = sorted(list(_cache.items()), key=_entry_age_stamp)
    for key in [key for key, _ in oldest_first[:excess] if key not in _refreshing]:
        if _cache.pop(key, None) is not None:
            removed += 1
    return removed


def registry_inventory(
    mode='full',
    vault_root=None,
    include_plugins=True,
    include_ambient=False,
    force_lazy=False,
    staging=False,
    workspace_root=None,
    coding_ctx_cua_phien=None,
):
    """The cached pre-lazy snapshot (no discovery I/O, never shown to a model)."""
    normal_mode = (mode or 'full').strip().lower()
    brain = str(vault_root or '')
    from improvement_task_skill_scope import current

    task_scope = current(vault_root or '')
    if task_scope is None:
        short_key = (
            normal_mode,
            brain,
            bool(include_plugins),
            _ambient_kind(include_ambient),
            bool(force_lazy),
            bool(staging),
        )
        entry = _cache.get(short_key) or {}
    else:
        lang = _reply_language()
        task_scope.manifests(lang)
        coding_session = getattr(coding_ctx_cua_phien, 'session_id', '') if workspace_root else ''
        scoped_key = (
            normal_mode,
            brain,
            bool(include_plugins),
            _ambient_kind(include_ambient),
            bool(force_lazy),
            lang,
            bool(staging),
            _ten_goc(workspace_root),
            getattr(coding_ctx_cua_phien, 'permission_mode', '') or '',
            False,
            tool_pins.pinned(tool_pins.key(vault_root)),
            str(coding_session or ''),
        )
        entry = task_scope._hub_cache.get(scoped_key) or {}
        if entry.get('epoch') != _cache_epoch:
            entry = {}
    specs = entry.get('inventory_tools') or entry.get('tools') or []
    routes = entry.get('inventory_route') or entry.get('route') or {}
    return list(specs), dict(routes)


def _drop_keys(matches) -> int:
    doomed = [key for key in list(_cache) if isinstance(key, tuple) and matches(key)]
    for key in doomed:
        _cache.pop(key, None)
    return len(doomed)


def bo_cache_phien(sid: str) -> int:
    """Drop the cached tool lists built for ONE session (keys ending in its id).

    Background work on API engines gets a fresh session id per run, so without this a 5-minute
    loop would leave hundreds of tool lists in memory a day. Returns how many went."""
    wanted = str(sid or '')
    if not wanted:
        return 0
    return _drop_keys(lambda key: bool(key) and key[-1] == wanted)


def drop_bot_cache() -> int:
    """Forget tool lists built for customer bots (tenth key field `for_bot`), so a bot loses the
    owner's browser as soon as it is signed in (browser_login). Unlike `invalidate_cache` no
    session is closed. Returns how many entries went."""
    return _drop_keys(lambda key: len(key) > 9 and key[9] is True)


def invalidate_cache() -> None:
    """After a connection is added, changed or removed: rebuild tool lists and close old sessions."""
    global _cache_epoch
    _cache_epoch += 1
    _cache.clear()
    _STORE_MTIME.drop()
    # reload the account connector list on the next discovery
    _ambient_cache['ts'] = 0.0
    with contextlib.suppress(Exception):
        untouched = _single_socket_unchanged()
        for item in [c for c in mcp_store.list_connections() if c['id'] not in untouched]:
            # A session still downloading its package closes after its handshake (killing it
            # mid-install leaves a broken npx folder); one in the middle of a call closes after
            # the call (closing kills its process tree, and a half-sent message with it).
            mcp_client.pool.invalidate(item['id'], defer_if_starting=True, defer_if_busy=True)


def _single_socket_unchanged() -> set:
    """Live sessions `invalidate_cache` leaves running: enabled stdio account connectors with one
    socket per account (catalog `isolate_home`, i.e. personal Zalo) whose session runs exactly
    the spec they have now. Restarting them means a fresh Zalo login and missed messages; a real
    change (new spec, disabled, re-login) still restarts them elsewhere."""
    survivors = set()
    try:
        for resolved in mcp_store.resolved(enabled_only=True):
            one_socket = (resolved.get('connector') or {}).get('isolate_home')
            if (resolved.get('transport') or '') == 'stdio' and one_socket:
                if mcp_client.pool.holds_spec(mcp_client._conn_spec(resolved)):
                    survivors.add(resolved['id'])
    except Exception as exc:  # noqa: BLE001
        # when unsure, restart as before
        print(f'[mcp_hub] invalidate_cache keep: {type(exc).__name__}: {exc}', file=sys.stderr)
        return set()
    return survivors


# ---- HTTP endpoint /hub/mcp (mounted by main.py), minimal Streamable HTTP ----


def _rpc_error(mid, code: int, message: str) -> dict:
    failure = {'code': code, 'message': message}
    return {'jsonrpc': '2.0', 'id': mid, 'error': failure}


# ---- which brain a hub call works on ----
# The X-Naota-Vault header is written only when Naota itself starts the engine; a shared Codex
# profile deliberately omits it (two brains would race on the file). Sessions the user opens on
# their own therefore reach the hub without a vault. Failing closed exists to prevent running on
# the WRONG brain, not to stay silent, so the open brain is inferred here and every result that
# took the inferred path says which brain it ran on.
_BRAIN_CACHE = {'ts': 0.0, 'root': '', 'nguon': ''}
# short, so switching brains in the dashboard applies almost at once
_BRAIN_TTL = 10.0


def _brains_dir() -> Path:
    """The folder holding every brain (one subfolder each).

    Same rule as main.BRAINS_DIR without importing main (main imports this module). The
    environment is read on every call so tests can change BRAINS_DIR."""
    fallback = Path(__file__).parent.parent / 'brains'
    return Path(os.getenv('BRAINS_DIR', str(fallback)))


def _brain_duy_nhat() -> str:
    """The only brain on this machine, or '' when there are none or several (nothing to confuse
    it with, e.g. a fresh install before its first chat)."""
    try:
        folders = [
            entry
            for entry in sorted(_brains_dir().iterdir())
            if entry.is_dir() and not entry.name.startswith('.')
        ]
    except OSError:
        return ''
    if len(folders) != 1:
        return ''
    only = folders[0]
    try:
        return str(only.resolve())
    except OSError:
        return str(only)


def _brain_tu_phien(ung: object) -> str:
    """The absolute brain path stored in `sessions.brain`, or '' when it cannot be trusted.

    The column is not always a path: older or early-created sessions hold the short name 'brain'
    for the default brain. A relative value such as '.' would resolve against the process cwd to
    a real folder that is no brain at all. So 'brain' maps to the default brain, an existing
    absolute path to itself, anything else to '' (the later inference steps take over)."""
    stored = str(ung or '').strip()
    if not stored:
        return ''
    if stored == 'brain':
        # the default brain the owner chose ('Brain Default' until then)
        candidate = default_brain.path(_brains_dir())
    else:
        candidate = Path(stored).expanduser()
        if not candidate.is_absolute():
            return ''
    try:
        if not candidate.is_dir():
            return ''
        return str(candidate.resolve())
    except OSError:
        return ''


def quen_brain_dang_mo() -> None:
    """Forget the cached open brain (after a switch that must apply at once; used by tests)."""
    _BRAIN_CACHE.update(ts=0.0, root='', nguon='')


def _brain_dang_mo() -> tuple:
    """(path, how it was found) of the inferred open brain; ('', '') when nothing fits."""
    moment = time.time()
    if moment - _BRAIN_CACHE['ts'] < _BRAIN_TTL:
        return _BRAIN_CACHE['root'], _BRAIN_CACHE['nguon']
    found, origin = '', ''
    try:
        import sessions

        latest = _brain_tu_phien(sessions.get_store().brain_gan_nhat())
        if latest:
            found, origin = latest, 'phien'
    except Exception as exc:
        print(f'[hub brain] {type(exc).__name__}: {exc}', file=sys.stderr)
    if not found:
        single = _brain_duy_nhat()
        if single:
            found, origin = single, 'duy-nhat'
    _BRAIN_CACHE.update(ts=moment, root=found, nguon=origin)
    return found, origin


def last_used_brain() -> str:
    """The brain a call without a vault header falls back to (last chat touched, or the only
    brain); '' when none can be told. Naota Gate's `naota_brains` marks it `last_used`."""
    found = _brain_dang_mo()[0]
    return found or ''


def _vault_header_readings(raw) -> list:
    """Ways to read a vault header: verbatim, percent-decoded (how Codex sends accented brain
    names, see `encode_vault_header`), and raw UTF-8 that Starlette decoded as latin-1."""
    readings = [raw, unquote(raw)]
    with contextlib.suppress(Exception):
        readings.append(raw.encode('latin-1').decode('utf-8'))
    return list(dict.fromkeys(readings))


def resolve_vault(raw_vault) -> tuple:
    """(vault_root, source, broken header) for one hub call.

    source: 'header' (sent correctly), 'phien' (the open brain), 'duy-nhat' (the only brain on
    the machine) or '' (unknown). A non-empty broken header means the client did send one but it
    points at no real folder, which must be said out loud: the client believes it sent it."""
    raw = (raw_vault or '').strip()
    broken = ''
    if raw:
        for reading in _vault_header_readings(raw):
            with contextlib.suppress(Exception):
                folder = Path(reading).expanduser().resolve()
                if folder.is_dir() and not vault_header_refused(folder):
                    return str(folder), 'header', ''
        broken = raw
    inferred, origin = _brain_dang_mo()
    if not inferred:
        return None, '', broken
    return inferred, origin, broken


_NGUON_CHU = {
    'phien': 'brain đang mở (cuộc trò chuyện gần nhất)',
    'duy-nhat': 'brain duy nhất trên máy này',
}


def _ten_hien_brain(vault_root: 'str | Path') -> str:
    """The brain's display name (brain_label), or its folder name when that fails."""
    try:
        import brain_label

        return brain_label.display(vault_root)
    except Exception:
        return Path(vault_root).name


def _broken_header_note(header_hong) -> str:
    return (
        f'Header X-Naota-Vault có gửi nhưng trỏ vào "{header_hong}"'
        ' - đường dẫn này không có thật trên máy chủ nên hub không dùng được.'
    )


def _ghi_chu_brain(nguon, vault_root, header_hong) -> str:
    """The line added under a tool result so the user always sees which brain the call ran on."""
    if nguon not in _NGUON_CHU:
        return ''
    title = _ten_hien_brain(vault_root)
    note = (
        f'(Naota đang làm việc trên brain "{title}" - {vault_root}. Lượt gọi này tới hub không '
        f'kèm header X-Naota-Vault nên hub lấy {_NGUON_CHU[nguon]}. Muốn brain khác thì đổi '
        'brain trên dashboard, hoặc thêm header X-Naota-Vault vào cấu hình MCP của client.)'
    )
    if not header_hong:
        return note
    return '(' + _broken_header_note(header_hong) + ') ' + note


# Naota Gate: tools that never touch a brain get no `brain` argument and no brain line. Connection
# tools are shared by every brain and are recognised by their route instead.
_GATE_BRAINLESS = frozenset(
    {'naota_connections', 'naota_web_search', 'naota_web_fetch', _LAZY_SEARCH}
)


def _declares_brain(spec: 'dict | None') -> bool:
    """The tool has its own `brain` parameter, which the Gate then leaves alone."""
    properties = ((spec or {}).get('schema') or {}).get('properties') or {}
    return isinstance(properties, dict) and 'brain' in properties


def _gate_brain_bound(name: str, ent, spec) -> bool:
    """A Gate tool whose work happens inside one brain (files, skills, tasks, reminders...)."""
    if not ent or name in _GATE_BRAINLESS or ent.get('conn'):
        return False
    return not _declares_brain(spec)


def _gate_brain_spec(spec: dict, ent) -> dict:
    """The tool as the Gate lists it: brain-bound tools gain the optional `brain` property. Always
    a copy, since the cached spec also serves Naota's own engines."""
    if not _gate_brain_bound(spec.get('fn'), ent, spec):
        return spec
    import gate_brain as brains

    schema = dict(spec.get('schema') or {'type': 'object'})
    properties = dict(schema.get('properties') or {})
    properties['brain'] = dict(brains.BRAIN_PARAM)
    schema['properties'] = properties
    return dict(spec, schema=schema)


def _gate_take_brain(name, arguments, spec, bound) -> tuple:
    """(arguments without the Gate's `brain`, the brain asked for or '').

    `brain` is removed from every tool that does not declare it, so passing it to a web search or
    a POS tool breaks nothing; it only chooses a brain for brain-bound tools. Through
    naota_run_tool it may sit in the inner args of a Naota tool (connection tools are named
    `<source>__<tool>` and keep theirs)."""
    if _declares_brain(spec) or not isinstance(arguments, dict):
        return arguments, ''
    trimmed = dict(arguments)
    wanted = trimmed.pop('brain', None)
    inner = trimmed.get('args')
    lift = (
        name == _LAZY_RUN
        and isinstance(inner, dict)
        and 'brain' in inner
        and '__' not in str(trimmed.get('name') or '')
    )
    if lift:
        inner = dict(inner)
        nested = inner.pop('brain', None)
        trimmed['args'] = inner
        if wanted in (None, ''):
            wanted = nested
    if wanted is None:
        wanted = ''
    elif not isinstance(wanted, str):
        wanted = str(wanted)
    return trimmed, wanted.strip() if bound else ''


def _chan_doan_thieu_brain(header_hong):
    """Tail added to an error when no brain could be inferred. It names exactly what is missing
    and who causes it, since from the client side the error looks like a machine fault."""
    lead = ''
    if header_hong:
        lead = (
            f'Header X-Naota-Vault có gửi nhưng trỏ vào "{header_hong}", '
            'đường dẫn này không có thật trên máy chủ. '
        )
    body = (
        'lượt gọi này tới hub không mang brain nào, và Naota cũng chưa suy ra được brain đang '
        f'mở (chưa có cuộc trò chuyện nào, mà thư mục {_brains_dir()} đang có nhiều hơn một '
        'brain nên hub không đoán bừa). Thiếu header là chuyện của cấu hình MCP phía client: '
        'Naota chỉ tự gắn X-Naota-Vault khi CHÍNH nó khởi động engine, còn phiên Codex do người '
        'dùng tự mở thì dùng profile chung vốn không mang header. Cách chữa: chat một lượt ở '
        'dashboard để Naota biết brain đang mở, hoặc thêm "X-Naota-Vault" = "<đường dẫn brain>" '
        'vào http_headers của server naota trong cấu hình MCP.)'
    )
    return '\n\n(CHẨN ĐOÁN: ' + lead + body


def _rpc_result(mid, payload) -> dict:
    return {'jsonrpc': '2.0', 'id': mid, 'result': payload}


def _rpc_text(mid, text, failed=None) -> dict:
    """A tools/call answer carrying one text block; failure follows the ERROR: prefix by default."""
    is_error = text.startswith('ERROR:') if failed is None else failed
    return _rpc_result(mid, {'content': [{'type': 'text', 'text': text}], 'isError': is_error})


# The hub announces only the `tools` capability, but many clients still ask for these; answering
# -32601 gets the server treated as non-compliant and disconnected, so empty lists are returned.
_EMPTY_LISTS = {
    'resources/list': 'resources',
    'resources/templates/list': 'resourceTemplates',
    'prompts/list': 'prompts',
}


def _allowlist_kwargs(tool_allowlist) -> dict:
    # passed only when set, so callers without the keyword keep working
    return {} if tool_allowlist is None else {'tool_allowlist': tool_allowlist}


def _initialize_result(params, gate) -> dict:
    info = {
        'protocolVersion': params.get('protocolVersion') or mcp_client.PROTOCOL,
        'capabilities': {'tools': {}},
        'serverInfo': {'name': 'naota-hub', 'version': '1.0'},
    }
    if gate is not None:
        # Naota Gate asks a coding agent to offer Naota Sync, so connecting Gate is the whole setup
        import chat_bridge as bridge

        info['instructions'] = bridge.GATE_INSTRUCTIONS
    return info


async def _list_tools(
    mid, mode, vault_root, include_plugins, include_ambient, for_bot, gate, tool_allowlist
):
    # Through Naota Gate no pinned tools: pins follow single accounts of this brain.
    tools, listed_route = await discover_all(
        mode,
        vault_root=vault_root,
        include_plugins=include_plugins,
        include_ambient=include_ambient,
        for_bot=for_bot,
        use_pins=gate is None,
        **_allowlist_kwargs(tool_allowlist),
    )
    if gate is not None:
        # the Gate's own chat tools (chat_bridge) come first; brain-bound tools gain `brain`
        import chat_bridge as bridge

        gate_specs = [_gate_brain_spec(spec, listed_route.get(spec['fn'])) for spec in tools]
        tools = bridge.tool_specs(mode) + gate_specs
    if tool_allowlist is not None:
        tools = _scope_tools(tools, {spec['fn']: {} for spec in tools}, tool_allowlist)[0]
    advertised = []
    for spec in tools:
        advertised.append(
            {
                'name': spec['fn'],
                'description': spec.get('description') or spec['fn'],
                'inputSchema': spec.get('schema') or {'type': 'object', 'properties': {}},
            }
        )
    return _rpc_result(mid, {'tools': advertised})


async def _gate_chat_call(mid, name, params, mode, gate):
    import chat_bridge as bridge

    source = (gate or {}).get('source') or ''
    answer = await bridge.goi_tool(
        name,
        params.get('arguments') or {},
        mode,
        source,
        base_url=str((gate or {}).get('base_url') or ''),
    )
    # finished work this AI has not read yet rides on its next call
    answer = bridge.attach_unread(name, answer, source)
    return _rpc_text(mid, answer)


async def _call_tool(
    mid,
    params,
    mode,
    include_plugins,
    include_ambient,
    vault_root,
    vault_nguon,
    vault_header_hong,
    for_bot,
    gate,
    tool_allowlist,
):
    name = params.get('name') or ''
    if tool_allowlist is not None and not _scope_tools([], {name: {}}, tool_allowlist)[1]:
        return _rpc_text(mid, "ERROR: Tool is outside this workflow's allowed list.", True)
    if gate is not None:
        import chat_bridge as bridge

        if name in bridge.TOOLS:
            return await _gate_chat_call(mid, name, params, mode, gate)
    # the same list tools/list gave (no pins through the Gate, and no counting)
    discover_options = dict(
        include_plugins=include_plugins,
        include_ambient=include_ambient,
        for_bot=for_bot,
        use_pins=gate is None,
        **_allowlist_kwargs(tool_allowlist),
    )
    arguments = params.get('arguments') or {}
    tools, route = await discover_all(mode, vault_root=vault_root, **discover_options)
    brain_bound = False
    if gate is not None:
        # The optional `brain` picks this call's brain among registered brains; permissions and
        # path checks stay as they are, only the root moves.
        spec = next((item for item in tools if item.get('fn') == name), None)
        names_connection = (
            name == _LAZY_RUN
            and isinstance(arguments, dict)
            and '__' in str(arguments.get('name') or '')
        )
        brain_bound = _gate_brain_bound(name, route.get(name), spec) and not names_connection
        arguments, wanted = _gate_take_brain(name, arguments, spec, brain_bound)
        if wanted:
            import gate_brain as brains

            picked, problem = await asyncio.to_thread(brains.resolve, wanted)
            if problem:
                return _rpc_text(mid, 'ERROR: ' + problem, True)
            vault_nguon = 'argument'
            if picked['path'] != vault_root:
                vault_root = picked['path']
                tools, route = await discover_all(mode, vault_root=vault_root, **discover_options)
    with tool_result_shaper.for_model():
        answer = str(await mcp_client.call_route(route, name, arguments))
    # CLI tool loops are out of Naota's sight: compact JSON and repeat references happen here
    answer = tool_result_reuse.lean_for_cli(answer, name, arguments)
    if gate is not None:
        # the Gate names the brain in English under brain-bound results instead of the header note
        if brain_bound and (vault_root or answer.startswith('ERROR:')):
            import gate_brain as brains

            answer += '\n\n' + brains.result_line(vault_root, vault_nguon)
        import chat_bridge as bridge

        answer = bridge.attach_unread(name, answer, (gate or {}).get('source') or '')
        return _rpc_text(mid, answer)
    note = _ghi_chu_brain(vault_nguon, vault_root, vault_header_hong)
    if note:
        answer += '\n\n' + note
    elif not vault_root and answer.startswith('ERROR:'):
        # no brain could be inferred: the diagnosis goes only under errors
        answer += _chan_doan_thieu_brain(vault_header_hong)
    return _rpc_text(mid, answer)


async def _handle_one(
    msg,
    mode,
    include_plugins=True,
    include_ambient=False,
    vault_root=None,
    vault_nguon='',
    vault_header_hong='',
    for_bot=False,
    gate=None,
    tool_allowlist=None,
):
    mid = msg.get('id')
    method = msg.get('method') or ''
    params = msg.get('params') or {}
    if method == 'initialize':
        return _rpc_result(mid, _initialize_result(params, gate))
    if method.startswith('notifications/'):
        return None
    if method == 'ping':
        return _rpc_result(mid, {})
    if method in _EMPTY_LISTS:
        return _rpc_result(mid, {_EMPTY_LISTS[method]: []})
    if method == 'tools/list':
        return await _list_tools(
            mid, mode, vault_root, include_plugins, include_ambient, for_bot, gate, tool_allowlist
        )
    if method == 'tools/call':
        return await _call_tool(
            mid,
            params,
            mode,
            include_plugins,
            include_ambient,
            vault_root,
            vault_nguon,
            vault_header_hong,
            for_bot,
            gate,
            tool_allowlist,
        )
    return _rpc_error(mid, -32601, f'method không hỗ trợ: {method}')


_ALLOWLIST_NAME = re.compile('[A-Za-z0-9_.*-]{1,200}')


def _parse_allowlist(raw):
    """The X-Naota-Tool-Allowlist header as a list of name patterns; ValueError when invalid."""
    parsed = json.loads(raw)
    if len(raw) > 16000 or not isinstance(parsed, list) or len(parsed) > 256:
        raise ValueError('invalid tool allowlist')
    for item in parsed:
        if not isinstance(item, str) or not _ALLOWLIST_NAME.fullmatch(item):
            raise ValueError('invalid tool allowlist')
    return parsed


def _header(request, name) -> str:
    return (request.headers.get(name) or '').strip()


async def handle_http(request) -> Response:
    """POST /hub/mcp, authenticated by the hub Bearer token (never the dashboard session)."""
    supplied = request.headers.get('authorization') or ''
    # a public endpoint whose only guard is the token: compare in constant time
    if not _secrets.compare_digest(supplied, 'Bearer ' + hub_token()):
        return JSONResponse({'error': 'unauthorized'}, status_code=401)
    mode = (request.headers.get('x-naota-mode') or 'full').strip().lower()
    # SDK engines that load plugins in process ask the hub to leave plugin tools out
    include_plugins = _header(request, 'x-naota-no-plugins') != '1'
    # only engines with native connectors of their own need the ambient hints
    include_ambient = _ambient_kind(_header(request, 'x-naota-engine').lower())
    # A dedicated bot's config sends X-Naota-Bot: 1 and loses OWNER_ONLY_TOOLS; the header can
    # only take tools away. The vault header is resolved later (`resolve_vault`), and a missing
    # one is inferred and announced in the result.
    for_bot = _header(request, 'x-naota-bot') == '1'
    tool_allowlist = None
    raw_allowlist = request.headers.get('x-naota-tool-allowlist')
    if raw_allowlist is not None:
        try:
            tool_allowlist = _parse_allowlist(raw_allowlist)
        except (ValueError, TypeError):
            return JSONResponse({'error': 'invalid_tool_allowlist'}, status_code=400)
        # a gated step's Codex runs with the user's own servers disabled: do not name them
        include_ambient = ''
    # Bind who is talking (for tool hooks), always, even to None, so this request never inherits
    # a turn from the surrounding context. A forged or stale key simply resolves to None.
    turn_key = request.headers.get(turn_context.HEADER.lower())
    turn_token = turn_context.bind(turn_context.resolve_key(turn_key))
    # the same key names this turn's record of repeated results (tool_result_reuse)
    reuse_token = tool_result_reuse.HUB_TURN.set(tool_result_reuse.turn_id_for_key(turn_key))
    # CLI engines also load skills natively, so these requests see canonical skills only
    import improvement_activation as activation

    try:
        with activation.cli_transport():
            return await tra_loi_jsonrpc(
                request,
                mode,
                include_plugins=include_plugins,
                include_ambient=include_ambient,
                raw_vault=request.headers.get('x-naota-vault'),
                for_bot=for_bot,
                **_allowlist_kwargs(tool_allowlist),
            )
    finally:
        tool_result_reuse.HUB_TURN.reset(reuse_token)
        turn_context.reset(turn_token)


async def _handle_one_traced(msg, *args, **kwargs) -> 'dict | None':
    """`_handle_one` with a trace of startup requests (initialize, tools/list), so a Claude Code
    startup timeout can tell "never reached the hub" from "answered late" (hub_trace)."""
    method = msg.get('method') if isinstance(msg, dict) else None
    trace = hub_trace.begin(method)
    try:
        return await _handle_one(msg, *args, **kwargs)
    finally:
        hub_trace.end(trace)


async def tra_loi_jsonrpc(
    request,
    mode,
    include_plugins=True,
    include_ambient=False,
    raw_vault=None,
    for_bot=False,
    gate=None,
    tool_allowlist=None,
):
    """Read the JSON-RPC body of `request`, run it through the hub and return a Response.

    No authentication here: `handle_http` and other doors (a plugin with its own OAuth through
    `register_http`) authenticate first and then share this exact path, so tool lists, permission
    levels and brain notes never drift apart. `gate` (Naota Gate, {'source': '<AI name>'}) adds the
    chat_bridge tools; None keeps them away from Naota's own engines."""
    vault_root, vault_nguon, vault_header_hong = resolve_vault(raw_vault)
    if gate is not None and vault_nguon != 'header':
        # the Gate's chosen default brain beats "the brain used last"; without one, unchanged
        import gate_brain as brains

        fixed = await asyncio.to_thread(brains.default_brain)
        if fixed:
            vault_root = fixed['path']
            vault_nguon = 'gate-default'
    # read_docs serves the bot's own brain, named only by a valid header; falling back to the
    # owner's open brain would hand a stranger the owner's documents
    docs_only = (mode or '').strip().lower() == chatbot_doc_tools.MODE
    if docs_only and vault_nguon != 'header':
        vault_root = None
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(_rpc_error(None, -32700, 'parse error'), status_code=400)
    shared = (mode, include_plugins, include_ambient, vault_root, vault_nguon, vault_header_hong)
    options = dict(for_bot=for_bot, gate=gate, **_allowlist_kwargs(tool_allowlist))
    try:
        if not isinstance(body, list):
            single = await _handle_one_traced(body, *shared, **options)
            if single is None:
                return Response(status_code=202)
            return JSONResponse(single)
        answers = []
        for message in body:
            reply = await _handle_one_traced(message, *shared, **options)
            if reply is not None:
                answers.append(reply)
        if answers:
            return JSONResponse(answers)
        return Response(status_code=202)
    except Exception as exc:
        print(f'[hub] {type(exc).__name__}: {exc}', file=sys.stderr)
        request_id = body.get('id') if isinstance(body, dict) else None
        return JSONResponse(_rpc_error(request_id, -32603, f'lỗi nội bộ: {type(exc).__name__}'))


# ---- engine configs for Claude Code, Codex, Antigravity: one entry pointing at the hub ----


def _has_connections() -> bool:
    try:
        return any(item.get('enabled') for item in mcp_store.list_connections())
    except Exception:
        return False


def _brain_suffix_and_header(vault_root, headers) -> str:
    """Add X-Naota-Vault for a brain and return the per-brain file suffix ('' without a brain).

    Engine config files are shared by every session, so they are split per brain (hash suffix):
    two brains running at once must never read each other's header."""
    if not vault_root:
        return ''
    brain = resolved_vault_path(vault_root)
    headers['X-Naota-Vault'] = encode_vault_header(brain)
    digest = hashlib.sha1(brain.encode('utf-8')).hexdigest()
    return '_' + digest[:10]


def _write_private_json(path, payload) -> str:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    with contextlib.suppress(Exception):
        # it holds the hub token, so lock it down like .hub_token
        os.chmod(path, 0o600)
    return str(path)


def _engine_headers(mode, engine) -> dict:
    return {
        'Authorization': 'Bearer ' + hub_token(),
        'X-Naota-Mode': mode,
        'X-Naota-Engine': engine,
    }


def claude_config_path(mode='full', vault_root=None, bot=False):
    """Write the --mcp-config file with the single 'naota' entry; None with no enabled connection
    (Claude then keeps the machine's own MCP setup).

    `vault_root` adds X-Naota-Vault so the hub's file tools are locked to that brain through
    `_safe_path`; `_apply_mcp` always passes the run's brain when known (without it a scheduled job
    could land on the brain of the latest chat). Bots blocked from Claude's native Read/Write rely
    on this. `bot=True` adds X-Naota-Bot: 1 (the hub then hides OWNER_ONLY_TOOLS) and writes a
    separate `_bot` file. X-Naota-Engine=claude tells the hub to mention the account connectors."""
    mode = (mode or 'full').strip().lower()
    # the read_docs bot level needs no connection: its tools come from the bot's own brain
    if not _has_connections() and mode != chatbot_doc_tools.MODE:
        return None
    headers = _engine_headers(mode, 'claude')
    suffix = _brain_suffix_and_header(vault_root, headers)
    if bot:
        headers['X-Naota-Bot'] = '1'
        suffix = suffix + '_bot'
    target = STATE_DIR / ('.mcp_hub_%s%s.json' % (mode, suffix))
    entry = {'type': 'http', 'url': hub_url(), 'headers': headers}
    return _write_private_json(target, {'mcpServers': {'naota': entry}})


def antigravity_config_path(mode='full', vault_root=None):
    """A private mcp_config file for one `agy` run, split per brain like Claude's.

    Used only when the installed `agy` accepts a config file flag (`AntigravityCLI._build_args`
    checks). It is written anyway because the HOME config agy loads is shared, and two brains at
    once would overwrite each other's X-Naota-Vault. The entry shape comes from
    `antigravity_cli.hub_entry`."""
    mode = (mode or 'full').strip().lower()
    headers = _engine_headers(mode, 'antigravity')
    suffix = _brain_suffix_and_header(vault_root, headers)
    try:
        import antigravity_cli as agy_cli

        entry = agy_cli.hub_entry(hub_url(), headers)
    except Exception:
        address = hub_url()
        entry = {'serverUrl': address, 'url': address, 'headers': headers, 'disabled': False}
    target = STATE_DIR / ('.mcp_agy_%s%s.json' % (mode, suffix))
    return _write_private_json(target, {'mcpServers': {'naota': entry}})


def _toml_str(s) -> str:
    escaped = str(s).replace('\\', '\\\\').replace('"', '\\"')
    return f'"{escaped}"'


def codex_profile_name() -> str:
    """This install's Codex profile name (file `~/.codex/<name>.config.toml`).

    Several native installs on one VPS share a user and HOME; a fixed name would let the later
    one overwrite the earlier one's hub URL and token, silently. The port is part of the name;
    the default port keeps plain 'naota' so existing machines need no new file."""
    port = hub_port()
    if port == 7777:
        return 'naota'
    return 'naota-%d' % port


def codex_home_dir() -> Path:
    """The Codex home Naota runs account 1 with, so the profile lands where Codex reads it.

    Same rule as claude_cli.codex_env and plan_accounts.default_home: CODEX_HOME when set, else
    `<home>/.codex` (the Windows install sets CODEX_HOME inside the install folder)."""
    override = (os.environ.get('CODEX_HOME') or '').strip()
    if override:
        return Path(override).expanduser()
    with contextlib.suppress(Exception):
        # imported lazily: claude_cli is heavy and this module loads early
        import claude_cli as claude_cli_mod

        home = claude_cli_mod._home_dir()
        if str(home) not in ('', '.'):
            return home / '.codex'
    return Path.home() / '.codex'


def codex_profile_path() -> Path:
    return codex_home_dir() / (codex_profile_name() + '.config.toml')


# The hub entry pre-approves its own calls in Codex. Naota runs Codex with approvals set to
# never; under a read-only or workspace-write sandbox Codex would then refuse every hub call
# ("requires approval, but approval policy is never") and background jobs would read nothing.
# The hub enforces X-Naota-Mode on each call, so approving at the Codex layer widens nothing.
# Verified on Codex 0.147 to 0.172; the key exists since 0.130, so there is no version gate. It
# lives in the profile, the single source for `-p`, app-server overrides and extra accounts.
CODEX_TOOLS_APPROVAL_KEY = 'default_tools_approval_mode'
CODEX_TOOLS_APPROVAL = 'approve'


def _codex_profile_text(mode) -> str:
    def pair(key, value):
        return f'{_toml_str(key)} = {_toml_str(value)}'

    rows = [
        '[mcp_servers.naota]',
        'url = ' + _toml_str(hub_url()),
        'startup_timeout_sec = 20',
        CODEX_TOOLS_APPROVAL_KEY + ' = ' + _toml_str(CODEX_TOOLS_APPROVAL),
        '[mcp_servers.naota.http_headers]',
        pair('Authorization', 'Bearer ' + hub_token()),
        pair('X-Naota-Mode', mode),
        # tells the hub this is Codex, so the user's own Codex MCP servers get named
        pair('X-Naota-Engine', 'codex'),
        '',
    ]
    return '\n'.join(rows)


def codex_profile(mode='full'):
    """Write ~/.codex/<profile>.config.toml with the hub entry, so `codex exec -p <profile>` sees
    every Naota tool. Written even with no connections: the hub always has built-in plugins."""
    target = codex_profile_path()
    try:
        content = _codex_profile_text(mode)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding='utf-8')
        with contextlib.suppress(Exception):
            # holds the hub token
            os.chmod(target, 0o600)
        return codex_profile_name()
    except Exception as exc:
        print(f'[hub codex profile] {exc}', file=sys.stderr)
        return None


# Prefix of the per-process brain override. The header name must NOT be quoted: Codex splits `-c`
# keys on '.' and keeps quotes, so a quoted name becomes an invalid header that its MCP client
# drops with a warning, and the hub falls back to the machine's latest session (a job once ran on
# the wrong brain that way).
CODEX_VAULT_KEY = 'mcp_servers.naota.http_headers.X-Naota-Vault'


def encode_vault_header(vault: str) -> str:
    """An X-Naota-Vault value must be ASCII (engine HTTP clients refuse or drop anything else), so
    an accented brain path is percent-encoded; `resolve_vault` tries it raw first, then decoded.
    ASCII paths come back unchanged."""
    if vault.isascii():
        return vault
    return quote(vault, safe='/:\\ ')


def resolved_vault_path(vault_root: 'str | Path') -> str:
    """The brain folder as an absolute path, or the value as given when it cannot be resolved."""
    try:
        absolute = Path(vault_root).expanduser().resolve()
    except Exception:
        return str(vault_root)
    return str(absolute)


def vault_header_value(vault_root: 'str | Path') -> str:
    """X-Naota-Vault for a brain folder, resolved then encoded. Every writer of the header uses
    this, so no engine gets a raw non-ASCII header and loses its hub tools."""
    return encode_vault_header(resolved_vault_path(vault_root))


def codex_vault_override(vault_root) -> 'str | None':
    """A per-process `-c` override carrying the brain, so the shared profile is never rewritten
    (two brains at once would race on it)."""
    if not vault_root:
        return None
    return CODEX_VAULT_KEY + '=' + _toml_str(vault_header_value(vault_root))


CODEX_MODE_KEY = 'mcp_servers.naota.http_headers.X-Naota-Mode'
_CODEX_MODES = ('suggest', 'auto', 'full', 'gated')


def _replace_override(extra_config, key, value):
    """Drop earlier `-c key=...` entries from the list (in place) and append the new one."""
    marker = key + '='
    extra_config[:] = [item for item in extra_config if not str(item).startswith(marker)]
    extra_config.append(marker + value)
    return extra_config


def dat_codex_mode(extra_config: list, mode) -> list:
    """Pin the hub permission level of ONE Codex process with a `-c` override.

    The shared profile says full (the chat path), so background jobs at suggest or auto would
    otherwise reach hub tools at full. Unknown levels fall back to the strictest one."""
    level = str(mode or 'full').strip().lower()
    if level not in _CODEX_MODES:
        level = 'suggest'
    return _replace_override(extra_config, CODEX_MODE_KEY, _toml_str(level))


def dat_codex_vault(extra_config: list, vault_root) -> list:
    """Put the brain override into ONE CodexCLI's `-c` list, replacing an earlier one.

    The Telegram engine keeps one CodexCLI across turns; only appending would leave [A, B] after
    switching A -> B -> A and Codex takes the later value. The old quoted form is removed too."""
    stale_prefixes = (CODEX_VAULT_KEY + '=', 'mcp_servers.naota.http_headers."X-Naota-Vault"=')
    extra_config[:] = [item for item in extra_config if not str(item).startswith(stale_prefixes)]
    override = codex_vault_override(vault_root)
    if override:
        extra_config.append(override)
    return extra_config


# Scheduled background work on Codex makes the hub a REQUIRED server. Codex waits only about a
# second for optional servers before dropping them from the turn, while a hub tools/list after
# the cache expires takes about two, so jobs randomly lost every hub tool. With `required = true`
# Codex waits up to the startup timeout, and a hub that never comes up stops `codex exec` before
# the model is called (claude_cli.codex_error_text reads that error). Only set when the hub
# profile exists; otherwise Codex refuses to start ("invalid transport").
CODEX_REQUIRED_KEY = 'mcp_servers.naota.required'
# `features.apps = false` removes the ChatGPT apps server, whose tools bypass the hub and its
# permission level (a detour models did take).
CODEX_APPS_KEY = 'features.apps'

# A required hub that answers late costs the WHOLE run, so it gets longer than the profile's 20
# seconds (scheduled runs were lost when several started in the same minute). Chat keeps 20.
CODEX_REQUIRED_TIMEOUT_KEY = 'mcp_servers.naota.startup_timeout_sec'
CODEX_REQUIRED_TIMEOUT_S = 45


def dat_codex_hub_bat_buoc(extra_config: list) -> list:
    """Mark the hub entry required in ONE CodexCLI's `-c` list, replacing earlier values."""
    replaced = (CODEX_REQUIRED_KEY + '=', CODEX_REQUIRED_TIMEOUT_KEY + '=')
    extra_config[:] = [item for item in extra_config if not str(item).startswith(replaced)]
    extra_config.extend(
        [
            CODEX_REQUIRED_KEY + '=true',
            '%s=%d' % (CODEX_REQUIRED_TIMEOUT_KEY, CODEX_REQUIRED_TIMEOUT_S),
        ]
    )
    return extra_config


_SERVER_KEY = re.compile('[A-Za-z0-9_-]+')


def dat_codex_team_gated(extra_config: list, tat_server=()) -> list:
    """Configure ONE Codex process of a GATED Team step (team_gate): hub level `gated`, no ChatGPT
    apps (they bypass the hub), no shell network in the workspace sandbox. Chat and workflow
    processes never get this.

    `tat_server` lists the user's own top-level Codex MCP servers, which Codex would call outside
    the gate; they are switched off for this process only (config.toml is untouched). A name that
    is not a plain config key raises ValueError."""
    for server in tat_server:
        if server == 'naota' or not _SERVER_KEY.fullmatch(str(server)):
            raise ValueError('cannot switch off Codex MCP server: ' + str(server))
    dat_codex_mode(extra_config, 'gated')
    dat_codex_tat_app(extra_config)
    _replace_override(extra_config, 'sandbox_workspace_write.network_access', 'false')
    for server in tat_server:
        _replace_override(extra_config, 'mcp_servers.' + server + '.enabled', 'false')
    return extra_config


def dat_codex_tat_app(extra_config: list) -> list:
    """Turn off the ChatGPT apps (`codex_apps`) for ONE CodexCLI, replacing an earlier value."""
    return _replace_override(extra_config, CODEX_APPS_KEY, 'false')


# ---- connection checks (adding an account, the Test button) ----


def _walk_path(obj, path: str):
    node = obj
    for step in path.split('.'):
        if isinstance(node, dict):
            node = node.get(step)
            continue
        if not isinstance(node, list):
            return None
        try:
            node = node[int(step)]
        except (ValueError, IndexError):
            return None
    if isinstance(node, (str, int, float)):
        return node
    return None


def _json_candidates(text):
    yield text
    for opener, closer in (('{', '}'), ('[', ']')):
        if opener in text:
            yield text[text.find(opener) : text.rfind(closer) + 1]
        else:
            yield ''


def _extract_label(text: str, paths) -> str:
    """The account or shop name found in a validate tool's result text."""
    document = None
    for candidate in filter(None, _json_candidates(text)):
        try:
            document = json.loads(candidate)
            break
        except (json.JSONDecodeError, ValueError):
            continue
    if document is None:
        found = re.search('"name"\\s*:\\s*"([^"]{2,80})"', text or '')
        return found.group(1) if found else ''
    # Parsed JSON with no matching path gives '' (the UI shows the connector name) rather than
    # the first "name" anywhere, which could be a tag name.
    for path in paths or []:
        value = _walk_path(document, path)
        if value:
            return str(value)[:80]
    return ''


# Google never asks again for scopes already granted: re-consent only shows per-scope ticks for
# new ones. Removing the app from the account's permissions page is the only way to start over.
REVOKE_HINT = (
    ' Đăng nhập lại mà Google không hiện ô tick quyền nào là bình thường: quyền đã cấp thì nó '
    'cho qua thẳng. Muốn tick lại từ đầu thì gỡ Naota tại https://myaccount.google.com/permissions '
    'rồi Kết nối lại.'
)


def _missing_scope_note(conn_id) -> str:
    """A sentence naming exactly which scopes an OAuth connection lacks, or '' when unknown."""
    if not conn_id:
        return ''
    try:
        import oauth_mcp as oauth

        report = oauth.scope_report(conn_id)
        if report.get('missing'):
            names = ', '.join(oauth.short_scopes(report['missing']))
            return f' Token hiện tại thiếu: {names}.'
    except Exception as exc:
        print(f'[hub scope] {exc}', file=sys.stderr)
    return ''


_PREVIEW_URL = 'https://developers.google.com/workspace/preview'
_CONSOLE_LINK = re.compile('https://console\\.developers\\.google\\.com/apis/[^\\s"\'\\\\]+')
_MCP_HOST = re.compile('\\b([a-z0-9-]*mcp)\\.googleapis\\.com')


def _disabled_api_advice(original, lowered) -> str:
    console = _CONSOLE_LINK.search(original)
    advice = 'API này chưa được bật trong project Google Cloud của bạn.'
    if console:
        advice += '\nBật tại: ' + console.group(0)
    mcp_host = _MCP_HOST.search(lowered)
    if mcp_host:
        advice += (
            '\nLưu ý: server MCP của Google là API riêng ('
            + mcp_host.group(0)
            + '), phải bật THÊM bên cạnh API thường, và tài khoản Google phải ghi danh Workspace '
            'Developer Preview Program (miễn phí): ' + _PREVIEW_URL
        )
    return advice


def _scope_advice(conn_id) -> str:
    # The token is valid but lacks one scope; after an update only signing in AGAIN adds it.
    return (
        'Tài khoản đã kết nối nhưng token chưa đủ phạm vi quyền cho tool này.'
        + _missing_scope_note(conn_id)
        + ' Bấm Đăng nhập lại và tick chọn đầy đủ các quyền. Nếu vừa cập nhật Naota thì BẮT BUỘC '
        'đăng nhập lại: token cũ chỉ mang những quyền xin ở bản trước, xoá kết nối rồi tạo lại '
        'cũng không thêm được quyền mới.' + REVOKE_HINT
    )


_DENIED_ADVICE = (
    'Google từ chối chính TÀI KHOẢN đang đăng nhập (403 PERMISSION_DENIED). Đây KHÔNG phải Naota '
    "chặn: mức quyền của kết nối chặn thì Naota báo bằng tiếng Việt kèm chữ 'bị chặn'. Với server "
    'MCP của Google, lỗi này thường do 1 trong 2: tài khoản đó chưa ghi danh Google Workspace '
    'Developer Preview Program, hoặc project chưa bật API MCP riêng. Ghi danh tính theo TỪNG tài '
    'khoản Google, nên vừa đổi sang tài khoản khác là phải ghi danh lại cho tài khoản mới. Nếu là '
    'email theo tên miền riêng (Workspace) thì quản trị viên của miền phải cho phép nữa. Ghi danh: '
    + _PREVIEW_URL
)


def _any_in(lowered, needles) -> bool:
    return any(needle in lowered for needle in needles)


def chan_doan_loi(err, conn_id=''):
    """Advice for familiar Google/OAuth error families; '' when the error is not recognised, so the
    caller decides what to say and no diagnosis is invented.

    Used on real tool calls, not only the Test button: a bare "The caller does not have
    permission" once led a model to blame Naota's hub. `conn_id` lets the scope branch name the
    exact missing scopes."""
    original = (err or '').strip()
    lowered = original.lower()
    if _any_in(lowered, ('has not been used in project', 'service_disabled')):
        return _disabled_api_advice(original, lowered)
    if _any_in(lowered, ('insufficient authentication scopes', 'access_token_scope_insufficient')):
        return _scope_advice(conn_id)
    if _any_in(lowered, ('api key not valid', 'api_key_invalid')):
        # a Google API key (Maps and other key-based servers): signing in again does nothing
        return localefmt.chu(
            'Google từ chối API key này: key gõ sai, đã bị xoá hoặc thuộc project khác. Copy lại '
            'key ở trang Credentials của Google Cloud rồi dán vào.',
            'Google turned this API key down: it is mistyped, deleted, or belongs to another '
            'project. Copy the key again from the Credentials page in Google Cloud and paste it.',
        )
    blocked = 'requests to this api' in lowered and 'are blocked' in lowered
    if blocked or 'api_key_service_blocked' in lowered:
        return localefmt.chu(
            'API key này đã bị giới hạn mà chưa cho phép API cần dùng. Vào Credentials, bấm vào key '
            '> API restrictions, thêm đúng API của dịch vụ này rồi Save.',
            'This API key is restricted and does not allow the API this service needs. In '
            "Credentials open the key > API restrictions, add this service's API and Save.",
        )
    expired_markers = (
        'missing required authentication credential',
        'unauthenticated',
        'invalid_grant',
        'invalid_token',
    )
    if _any_in(lowered, expired_markers):
        return 'Phiên đăng nhập hỏng hoặc hết hạn. Bấm Đăng nhập lại để lấy token mới.'
    # Checked after the scope branch, whose errors also carry PERMISSION_DENIED. For Google's MCP
    # servers this nearly always means the signed-in account is not enrolled in the preview (it is
    # per account) or the project lacks the separate MCP API.
    if _any_in(lowered, ('caller does not have permission', 'permission_denied')):
        return _DENIED_ADVICE
    return ''


def _friendly_tool_error(err, conn_id=''):
    """For the Test button: the diagnosis when recognised, else the historic sentence plus the
    raw error (a test canary watches it)."""
    diagnosis = chan_doan_loi(err, conn_id)
    if diagnosis:
        return diagnosis
    lead = localefmt.chu(
        'Key chưa đúng hoặc chưa đủ quyền: ', 'The key is wrong or lacks permission: '
    )
    return lead + (err or '').strip()[:200]


def _check_result(ok, error='', tools=0, label='', **extra) -> dict:
    result = {'ok': ok, 'label': label, 'tools': tools}
    result.update(extra)
    result['error'] = error
    return result


def _scope_check_error(conn_id) -> str:
    """'' or the Test error for an OAuth token missing scopes. Checked before dialling, because the
    validate tool touches only a corner of the service and would pass anyway."""
    try:
        import oauth_mcp as oauth

        report = oauth.scope_report(conn_id)
        if not report.get('missing'):
            return ''
        names = ', '.join(oauth.short_scopes(report['missing']))
        return localefmt.chu(
            f'Đăng nhập rồi nhưng token thiếu quyền: {names}. '
            'Bấm Đăng nhập lại và tick đủ mọi ô quyền.' + REVOKE_HINT,
            f'Signed in, but the token is missing permissions: {names}. Press Sign in again and '
            'tick every permission box. If Google shows no permission boxes when you sign in '
            'again, that is normal: permissions already granted are passed straight through. To '
            'tick them again from scratch, remove Naota at https://myaccount.google.com/permissions '
            'and then Connect again.',
        )
    except Exception as exc:
        print(f'[hub scope] {exc}', file=sys.stderr)
        return ''


_PACKAGE_FAULT_MARKERS = ('ModuleNotFoundError', 'ImportError', 'Traceback', 'No module named')


def _dial_error_text(exc) -> str:
    # Keep the END of the message: a Python traceback puts the cause on its last line.
    detail = str(exc)
    if len(detail) > 400:
        detail = '...' + detail[-400:]
    # a package that crashes on its own dependencies is not the user's key
    if _any_in(detail, _PACKAGE_FAULT_MARKERS):
        advice = localefmt.chu(
            'Gói MCP này hỏng phụ thuộc - lỗi nằm ở gói, KHÔNG phải key của bạn. Cần ghim phiên '
            "bản thư viện trong lệnh chạy (vd uvx --with 'mcp<2' ...).",
            'This MCP package has a broken dependency - the fault is in the package, NOT your key. '
            "Pin the library version in the run command (e.g. uvx --with 'mcp<2' ...).",
        )
    else:
        advice = localefmt.chu(
            'Kiểm tra lại key/URL hoặc thử lại.', 'Check the key/URL again or try again.'
        )
    shown = ': ' + detail if detail else ''
    lead = localefmt.chu('Không kết nối được (', 'Could not connect (')
    return f'{lead}{type(exc).__name__}{shown}). {advice}'


def _declared_tool_count(conn) -> int:
    meta = (conn.get('connector') or {}).get('tool_meta') or {}
    return sum(len(meta.get(kind) or []) for kind in ('read', 'write', 'danger'))


async def validate_connection(conn_id) -> dict:
    """Try a connection: count its tools and, when the catalog declares a validate tool, read the
    shop or account name. Returns {ok, label, tools, error}."""
    conn = next(
        (item for item in mcp_store.resolved(enabled_only=False) if item['id'] == conn_id), None
    )
    if not conn:
        missing = localefmt.chu('Không tìm thấy kết nối', 'Connection not found')
        return _check_result(False, missing)
    # A virtual connector (no URL, no command, not internal) is served by a plugin: nothing to
    # dial, so it is valid and counted from tool_meta. Internal connectors do have code to call
    # and are dialled for real, or the Test button would lie.
    if not mcp_client.co_server_de_dial(conn):
        return _check_result(True, tools=_declared_tool_count(conn))
    if conn.get('auth') == 'oauth':
        scope_error = _scope_check_error(conn_id)
        if scope_error:
            return _check_result(False, scope_error)
    spec = mcp_client._conn_spec(conn)
    try:
        spec['headers'].update(await mcp_client._oauth_headers(conn))
        # the Test button goes all the way to the server
        tools = await mcp_client.pool.list_tools(spec, fresh=True)
    except Exception as exc:
        if conn.get('connector_id') in ('composio', 'zalo'):
            import connect_health as health

            kind, message = health.classify_error(f'{type(exc).__name__}: {exc}', conn)
            if kind == 'auth':
                # a signed-out personal Zalo needs a new QR scan, not a key or URL check
                return _check_result(False, health.shown(message))
        return _check_result(False, _dial_error_text(exc))
    check = (conn.get('connector') or {}).get('validate')
    offered = {
        str(item.get('name')) for item in tools or [] if isinstance(item, dict) and item.get('name')
    }
    if check and check.get('tool') and offered and check['tool'] not in offered:
        # The server renamed or dropped the checking tool. Calling it would blame a good key and
        # the Connect flow would delete the connection, so connect and log it for the catalog.
        who = conn.get('label') or conn_id
        print(
            f"[hub validate] {who}: tool {check['tool']} is not listed, check skipped",
            file=sys.stderr,
        )
        check = None
    label = ''
    if check and check.get('tool'):
        answer = await mcp_client.pool.call_tool(spec, check['tool'], check.get('args') or {})
        if str(answer).startswith('ERROR:'):
            # stage 'validate': the server answered and the real call refused the key
            refusal = _friendly_tool_error(str(answer)[7:], conn_id)
            return _check_result(False, refusal, tools=len(tools), stage='validate')
        label = _extract_label(str(answer), check.get('label_paths'))
    return _check_result(True, tools=len(tools), label=label)
