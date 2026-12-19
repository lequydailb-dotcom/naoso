"""`naota_code`: a short Python script that calls connection tools and hands back only what it prints.

Background: Cloudflare's "Code Mode" showed that letting a model write a few lines against an API
costs far fewer tokens than calling tools one at a time, since the in-between results never enter
the conversation. Naota already keeps tool definitions behind the tool search and turns big results
into views with a ref (naota_query). The missing piece was CHAINING in one step: fetch orders, look
up each customer, join with ad spend, and return just the final figures. That is this tool.

Rules enforced in code, not left to the prompt:
  - Reads, plus one kind of write. The script reaches connection tools only through
    `call(tool, args)`. Each call must pass `tool_result_tools.is_plain_read` (the strict read test
    naota_query uses for reads it repeats on its own), or be a write through a custom API
    connection's `api_request` (`is_gateway_write`). Such a write is refused in a gated Team step,
    capped per run (`max_writes`) and per connection over 10 minutes (`writes_per_window`), and
    named in the reply. Every call still takes the tool's normal guarded route: the connection's
    permission level (writing needs Full access), the loop's mode, the rate limit and the audit.
  - Isolated. The script runs in its own Python process with an empty environment (no keys), a
    temporary working folder, CPU, memory, file-size and process limits, and an audit hook that
    blocks files, sockets, subprocesses and any module outside a short allowlist. The server
    process never executes the script's code itself.
  - Bounded. Caps on calls per run, on each call's result size, on wall-clock time, on concurrent
    runs, and on the answer's size (a long answer is stored whole and shown as a view with a ref).
  - Never worse than before. Disabled, busy or broken, it answers with one line asking the model
    to call the tools directly and, if writes already went out, lists them so none is repeated
    blindly.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import dataclasses
import json
import os
import shutil
import sys
import tempfile
import time

import winproc

TOOL = 'naota_code'
# find_skills() inside a script: reads the brain's skill index, no connection route involved.
SKILL_SEARCH = 'naota_find_skills'
ANSWER_CHARS = 7_000  # longer answers are stored and shown as a view
CALL_RESULT_MAX = 3_000_000  # one tool result passed into the script
_PRINTED_CHARS_MAX = 400_000  # everything the child may print
_PROTOCOL_LINE_MAX = 8_000_000  # one protocol line read from the child
_SOURCE_CHARS_MAX = 20_000
_CONCURRENT_RUNS_MAX = 2
_WRITE_WINDOW_S = 600
_GATEWAY_TOOL = 'api_request'

# Limits that an environment variable may override: name -> (default, lowest, highest).
_TUNABLE = {
    'NAOTA_CODE_MODE_MAX_CALLS': (40, 1, 500),
    'NAOTA_CODE_MODE_MAX_WALL_S': (120, 5, 1800),
    'NAOTA_CODE_MODE_CPU_S': (30, 1, 600),
    'NAOTA_CODE_MODE_MEM_MB': (1024, 128, 8192),
    # Gateway writes in one script run, and from scripts per connection per _WRITE_WINDOW_S.
    'NAOTA_CODE_MODE_MAX_WRITES': (10, 0, 200),
    'NAOTA_CODE_MODE_WRITES_PER_10MIN': (30, 0, 1000),
}

DESCRIPTION = ''.join(
    (
        'Run a short Python script that READS from connected sources (and may write through a ',
        'custom API connection) and returns only what it prints. Inside, `call(tool, args)` calls a ',
        'connection tool by its exact name (from the tool search) and returns the parsed JSON (or ',
        'text); a failed call raises ToolError. Use it to CHAIN reads: page through a period, look ',
        'up details for each item, join two sources, then compute and print just the answer, so the ',
        'raw data never enters this conversation. find_skills(query, limit=5) returns the skills ',
        'that fit a job, each with its whole description (load one afterwards with ',
        'naota_use_skill). For one call or SQL over one stored result, naota_query is simpler. ',
        "Writes are refused, except POST/PUT/PATCH/DELETE through a custom API connection's ",
        'api_request when that connection has Full access (at most 10 per run by default). json, ',
        'math, re, datetime, statistics and collections are ready; also importable: itertools, ',
        'functools, decimal, fractions, heapq, bisect, operator, string, textwrap, unicodedata. No ',
        "files, no network, no subprocess. Limits: 40 calls, 120 s. print() only what the owner's ",
        'answer needs.',
    )
)

_CODE_FIELD = {
    'type': 'string',
    'description': ('Python 3 source. Use call(tool, args) for data and print() for the result.'),
}
SCHEMA = dict(type='object', properties={'code': _CODE_FIELD}, required=['code'])

ALLOWED_MODULES = tuple(
    'json math cmath statistics datetime time calendar zoneinfo re collections itertools '
    'functools decimal fractions heapq bisect operator string textwrap unicodedata random copy '
    'pprint dataclasses typing enum numbers base64 hashlib urllib.parse'.split()
)

# Source of the child process, started as `python -I -S -c CHILD`. It reads one JSON line (the
# code and its limits) from stdin, then talks in JSON lines: it sends {"op": "call", "tool",
# "args"} and gets {"ok", "text"} back, and it ends with {"op": "done", "output", "error", "calls"}.
CHILD = r'''
import builtins
import contextlib
import io
import json
import linecache
import sys
import traceback

_setup = json.loads(sys.stdin.buffer.readline())


def _apply_os_limits():
    try:
        import resource
    except ImportError:
        return  # Windows has no resource module; the audit hook still guards there
    caps = (
        (resource.RLIMIT_CPU, _setup["cpu_s"]),
        (resource.RLIMIT_AS, _setup["mem_mb"] * 1024 * 1024),
        (resource.RLIMIT_FSIZE, 0),
        (resource.RLIMIT_NPROC, 0),
        (resource.RLIMIT_CORE, 0),
    )
    for kind, value in caps:
        with contextlib.suppress(ValueError, OSError):
            resource.setrlimit(kind, (value, value))


def _warm_caches(modules):
    # Load the allowed modules (and a few time zones) now: once the audit hook is on, reading
    # their files from disk is refused.
    for module_name in modules:
        with contextlib.suppress(Exception):
            __import__(module_name)
    with contextlib.suppress(Exception):
        import zoneinfo

        for zone in ("UTC", "Asia/Ho_Chi_Minh", "Asia/Bangkok", "Asia/Singapore"):
            zoneinfo.ZoneInfo(zone)


_apply_os_limits()
_permitted = tuple(_setup["modules"])
_warm_caches(_permitted)
_from_host, _to_host = sys.stdin.buffer, sys.stdout.buffer
_printed = io.StringIO()
_print_cap = _setup["output_max"]
_DENIED_EVENTS = tuple(
    "open os. socket. subprocess. shutil. ctypes. _posixsubprocess pty. fcntl. mmap. sqlite3. "
    "urllib.Request http. ftplib. smtplib. glob. webbrowser. tempfile. resource. signal. "
    "builtins.input cpython.run_ sys.monitoring pdb".split()
)
_NOT_AVAILABLE = "module '%s' is not available in naota_code"


def _is_permitted(name, allowed):
    return any(name == m or name.startswith(m + ".") for m in allowed)


# The lists are bound as defaults so a script cannot loosen the hook by editing these globals.
def _guard(event, args, _allowed=_permitted, _denied=_DENIED_EVENTS, _check=_is_permitted):
    if event != "import":
        if event.startswith(_denied):
            raise PermissionError("naota_code is read-only and isolated: '%s' is not allowed" % event)
        return
    wanted = str(args[0] or "")
    if not _check(wanted, _allowed):
        raise ImportError(_NOT_AVAILABLE % wanted)


sys.addaudithook(_guard)


def _make_gated_import(allowed, host_import, check):
    def gated_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level or not check(name, allowed):
            raise ImportError(_NOT_AVAILABLE % name)
        return host_import(name, globals, locals, fromlist, level)

    return gated_import


class ToolError(Exception):
    """A connection tool refused the call or failed; the message is the tool's own text."""


