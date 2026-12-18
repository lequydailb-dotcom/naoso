"""Team turns and background jobs work on Ollama Local with no API key.

    python tests/run.py ollama_local_team_engine

The bug: `aux_engine.api_key_for("ollama-local")` handed back the saved key, which
is blank for an ordinary Ollama at home. `_ApiAuxEngine.is_available()` took that
as "no key", so a Team job died with "engine ollama-local is not ready" while the
very same model answered fine in a one-to-one chat (that path already used the
stand-in key "local"). Background jobs use the same engine class, and their
`query` replied "No API key for ollama-local".

Locked down here, without Ollama and without network:
  1. api_key_for: endpoint set and no key -> "local"; a saved key takes priority; no endpoint -> "" (still not ready)
  2. the text-only Team engine on Ollama Local is available, and its turn reaches Ollama with the stand-in key
  3. the Team engine with tools (team_engine.build_tools) and a background engine are available as well
  4. with no endpoint the Team engine is still refused, with a clear reason"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
from unittest.mock import patch

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-ollama-team-'))

import aux_engine  # noqa: E402
import engine  # noqa: E402
import team_engine  # noqa: E402

failures = []


def check(label, passed, note=''):
    detail = f'  {str(note)[:400]}' if note and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failures.append(label)


LOCAL_ENDPOINT = 'http://127.0.0.1:11434'
ENDPOINT_ONLY = {'model': {'ollama_local_endpoint': LOCAL_ENDPOINT}}
ENDPOINT_AND_KEY = {
    'model': {'ollama_local_endpoint': LOCAL_ENDPOINT, 'ollama_local_key': 'proxy-secret'}
}
NO_ENDPOINT = {'model': {}}
OLLAMA_SPEC = {'provider': 'ollama-local', 'model': 'qwen2.5-coder:14b'}


class SandboxedBase:
    """The sandboxed Claude engine a Team turn builds before swapping engines; only
    the attributes team_engine reads."""

    system_prompt = 'Bạn là trợ lý nhóm.'
    allowed_tools = ['naota_nothing']
    cwd = tempfile.mkdtemp(prefix='naota-ollama-team-cwd-')
    naota_vault = None
    naota_mode = 'suggest'
    tag = 'team-test'


def settings_are(settings):
    return patch.object(aux_engine.cfgmod, 'read_settings', return_value=settings)


# ---- 1. The key ----
check(
    '1. endpoint set, no key -> placeholder',
    aux_engine.api_key_for('ollama-local', ENDPOINT_ONLY) == 'local',
)
check(
    '1. a saved key wins',
    aux_engine.api_key_for('ollama-local', ENDPOINT_AND_KEY) == 'proxy-secret',
)
check('1. no endpoint -> no key', aux_engine.api_key_for('ollama-local', NO_ENDPOINT) == '')

# ---- 2. A Team turn without tools ----
ollama_call = {}


async def fake_ollama_stream(api_key, model, messages, reasoning='off'):
    ollama_call['key'], ollama_call['model'] = api_key, model
    yield {'type': 'text', 'content': 'Xong.'}


async def run_query(team):
    return [event async for event in team.query('Tóm tắt việc hôm nay.')]


with settings_are(ENDPOINT_ONLY), patch.object(engine, 'ollama_local_stream', fake_ollama_stream):
    try:
        team = team_engine.build(OLLAMA_SPEC, SandboxedBase(), 'team-test', ENDPOINT_ONLY)
    except team_engine.TeamEngineUnavailable as refused:
        team = None
        check('2. the Team engine builds', False, refused.reason)
    if team is not None:
        check('2. the Team engine is available', team.is_available())
        events = asyncio.run(run_query(team))
        check(
            "2. no 'no API key' error",
            not any(event.get('type') == 'error' for event in events),
            events,
        )
        check(
            '2. the turn answers',
            any(
                event.get('type') == 'final' and event.get('content') == 'Xong.' for event in events
            ),
            events,
        )
        check(
            '2. Ollama got the placeholder key and the chosen model',
            ollama_call.get('key') == 'local' and ollama_call.get('model') == 'qwen2.5-coder:14b',
            ollama_call,
        )

# ---- 3. A Team turn with tools, and a background engine ----
with settings_are(ENDPOINT_ONLY):
    try:
        tool_team = team_engine.build_tools(
            OLLAMA_SPEC, SandboxedBase(), 'team-test', ENDPOINT_ONLY, mode='auto'
        )
        check('3. the Team engine with tools is available', tool_team.is_available())
    except team_engine.TeamEngineUnavailable as refused:
        check('3. the Team engine with tools builds', False, refused.reason)
    background = aux_engine._build_api(OLLAMA_SPEC, SandboxedBase(), 'auto', 'reminder:test')
    check('3. a background engine on Ollama Local is available', background.is_available())

# ---- 4. No endpoint: refused, and the reason says why ----
with settings_are(NO_ENDPOINT):
    try:
        team_engine.build(OLLAMA_SPEC, SandboxedBase(), 'team-test', NO_ENDPOINT)
        check('4. no endpoint is refused', False)
    except team_engine.TeamEngineUnavailable as refused:
        check(
            '4. no endpoint is refused with the Models page hint',
            'Ollama' in refused.reason,
            refused.reason,
        )

if failures:
    raise SystemExit(f'{len(failures)} check(s) failed: {failures}')
print('all ok')
