"""When Codex loses its WebSocket, no red error appears and the next turn goes straight to HTTPS.

    python tests/run.py codex_ket_noi_lai      (offline)

On the VPS every ChatGPT chat turn showed four or five bubbles in a row reading "Codex:
Reconnecting... 2/5 (stream disconnected before completion: websocket closed by server before
response.completed)". Two separate faults were behind it:

  1. Those lines are Codex retrying by itself (after five tries it moves to HTTPS) and the turn
     is still fine, but `codex exec --json` prints them as `error` events and Naota showed each
     one as an error bubble.
  2. Each turn starts a new `codex exec`, which has forgotten the earlier fallback, so every
     turn spent five WebSocket attempts first. There is no switch to turn that off (the
     features.responses_websockets flag is gone and the built-in `openai` provider cannot be
     overridden), so Naota declares its own provider for the same ChatGPT address with
     supports_websockets=false.

A stand-in Codex CLI below prints that exact JSONL shape so both faults can be checked.
"""

import _paths  # noqa: F401
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

SCRATCH = Path(tempfile.mkdtemp(prefix='naota-codexws-'))
CODEX_HOME = SCRATCH / 'codexhome'
os.environ['NAOTA_STATE_DIR'] = str(SCRATCH / 'state')
os.environ['CODEX_HOME'] = str(CODEX_HOME)
(SCRATCH / 'state').mkdir()
CODEX_HOME.mkdir()
os.environ.pop('NAOTA_CODEX_TRANSPORT', None)

import claude_cli  # noqa: E402
from claude_cli import CodexCLI  # noqa: E402

failures = []

BROKEN_WS_MARK = SCRATCH / 'state' / 'codex_ws_hong.json'
RECONNECTING = (
    'Reconnecting... 2/5 (stream disconnected before completion: websocket closed by '
    'server before response.completed)'
)
FALLBACK_NOTE = 'Falling back from WebSockets to HTTPS transport. x'
HTTP_PROVIDER = claude_cli.CODEX_HTTP_PROVIDER
PICKS_HTTP = f'model_provider="{HTTP_PROVIDER}"'
is_retry_notice = claude_cli.la_thong_bao_ket_noi_lai


def check(label, passed, shown=''):
    tail = f'  [{shown}]' if shown and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{tail}')
    if not passed:
        failures.append(label)


def fresh_argv():
    cli = CodexCLI(cwd=str(SCRATCH))
    cli.cli_path = 'codex'
    return cli._build_args()


def forces_http(argv=None):
    return PICKS_HTTP in (fresh_argv() if argv is None else argv)


def play(events, keep_unicode=True):
    """Run one CodexCLI turn whose child process prints `events` as JSONL."""
    prints = [
        f'print(json.dumps({json.dumps(event, ensure_ascii=not keep_unicode)}), flush=True)'
        for event in events
    ]
    source = 'import json\n' + '\n'.join(prints)
    cli = CodexCLI(cwd=str(SCRATCH))
    cli.cli_path = sys.executable
    cli._build_args = lambda: [sys.executable, '-c', source]

    async def collect():
        return [frame async for frame in cli.query('chào')]

    return asyncio.run(collect())


def write_codex_config(text):
    (CODEX_HOME / 'config.toml').write_text(text, encoding='utf-8')


def mark_ws_broken(seconds_ago):
    BROKEN_WS_MARK.write_text(json.dumps({'ts': time.time() - seconds_ago}), encoding='utf-8')


# Which lines count as a retry notice.
check('a "Reconnecting n/5" line is a retry notice', is_retry_notice(RECONNECTING))
check('the HTTPS fallback line is a retry notice', is_retry_notice(FALLBACK_NOTE))
check(
    'a real error, or nothing, is not swallowed',
    not is_retry_notice('unexpected status 401 Unauthorized') and not is_retry_notice(''),
)
status_line = claude_cli.cau_ket_noi_lai(RECONNECTING)
check(
    'the Vietnamese status line carries the attempt count',
    status_line == 'Kết nối tới ChatGPT bị ngắt, Codex đang tự kết nối lại (lần 2/5)…',
    status_line,
)

# A healthy machine leaves Codex on its default WebSocket transport.
check('by default HTTPS is not forced', not forces_http())

# A turn with a broken WebSocket: no error frame, the answer still arrives, the fault is noted.
broken_ws_turn = [
    {'type': 'thread.started', 'thread_id': 't-ws'},
    {'type': 'error', 'message': RECONNECTING},
    {'type': 'error', 'message': RECONNECTING.replace('2/5', '5/5')},
    {'type': 'item.completed', 'item': {'id': 'i0', 'type': 'error', 'message': FALLBACK_NOTE}},
    {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Dạ xong.'}},
    {'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 2}},
]
frames = play(broken_ws_turn)
kinds = [frame.get('type') for frame in frames]
final = next((frame for frame in frames if frame.get('type') == 'final'), {})
check('not a single error frame', 'error' not in kinds, kinds)
check('the three retry lines become retry frames', kinds.count('retry') == 3, kinds)
check(
    'retry lines do not show up as tool steps',
    'item' not in kinds and 'tool_call' not in kinds,
    kinds,
)
check('the answer still comes through', final.get('content') == 'Dạ xong.')
check('the broken WebSocket is remembered on disk', BROKEN_WS_MARK.is_file())

# The next turn goes to HTTPS through the custom provider, set up the way it was tried for real.
argv = fresh_argv()
provider_prefix = f'model_providers.{HTTP_PROVIDER}.'
check('after the fault HTTPS is forced', forces_http(argv), argv)
check(
    'the custom provider turns WebSocket off and signs in with ChatGPT',
    f'{provider_prefix}supports_websockets=false' in argv
    and f'{provider_prefix}requires_openai_auth=true' in argv
    and f'{provider_prefix}base_url="https://chatgpt.com/backend-api/codex"' in argv,
)
check('the -c flags come before the exec subcommand', argv.index('exec') > argv.index(PICKS_HTTP))
check(
    "the built-in 'openai' provider is never overridden (Codex forbids it)",
    not any(item.startswith('model_providers.openai.') for item in argv),
)

# After four days the mark has expired and WebSocket gets another chance.
mark_ws_broken(4 * 86400)
check('an expired mark goes back to WebSocket', not forces_http())

# The environment switch beats the mark in both directions.
os.environ['NAOTA_CODEX_TRANSPORT'] = 'http'
check('NAOTA_CODEX_TRANSPORT=http always forces HTTPS', forces_http())
mark_ws_broken(0)
os.environ['NAOTA_CODEX_TRANSPORT'] = 'ws'
check('NAOTA_CODEX_TRANSPORT=ws does not force it even right after a fault', not forces_http())
del os.environ['NAOTA_CODEX_TRANSPORT']

# A provider the user picked in config.toml is left in charge.
write_codex_config('model_provider = "ollama"\n')
check('a custom model_provider in config.toml: HTTPS not forced', not forces_http())
write_codex_config('model_provider = "openai"\n')
check('config.toml set to openai: HTTPS is still forced after a fault', forces_http())

# A real failure must still show as an error.
failed_turn = [
    {'type': 'thread.started', 'thread_id': 't2'},
    {'type': 'turn.failed', 'error': {'message': 'unexpected status 401'}},
]
frames = play(failed_turn, keep_unicode=False)
check(
    'turn.failed is still reported as an error',
    any(frame.get('type') == 'error' and '401' in frame.get('content', '') for frame in frames),
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('TẤT CẢ OK')