_call_count = [0]


def _ask_host(request):
    _to_host.write((json.dumps(request, default=str) + "\n").encode())
    _to_host.flush()
    answer_line = _from_host.readline()
    if not answer_line:
        raise ToolError("the host stopped answering")
    return json.loads(answer_line)


def call(tool, args=None, **kwargs):
    """Run one connection tool; the answer comes back as parsed JSON, or as text if it is not JSON."""
    given = {} if args is None else args
    if not isinstance(given, dict):
        raise ToolError("args must be a dict")
    merged_args = dict(given, **kwargs)
    _call_count[0] += 1
    allowed_calls = _setup["max_calls"]
    if _call_count[0] > allowed_calls:
        raise ToolError("call limit reached (%d calls per run)" % allowed_calls)
    answer = _ask_host({"op": "call", "tool": str(tool), "args": merged_args})
    if not answer.get("ok"):
        raise ToolError(answer.get("text") or "call failed")
    body = answer.get("text") or ""
    with contextlib.suppress(ValueError):
        return json.loads(body)
    return body


def find_skills(query, limit=5):
    """Best-fitting skills for a job: a list of {slug, name, group, description, score, coverage}."""
    return call("naota_find_skills", {"query": str(query), "limit": int(limit)})


def _print(*values, **options):
    for ignored in ("file", "flush"):
        options.pop(ignored, None)
    if _printed.tell() < _print_cap:
        builtins.print(*values, file=_printed, **options)


