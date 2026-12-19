"""Switching assistant while a turn is still running must not freeze the dashboard.

Run with: python tests/run.py doi_tro_ly

Seen in practice: an assistant on Gemini through Antigravity CLI was mid-answer, the owner clicked
another assistant, and the screen stayed put for a long while. The Team page switches assistant
with three chained requests (/sessions?channel=..., /sessions/new, /sessions/{id}), so whenever the
server event loop is blocked all three wait in line. This test pins the four places that used to
block the loop:

1. aux_engine.availability ran `agy models` directly (up to 80 seconds) from the async code of
   background work (post-chat learning, Kanban, reminders, loops).
2. The three session routes were `async def` doing synchronous sqlite on the loop.
3. The hub's MCP discovery (decrypting the connection store, reading every SKILL.md, loading
   plugins) ran synchronously on the loop, and each agy turn is a new process that calls the hub.
4. The agy engine read all of stdout before touching stderr, so a full stderr pipe hung the turn.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import inspect
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-doitroly-'))

import antigravity_cli  # noqa: E402
import aux_engine  # noqa: E402

failed_checks = []


def check(label, passed):
    print(('  OK   ' if passed else '  FAIL ') + label)
    if not passed:
        failed_checks.append(label)


def is_plain_def(module, name):
    return not inspect.iscoroutinefunction(getattr(module, name))


# Part 1: availability never takes the blocking path.
PATCHED_NAMES = ('find_antigravity_cli', 'auth_status', 'auth_status_nen')
saved_functions = {name: getattr(antigravity_cli, name) for name in PATCHED_NAMES}
blocking_calls = []


def blocking_auth_status(*args, **kwargs):
    blocking_calls.append(1)
    return {'connected': True}


def antigravity_available():
    return aux_engine.availability({'provider': aux_engine.ANTIGRAVITY}, {})


try:
    antigravity_cli.find_antigravity_cli = lambda: '/usr/bin/agy'
    antigravity_cli.auth_status = blocking_auth_status

    antigravity_cli.auth_status_nen = lambda: {'connected': True}
    usable, _ = antigravity_available()
    check('signed in according to the cache, so it is available', usable)
    check('CANARY: the loop-blocking auth_status() is never called', not blocking_calls)

    antigravity_cli.auth_status_nen = lambda: {'connected': False, 'error': '', 'dang_kiem': True}
    usable, _ = antigravity_available()
    check('just started and the cache is still checking: let it run', usable)

    antigravity_cli.auth_status_nen = lambda: {'connected': False, 'error': 'chưa đăng nhập'}
    usable, reason = antigravity_available()
    check(
        'truly signed out is still reported as unavailable',
        not usable and 'chưa đăng nhập' in reason,
    )
finally:
    for name, original in saved_functions.items():
        setattr(antigravity_cli, name, original)

# Part 2: session routes run in the threadpool.
import main  # noqa: E402

for route in ('sessions_list', 'sessions_new', 'sessions_get'):
    check(
        f'{route} is a plain def (FastAPI puts it in the threadpool, the loop stays free)',
        is_plain_def(main, route),
    )
# The assistant Settings tab said "Không tải được trợ lý này" while a chat turn ran, because the
# four routes it needs queued on the loop for more than 12 seconds.
for route in ('list_agents', 'agent_get', 'list_skills', 'settings_get'):
    check(
        f'{route} is a plain def (the assistant Settings tab does not wait on the loop)',
        is_plain_def(main, route),
    )

studio_js = (ROOT / 'dashboard' / 'studio.js').read_text(encoding='utf-8')
check(
    'the assistant editor retries once when the first load times out, before showing an error',
    "if (full && !full.error && typeof full.prompt !== 'string') full = await requestJson(url);"
    in studio_js,
)
edit_agent_start = studio_js.split('async function editAgent', 1)[1][:1500]
check(
    'and it says Loading instead of leaving the panel blank',
    'host.innerHTML = loadingHtml();' in edit_agent_start
    and 'const loadingHtml = () => `<div class="empty pg-loading">${escHtml(t(\'common.loading\'))}</div>`;'
    in studio_js,
)

voice_options_src = inspect.getsource(main.voice_options)
check(
    '/voice/options asks `agy models` on a worker thread',
    'asyncio.to_thread(_agy_models, model_cfg)' in voice_options_src
    and 'antigravity_cli.list_models' in inspect.getsource(main._agy_models),
)

# Part 3: the synchronous parts of MCP discovery moved to worker threads.
import mcp_hub  # noqa: E402

# The probing happens in `_discover_all_cached`; `discover_all` only adds one turn's tools.
discovery_src = inspect.getsource(mcp_hub._discover_all_cached)
check(
    'the connection store is decrypted on a worker thread',
    'asyncio.to_thread(mcp_store.resolved' in discovery_src,
)
check(
    'builtin tools (reading every SKILL.md) are built on a worker thread',
    '_builtin_tools, mode' in discovery_src
    and 'asyncio.to_thread(\n        _builtin_tools' in discovery_src,
)
check(
    'plugins are loaded on a worker thread',
    'asyncio.to_thread(plugins_host.plugin_tools' in discovery_src,
)

# Part 4: agy reads stderr alongside stdout.
if hasattr(antigravity_cli, 'AntigravityCLI'):
    turn_src = inspect.getsource(antigravity_cli.AntigravityCLI._mot_luot)
else:
    turn_src = inspect.getsource(antigravity_cli)
check(
    'stderr has its own reader thread and does not wait for stdout to close',
    'iter(proc.stderr.readline' in turn_src and 'proc.stderr.read()' not in turn_src,
)

if failed_checks:
    raise SystemExit(f'\nFAIL - test_doi_tro_ly_khong_dung_hinh: {len(failed_checks)} lỗi')
print('\nOK - test_doi_tro_ly_khong_dung_hinh: tất cả pass')
