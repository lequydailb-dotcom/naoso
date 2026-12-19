"""Processes Naota starts do not inherit Naota's secrets (child_env, after Harness2's fix #37).

    python tests/run.py child_env     (no network, no engine installed)

1. The rules. Naota's own secrets never reach a child process. Other names that look like
   credentials are withheld from stdio MCP servers, but not from CLI engines, which may be running
   on a provider key the owner put in the environment on purpose.
2. Every launcher applies them: a real stdio MCP process, Grok, Codex, Antigravity and the Claude
   SDK options.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-childenv-'))
# Secrets a Docker install or Naota itself puts in the server environment, plus the owner's own
# provider keys.
os.environ.update(
    {
        'NAOTA_ADMIN_PASSWORD': 'admin-secret-1',
        'WATCHTOWER_TOKEN': 'watch-secret-2',
        'ELEVENLABS_API_KEY': 'eleven-secret-3',
        'NAOTA_WH_MASTER_KEY': 'webhook-secret-4',
        'GITHUB_TOKEN': 'gh-secret-5',
        'OPENAI_API_KEY': 'owner-openai-6',
        'XAI_API_KEY': 'owner-xai-7',
        'ANTHROPIC_API_KEY': 'owner-anthropic-8',
        'NAOTA_STATE_DIR_CHECK': 'kept',
    }
)

import child_env  # noqa: E402

failures = []


def wrapper_chain(fn):
    """fn, then whatever it wraps, then whatever that wraps, and so on."""
    while fn is not None:
        yield fn
        fn = getattr(fn, '__wrapped__', None)


def marked(fn, mark):
    return bool(getattr(fn, mark, False))


def check(name, cond, detail=''):
    print(('  ok   ' if cond else '  FAIL ') + name + ('' if cond else f'  [{detail}]'))
    if not cond:
        failures.append(name)


NAOTA_SECRETS = ('NAOTA_ADMIN_PASSWORD', 'WATCHTOWER_TOKEN', 'NAOTA_WH_MASTER_KEY')
PROVIDER_KEYS = ('OPENAI_API_KEY', 'XAI_API_KEY', 'ANTHROPIC_API_KEY')
# config.apply_tool_env deliberately puts the Settings > Voice key here so the engines' shell
# children (video-use) can use it.
SHARED_TOOL_KEY = 'ELEVENLABS_API_KEY'
PATH = os.environ.get('PATH')


def free_of_naota_secrets(env):
    return not any(env.get(name) for name in NAOTA_SECRETS)


# --- 1. the rules
own = child_env.is_own_secret
credential = child_env.is_credential
check('own secrets: the deploy and Naota names', all(own(name) for name in NAOTA_SECRETS))
check(
    'own secrets: any NAOTA_ name that reads like a credential',
    all(own(name) for name in ('NAOTA_PUSH_TOKEN', 'naota_token', 'NAOTA_SECURE_COOKIE')),
)
check(
    'own secrets: other NAOTA_ settings are not',
    not any(own(name) for name in ('NAOTA_STATE_DIR', 'NAOTA_PORT', 'NAOTA_ZALO_OA_OAUTH')),
)
check(
    'credentials: keys, tokens, passwords, cookies',
    all(
        credential(name)
        for name in (
            'GITHUB_TOKEN',
            'OPENAI_API_KEY',
            'STRIPE_SECRET',
            'DB_PASSWORD',
            'AWS_ACCESS_KEY_ID',
            'AWS_SECRET_ACCESS_KEY',
            'NODE_AUTH_TOKEN',
            'HF_TOKEN',
            'SESSION_COOKIE',
        )
    ),
)
check(
    'credentials: ordinary names are not',
    not any(
        credential(name)
        for name in (
            'PATH',
            'HOME',
            'PWD',
            'OLDPWD',
            'LANG',
            'TERM',
            'HTTPS_PROXY',
            'NO_PROXY',
            'SSH_AUTH_SOCK',
            'XAUTHORITY',
            'KEYCHAIN_PATH',
            'TZ',
            'GROK_HOME',
        )
    ),
)
engine_env = child_env.for_engine()
check(
    'engine env: no own secret, provider keys and PATH kept',
    free_of_naota_secrets(engine_env)
    and all(engine_env.get(name) for name in PROVIDER_KEYS)
    and engine_env.get('PATH') == PATH
    and engine_env.get('NAOTA_STATE_DIR_CHECK') == 'kept',
)
check(
    'engine env: the ElevenLabs key Naota shares with tools still reaches the engines',
    not own(SHARED_TOOL_KEY) and engine_env.get(SHARED_TOOL_KEY) == 'eleven-secret-3',
)
mcp_env = child_env.for_mcp()
check(
    'mcp env: no credential at all, the rest kept',
    not any(credential(name) for name in mcp_env)
    and mcp_env.get('PATH') == PATH
    and mcp_env.get('NAOTA_STATE_DIR_CHECK') == 'kept',
)
check(
    'for_engine/for_mcp take a given base and never change it',
    child_env.for_mcp({'A_TOKEN': 'x', 'B': 'y'}) == {'B': 'y'}
    and os.environ.get('GITHUB_TOKEN') == 'gh-secret-5',
)
check(
    'withheld names: credentials the connection does not set, own secrets left out',
    child_env.withheld_from_mcp(
        {'GITHUB_TOKEN': 'a', 'NAOTA_ADMIN_PASSWORD': 'b', 'MY_API_KEY': 'c', 'PATH': '/bin'},
        given={'MY_API_KEY': 'mine'},
    )
    == ['GITHUB_TOKEN'],
)
blanks = child_env.blanked()
check(
    'blanked: each own secret as an empty string, nothing else',
    blanks == {name: '' for name in os.environ if own(name)} and set(NAOTA_SECRETS) <= set(blanks),
)

# --- 2. a real stdio MCP process
import mcp_client  # noqa: E402

ENV_DUMP = Path(tempfile.mkdtemp(prefix='naota-childenv-dump-')) / 'env.json'
DUMP_AND_WAIT = "import json, os, sys, time; json.dump(dict(os.environ), open(sys.argv[1], 'w')); time.sleep(60)"


async def environment_seen_by_mcp():
    session = mcp_client.McpStdioSession(
        sys.executable,
        ['-c', DUMP_AND_WAIT, str(ENV_DUMP)],
        env={'MY_API_KEY': 'configured-for-this-connection'},
        label='envtest',
    )
    await session.start()
    try:
        for _ in range(100):
            if ENV_DUMP.is_file() and ENV_DUMP.stat().st_size:
                break
            await asyncio.sleep(0.05)
        time.sleep(0.05)
        return json.loads(ENV_DUMP.read_text(encoding='utf-8'))
    finally:
        await session.close()


mcp_seen = asyncio.run(environment_seen_by_mcp())
check(
    'stdio MCP: no Naota secret reaches the server',
    free_of_naota_secrets(mcp_seen),
    sorted(name for name in NAOTA_SECRETS if name in mcp_seen),
)
check(
    "stdio MCP: no other credential from the server's environment either",
    'GITHUB_TOKEN' not in mcp_seen
    and SHARED_TOOL_KEY not in mcp_seen
    and not any(name in mcp_seen for name in PROVIDER_KEYS),
)
check(
    'stdio MCP: a key the connection sets itself still arrives',
    mcp_seen.get('MY_API_KEY') == 'configured-for-this-connection',
)
check(
    'stdio MCP: the rest of the environment is kept',
    mcp_seen.get('PATH') == PATH and mcp_seen.get('NAOTA_STATE_DIR_CHECK') == 'kept',
)

# --- 3. CLI engines
import grok_cli  # noqa: E402
import claude_cli  # noqa: E402
import antigravity_cli  # noqa: E402

grok_env = grok_cli._grok_env()
check(
    'Grok: no Naota secret, its own key and settings kept',
    free_of_naota_secrets(grok_env)
    and grok_env.get('XAI_API_KEY') == 'owner-xai-7'
    and grok_env.get('GROK_DISABLE_AUTOUPDATER') == '1',
)
check(
    "Grok: an extra account's folder still set",
    grok_cli._grok_env('/tmp/g').get('GROK_HOME') == '/tmp/g',
)
codex_env = claude_cli.codex_env()
check(
    "Codex: no Naota secret, the owner's OpenAI key kept",
    free_of_naota_secrets(codex_env) and codex_env.get('OPENAI_API_KEY') == 'owner-openai-6',
)
check(
    "Codex: an extra account's folder still set",
    claude_cli.codex_env('/tmp/c').get('CODEX_HOME') == '/tmp/c',
)


class AgyEngineStub:
    tag = 'chat:childenv'
    agy_home = None


agy_env = antigravity_cli.AntigravityCLI.engine_env(AgyEngineStub())
check(
    'Antigravity: no Naota secret, the rest kept',
    isinstance(agy_env, dict) and free_of_naota_secrets(agy_env) and agy_env.get('PATH') == PATH,
)
AgyEngineStub.agy_home = '/tmp/agy-two'
second_agy_env = antigravity_cli.AntigravityCLI.engine_env(AgyEngineStub())
check(
    'Antigravity: an extra account still gets its HOME',
    second_agy_env.get('HOME') == '/tmp/agy-two' and free_of_naota_secrets(second_agy_env),
)

# The voice `agy` (a long-running agent) and the Models page re-check (a real `agy -p` turn) are
# started the same way.
import voice_brain  # noqa: E402

voice_spawn = {}


async def capture_exec(*argv, **kwargs):
    voice_spawn['env'] = kwargs.get('env')

    class StartedProcess:
        returncode = None

    return StartedProcess()


real_exec = voice_brain.asyncio.create_subprocess_exec
voice_brain.asyncio.create_subprocess_exec = capture_exec
try:
    asyncio.run(voice_brain.AntigravityVoiceBrain(cli_path='/bin/agy-fake')._ensure())
finally:
    voice_brain.asyncio.create_subprocess_exec = real_exec
voice_env = voice_spawn.get('env')
check(
    'Antigravity voice: no Naota secret, the rest kept',
    isinstance(voice_env, dict)
    and free_of_naota_secrets(voice_env)
    and voice_env.get('PATH') == PATH,
    sorted(name for name in NAOTA_SECRETS if (voice_env or {}).get(name)),
)

recheck_run = {}


def capture_run(argv, **kwargs):
    recheck_run['env'] = kwargs.get('env')
    return subprocess.CompletedProcess(argv, 0, 'ok', '')


real_agy_bits = (
    antigravity_cli.find_antigravity_cli,
    antigravity_cli.subprocess.run,
    antigravity_cli.co_co,
)
antigravity_cli.find_antigravity_cli = lambda: '/bin/agy-fake'
antigravity_cli.subprocess.run = capture_run
antigravity_cli.co_co = lambda flag: False
try:
    antigravity_cli.kiem_tra_nhanh(timeout=5)
finally:
    antigravity_cli.find_antigravity_cli, antigravity_cli.subprocess.run, antigravity_cli.co_co = (
        real_agy_bits
    )
recheck_env = recheck_run.get('env')
check(
    'Antigravity re-check turn: no Naota secret, the rest kept',
    isinstance(recheck_env, dict)
    and free_of_naota_secrets(recheck_env)
    and recheck_env.get('PATH') == PATH,
)

# --- 4. Claude SDK options: the SDK copies os.environ by itself, so the secrets are sent as blanks
# claude_sdk_engine.py is pinned byte for byte (test_claude_cho_viec_nen_0453.py), so the blanking
# wraps ClaudeSDK._options from outside (claude_env_scrub), installed by the single factory every
# Claude engine is made by.
import claude_env_scrub  # noqa: E402
from claude_sdk_engine import ClaudeSDK  # noqa: E402

engine = claude_cli.claude_engine(tag='chat')
check(
    'Claude SDK: the factory installs the scrub',
    getattr(ClaudeSDK._options, '__wrapped__', None) is not None
    and any(marked(fn, '_naota_env_scrub') for fn in wrapper_chain(ClaudeSDK._options)),
)
sdk_env = getattr(engine._options(), 'env', None) or {}
check(
    'Claude SDK: each Naota secret is overridden with an empty string',
    all(sdk_env.get(name) == '' for name in NAOTA_SECRETS),
    {name: sdk_env.get(name) for name in NAOTA_SECRETS},
)
check(
    'Claude SDK: the ElevenLabs key Naota shares with tools is not blanked',
    SHARED_TOOL_KEY not in sdk_env,
)
check(
    "Claude SDK: the owner's Anthropic key is not touched",
    'ANTHROPIC_API_KEY' not in sdk_env or sdk_env.get('ANTHROPIC_API_KEY') == 'owner-anthropic-8',
)
check(
    'Claude SDK: the merged child environment the SDK builds has no secret',
    free_of_naota_secrets({**os.environ, **sdk_env}),
)
check(
    'Claude SDK: installing twice wraps once',
    claude_env_scrub.install()
    and sum(marked(fn, '_naota_env_scrub') for fn in wrapper_chain(ClaudeSDK._options)) == 1,
)


class OptionsWithEnv:
    env = {'CLAUDE_CONFIG_DIR': '/tmp/acc-two'}


scrubbed = claude_env_scrub.add_to_options(OptionsWithEnv())
check(
    'Claude SDK: an override already there (an extra account) is kept next to the blanks',
    scrubbed.env.get('CLAUDE_CONFIG_DIR') == '/tmp/acc-two'
    and all(scrubbed.env.get(name) == '' for name in NAOTA_SECRETS),
)
check(
    'Claude SDK: options without env are left alone', claude_env_scrub.add_to_options(None) is None
)

if failures:
    raise SystemExit(f'\nFAIL - test_child_env: {len(failures)}')
print('\nOK - test_child_env')