def _script_builtins():
    hidden = set(
        "open input breakpoint exit quit help compile exec eval __import__ __loader__ __spec__".split()
    )
    exposed = {name: getattr(builtins, name) for name in dir(builtins) if name not in hidden}
    exposed["__import__"] = _make_gated_import(_permitted, builtins.__import__, _is_permitted)
    exposed["print"] = _print
    return exposed


def _script_scope():
    scope = dict(
        __builtins__=_script_builtins(),
        __name__="__naota_code__",
        call=call,
        find_skills=find_skills,
        ToolError=ToolError,
    )
    # Ready without an import line, which models often forget.
    for ready in ("json", "math", "re", "datetime", "statistics", "collections"):
        if ready in sys.modules:
            scope[ready] = sys.modules[ready]
    return scope


def _short_traceback(exc):
    frames = traceback.format_exception(type(exc), exc, exc.__traceback__)
    kept = [part for part in frames if "<naota_code>" in part or not part.startswith("  File ")]
    return "".join(kept).strip().replace("Traceback (most recent call last):\n", "")


_source = _setup["code"]
linecache.cache["<naota_code>"] = (len(_source), None, _source.splitlines(True), "<naota_code>")
_failure = ""
try:
    exec(builtins.compile(_source, "<naota_code>", "exec"), _script_scope())
except BaseException as _exc:
    _failure = _short_traceback(_exc)
_output = _printed.getvalue()
if len(_output) > _print_cap:
    _output = _output[:_print_cap] + "\n[output cut at the limit]"
_final = {"op": "done", "output": _output, "error": _failure[-4000:], "calls": _call_count[0]}
_to_host.write((json.dumps(_final) + "\n").encode())
_to_host.flush()
'''

_running = 0

# Times of script writes, per connection id. Kept at module level on purpose: the cap spans runs,
# so a model cannot dodge it by starting one script after another.
_window: dict[str, collections.deque] = {}


# Settings --------------------------------------------------------------------------------------


def _mcp_setting(key: str, default):
    """One value from the `mcp` block of the settings, or `default` when it cannot be read."""
    try:
        import config

        return (config.read_settings().get('mcp') or {}).get(key, default)
    except Exception:  # noqa: BLE001 - unreadable settings behave like defaults
        return default


_FLAG_WORDS = {'0': False, 'false': False, 'off': False, 'no': False}
_FLAG_WORDS.update(dict.fromkeys(('1', 'true', 'on', 'yes'), True))


def enabled() -> bool:
    """`mcp.code_mode`: true (default) or false. NAOTA_CODE_MODE=0|1 takes precedence."""
    forced = _FLAG_WORDS.get((os.getenv('NAOTA_CODE_MODE') or '').strip().lower())
    if forced is not None:
        return forced
    return _mcp_setting('code_mode', True) is not False


def _clamped(value, low: int, high: int, fallback: int) -> int:
    with contextlib.suppress(TypeError, ValueError, OverflowError):
        return max(low, min(high, int(value)))
    return fallback


def _tunable(name: str) -> int:
    default, low, high = _TUNABLE[name]
    return _clamped(os.getenv(name, '') or default, low, high, default)


def max_writes() -> int:
    """Gateway writes allowed per run: NAOTA_CODE_MODE_MAX_WRITES, else `mcp.code_mode_max_writes`, else 10."""
    env_name = 'NAOTA_CODE_MODE_MAX_WRITES'
    if (os.getenv(env_name) or '').strip():
        return _tunable(env_name)
    default, low, high = _TUNABLE[env_name]
    configured = _mcp_setting('code_mode_max_writes', None)
    return default if configured is None else _clamped(configured, low, high, default)


def writes_per_window() -> int:
    """Gateway writes scripts may make on one connection per _WRITE_WINDOW_S (NAOTA_CODE_MODE_WRITES_PER_10MIN)."""
    return _tunable('NAOTA_CODE_MODE_WRITES_PER_10MIN')


# Writes ----------------------------------------------------------------------------------------


@dataclasses.dataclass
class _RunWrites:
    """What the writes of one run did, for the reply header and for an honest early stop."""

    done: list[str] = dataclasses.field(default_factory=list)  # sent and answered
    failed: list[str] = dataclasses.field(default_factory=list)  # refused or failed (ERROR result)
    in_flight: str = ''  # sent, still waiting for the answer
    writes: int = 0


def _conn_and_connector(entry: dict) -> tuple:
    """(connection dict, catalog connector) behind one route entry."""
    import mcp_catalog

    connection = entry.get('conn') or {}
    return connection, mcp_catalog.get(connection.get('connector_id')) or {}


def is_gateway_write(ent: dict, args: dict) -> bool:
    """A write through a custom API connection's api_request (whatever the catalog does not call a read)."""
    try:
        import mcp_catalog

        connector = _conn_and_connector(ent)[1]
        through_gateway = mcp_catalog.is_api_gateway(connector) and ent.get('tool') == _GATEWAY_TOOL
        return (
            bool(through_gateway) and mcp_catalog.classify(connector, _GATEWAY_TOOL, args) != 'read'
        )
    except Exception:  # noqa: BLE001 - if it cannot be shown to be one, it is not one
        return False


def _describe_write(call_args: dict) -> str:
    verb = str(call_args.get('method') or '').strip().upper() or '?'
    target = str(call_args.get('path') or '/').split('?', 1)[0].split('#', 1)[0].strip() or '/'
    return verb + ' ' + target[:80]


def _format_counts(counts) -> str:
    """'a x2, b' from {label: count}, in first-seen order."""
    return ', '.join(label if n <= 1 else f'{label} x{n}' for label, n in counts.items())


def _label_summary(labels) -> str:
    return _format_counts(collections.Counter(labels))


def _connection_id(entry: dict) -> str:
    return str((entry.get('conn') or {}).get('id') or '')


def _window_is_full(connection_id: str) -> bool:
    recent = _window.setdefault(connection_id, collections.deque())
    oldest_kept = time.time() - _WRITE_WINDOW_S
    while recent and recent[0] <= oldest_kept:
        recent.popleft()
    return len(recent) >= writes_per_window()


def _hub_would_allow(entry: dict, mode: str, call_args: dict) -> bool:
    """Would the hub's permission check (connection level, loop mode) let this write through?

    A write the hub refuses is never sent, so it must not eat the connection's 10-minute budget;
    otherwise the refused attempts of an `auto` loop would block the owner's own script writes on
    that connection. The call still goes to the hub, which refuses it and writes the audit row. A
    refusal by the hub's rate limit is not predicted here and still counts.
    """
    try:
        import mcp_catalog

        connection, connector = _conn_and_connector(entry)
        tool = entry.get('tool')
        verdict = mcp_catalog.allowed(connector, connection.get('perm'), mode, tool, call_args)
        return bool(verdict[0])
    except Exception:  # noqa: BLE001 - unknown: count it, as before
        return True


def _in_gated_team_step(mode: str) -> bool:
    with contextlib.suppress(Exception):
        import team_gate

        return mode == team_gate.HUB_MODE
    return False


def _write_blocker(entry: dict, mode: str, log: _RunWrites) -> str:
    """Why this gateway write may not run from a script, or "" when it may."""
    if _in_gated_team_step(mode):
        return (
            "a gated Team step needs the owner's approval for each write; call it directly "
            'outside the script so the approval can be asked'
        )
    per_run = max_writes()
    if log.writes >= per_run:
        return (
            f'write limit reached ({per_run} per run). Call it directly outside the script '
            'if it is really needed.'
        )
    if not _window_is_full(_connection_id(entry)):
        return ''
    return (
        f'write limit reached for this connection ({writes_per_window()} in 10 minutes). Wait, '
        'or call it directly outside the script.'
    )


# Replies ---------------------------------------------------------------------------------------


def _bare_environment() -> dict:
    """No keys, no tokens: just enough for a Python process to start."""
    minimal = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'PYTHONIOENCODING': 'utf-8'}
    system_root = os.environ.get('SYSTEMROOT')
    if os.name == 'nt' and system_root:
        minimal['SYSTEMROOT'] = system_root
    return minimal


def _err(message: str) -> str:
    return f'ERROR: {message}'


def _fallback(reason: str, log: _RunWrites | None = None) -> str:
    if log is None or not log.writes:
        return _err(
            f'{TOOL} did not run ({reason}). Call the tools yourself; nothing was read or changed.'
        )
    sent = _label_summary(log.done) or 'none'
    pieces = [f'{TOOL} stopped early ({reason}). Writes already sent: {sent}.']
    extras = (
        (log.failed, lambda: f'Refused or failed: {_label_summary(log.failed)}.'),
        (
            log.in_flight,
            lambda: f'Result unknown, check on the service before retrying: {log.in_flight}.',
        ),
    )
    pieces.extend(render() for present, render in extras if present)
    pieces.append('Do not repeat these writes blindly.')
    return _err(' '.join(pieces))


def _fit_answer(answer: str, scope: str) -> str:
    """A long answer is stored whole in the result store and shown as a view with a reference."""
    if len(answer) > ANSWER_CHARS:
        with contextlib.suppress(Exception):
            import tool_result_shaper
            import tool_result_store

            stored_ref = tool_result_store.put(answer, scope=scope, tool=TOOL, kind='text')
            if stored_ref:
                return tool_result_shaper.build_text_preview(answer, stored_ref, ANSWER_CHARS)
        answer = answer[:ANSWER_CHARS] + '\n[answer cut here: it was longer than the limit]'
    return answer


# One call from the script ----------------------------------------------------------------------


async def _skill_search(scope: str, call_args: dict) -> tuple:
    # Reads this brain's skill index (skill_finder): descriptions only, never a skill's body.
    if not scope:
        return (False, 'find_skills is not available here (no brain).')
    import skill_finder

    how_many = _clamped(call_args.get('limit') or 5, 1, 10, 5)
    query = str(call_args.get('query') or '')
    hits = await asyncio.to_thread(skill_finder.search, scope, query, how_many)
    encoded = json.dumps(hits, ensure_ascii=False)
    return True, encoded


def _admit_write(entry: dict, tool_name: str, call_args: dict, mode: str, log) -> tuple:
    """(refusal text, write label) for a call that is not a plain read."""
    if not is_gateway_write(entry, call_args):
        refusal = (
            f"'{tool_name}' is not a read {TOOL} may call: only connection tools that are clearly "
            "reads, and writes through a custom API connection's api_request. Call it directly "
            'outside the script if it is really needed.'
        )
        return refusal, ''
    if log is None:
        # The per-run cap lives in a run's log; a call without one would start fresh every time.
        return f'writes run only inside a {TOOL} script, which counts them.', ''
    blocker = _write_blocker(entry, mode, log)
    if blocker:
        return blocker, ''
    # Counted BEFORE the call: a write that never answers (timeout, crash) still happened as far
    # as the cap and the report are concerned.
    write_label = _describe_write(call_args)
    log.in_flight = write_label
    log.writes += 1
    counted = _hub_would_allow(entry, mode, call_args)
    if counted:
        _window.setdefault(_connection_id(entry), collections.deque()).append(time.time())
    return '', write_label


async def _dispatch(
    route: dict,
    name: str,
    args,
    scope: str = '',
    *,
    mode: str = '',
    state: _RunWrites | None = None,
) -> tuple:
    """Serve one `call()` from the script as (ok, text).

    Declared reads and capped gateway writes only, each through the tool's guarded route.
    """
    import mcp_client
    import tool_result_shaper
    import tool_result_tools

    tool_name = str(name or '').strip()
    call_args = args if isinstance(args, dict) else {}
    if tool_name == SKILL_SEARCH:
        return await _skill_search(scope, call_args)
    entry = route.get(tool_name)
    if tool_name == TOOL or not entry:
        return False, f"no tool named '{tool_name}'. Use the exact name from the tool search."
    write_label = ''
    if not tool_result_tools.is_plain_read(entry, call_args):
        refusal, write_label = _admit_write(entry, tool_name, call_args, mode, state)
        if refusal:
            return False, refusal
    with tool_result_shaper.raw_results():
        reply = str(await mcp_client.call_route({tool_name: entry}, tool_name, call_args))
    failed = reply.lstrip().startswith('ERROR:')
    if write_label:
        (state.failed if failed else state.done).append(write_label)
        state.in_flight = ''
    if failed:
        return False, reply.strip()[:2000]
    if len(reply) <= CALL_RESULT_MAX:
        return True, reply
    return False, (
        f"'{tool_name}' returned {len(reply)} characters, more than a script may take in one "
        f'call ({CALL_RESULT_MAX}). Ask for a shorter period, fewer fields or one page at a time.'
    )


# A whole run -----------------------------------------------------------------------------------


def _boot_message(source: str) -> dict:
    return dict(
        code=source,
        max_calls=_tunable('NAOTA_CODE_MODE_MAX_CALLS'),
        modules=list(ALLOWED_MODULES),
        output_max=_PRINTED_CHARS_MAX,
        cpu_s=_tunable('NAOTA_CODE_MODE_CPU_S'),
        mem_mb=_tunable('NAOTA_CODE_MODE_MEM_MB'),
    )


def _parsed_line(raw_line: bytes):
    with contextlib.suppress(ValueError):
        return json.loads(raw_line)
    return None


async def _send(child, message: dict) -> None:
    child.stdin.write((json.dumps(message) + '\n').encode())
    await child.stdin.drain()


async def _converse(child, boot: dict, serve) -> dict | None:
    """Feed the child its boot line, answer its calls, and return its final message (None if it quit)."""
    await _send(child, boot)
    while raw_line := await child.stdout.readline():
        message = _parsed_line(raw_line)
        if message is None:
            continue
        op = message.get('op')
        if op == 'done':
            return message
        if op == 'call':
            ok, text = await serve(message)
            await _send(child, {'ok': ok, 'text': text})
    return None


async def _stop(child) -> None:
    if child is None or child.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        child.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(child.wait(), timeout=5)


async def _why_no_answer(child) -> str:
    stderr_tail = ''
    with contextlib.suppress(Exception):
        raw = await asyncio.wait_for(child.stderr.read(), timeout=2)
        stderr_tail = raw.decode(errors='replace')[-600:].strip()
    reason = 'the script process ended without an answer'
    if stderr_tail:
        return f'{reason}: {stderr_tail}'
    killed = child.returncode is not None and child.returncode < 0
    return reason + ' (stopped by a CPU or memory limit)' if killed else reason


async def _final_reply(final: dict, used, log: _RunWrites, elapsed: float, scope: str) -> str:
    sections = (
        (True, f'{TOOL} ran in {elapsed:.1f}s, calls: {_format_counts(used) or "none"}.'),
        (log.done, f'writes: {_label_summary(log.done)}.'),
        (log.failed, f'writes refused or failed: {_label_summary(log.failed)}.'),
    )
    head = ' '.join(text for present, text in sections if present)
    printed = str(final.get('output') or '')
    failure = str(final.get('error') or '').strip()
    if failure:
        body = f'ERROR in the script:\n{failure}'
        if printed.strip():
            body += f'\n\nPrinted before the error:\n{printed}'
    elif printed.strip():
        body = printed
    else:
        return f'{head}\n\nThe script printed nothing. print() the values the answer needs.'
    shown = await asyncio.to_thread(_fit_answer, body, scope)
    return f'{head}\n\n{shown}'


def _source_problem(source: str) -> str:
    if not source.strip():
        return '`code` is empty. Write Python that uses call(tool, args) and print().'
    if len(source) > _SOURCE_CHARS_MAX:
        return f'`code` is longer than {_SOURCE_CHARS_MAX} characters; keep the script short.'
    return ''


def _why_not_now() -> str:
    if not enabled():
        return 'it is switched off on this install'
    if _running >= _CONCURRENT_RUNS_MAX:
        return f'{_running} scripts are already running'
    return ''


async def run(route: dict, code: str, scope: str = '', mode: str = '') -> str:
    """One script run from start to end. Always returns text for the calling model; never raises."""
    global _running
    source = str(code or '')
    problem = _source_problem(source)
    if problem:
        return _err(problem)
    blocked = _why_not_now()
    if blocked:
        return _fallback(blocked)
    wall = _tunable('NAOTA_CODE_MODE_MAX_WALL_S')
    boot = _boot_message(source)
    scratch_dir = await asyncio.to_thread(tempfile.mkdtemp, prefix='naota-code-')
    began = time.monotonic()
    log = _RunWrites()
    used = collections.Counter()

    async def serve(message: dict) -> tuple:
        tool_name = str(message.get('tool') or '')
        answer = await _dispatch(route, tool_name, message.get('args'), scope, mode=mode, state=log)
        used[tool_name] += 1
        return answer

    child = None
    _running += 1
    try:
        child = await asyncio.create_subprocess_exec(
            *(sys.executable, '-I', '-S', '-c', CHILD),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=scratch_dir,
            env=_bare_environment(),
            limit=_PROTOCOL_LINE_MAX,
            **winproc.kwargs_no_window(),
        )
        try:
            final = await asyncio.wait_for(_converse(child, boot, serve), timeout=wall)
        except asyncio.TimeoutError:
            return _fallback(f'the script was still running after {wall} seconds', log)
    except Exception as exc:  # noqa: BLE001 - whatever broke, the model can still call the tools
        return _fallback(f'{type(exc).__name__}: {str(exc)[:200]}', log)
    finally:
        _running -= 1
        await _stop(child)
        await asyncio.to_thread(shutil.rmtree, scratch_dir, ignore_errors=True)
    if final is None:
        return _fallback(await _why_no_answer(child), log)
    return await _final_reply(final, used, log, time.monotonic() - began, scope)


def build(route_ref: dict, scope: str, mode: str = '') -> tuple:
    """(tool spec, route entry) for one tool list.

    The hub fills `route_ref` once every route is final. `mode` is the hub's mode for this list:
    a gated Team step refuses writes from scripts.
    """
    scope_text, mode_text = str(scope or ''), str(mode or '')

    async def call_tool(args):
        given = args if isinstance(args, dict) else {}
        return await run(route_ref, given.get('code'), scope_text, mode_text)

    tool_spec = dict(
        fn=TOOL,
        server='naota',
        name=TOOL,
        namespace='naota',
        description=DESCRIPTION,
        schema=SCHEMA,
    )
    # Not a core tool: it sits behind the tool search, whose own description mentions it in one
    # line (mcp_hub.CODE_MODE_HINT).
    route_entry = dict(
        call=call_tool,
        source_type='builtin',
        source_id='naota',
        effect='read',
        required_mode='readonly',
        health='healthy',
    )
    return tool_spec, route_entry
