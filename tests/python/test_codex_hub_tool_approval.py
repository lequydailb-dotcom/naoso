"""Codex in a sandbox must be allowed to call Naota hub tools without asking anyone.

The bug: Naota never runs Codex interactively (`codex exec --ask-for-approval never`, and
`approvalPolicy: "never"` on the app-server). Once a sandbox is on (read-only for suggest jobs
and restricted workflow steps, workspace-write for auto jobs and gated Team steps), Codex wants
an approval for every MCP tool call. With nobody to approve, each hub call failed with "MCP
tool call requires approval, but approval policy is never", and background Codex jobs ran with
no data. Now the hub entry of the Codex profile has `default_tools_approval_mode = "approve"`;
the hub keeps enforcing X-Naota-Mode on its side.

Checked without any Codex binary:
  * the profile still parses, the key sits in the `naota` server table next to `url`, and the
    headers did not change;
  * codex_steer.profile_overrides gives the app-server the same key as a `-c` override;
  * plan_accounts.prepare writes a fresh copy with the key into an extra ChatGPT account
    folder, replacing an outdated copy;
  * the chat channel block warns the model off "fixing" a refusal in ~/.codex/config.toml.
When a real Codex is around (PATH or NAOTA_CODEX_BIN), `codex -p <name> mcp list` must still
load the profile.

    python tests/run.py codex_hub_tool_approval
"""

import _paths  # noqa: F401
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

SCRATCH = Path(tempfile.mkdtemp(prefix='naota-codex-approval-'))
os.environ['NAOTA_STATE_DIR'] = str(SCRATCH / 'state')
for home_variable in ('HOME', 'USERPROFILE'):
    os.environ[home_variable] = str(SCRATCH / 'home')
os.environ.pop('CODEX_HOME', None)
for folder in ('state', 'home'):
    (SCRATCH / folder).mkdir(parents=True, exist_ok=True)

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

import channel_context  # noqa: E402
import codex_steer  # noqa: E402
import mcp_hub  # noqa: E402
import plan_accounts  # noqa: E402

failures = []

APPROVAL_KEY = getattr(mcp_hub, 'CODEX_TOOLS_APPROVAL_KEY', 'default_tools_approval_mode')
APPROVAL_FLAG = f'mcp_servers.naota.{APPROVAL_KEY}="approve"'
CHATGPT = 'openai-oauth'
STALE_COPY = '[mcp_servers.naota]\nurl = "http://127.0.0.1:7777/hub/mcp"\n'


def check(label, passed, shown='') -> None:
    tail = f'  [{shown}]' if shown and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{tail}')
    if not passed:
        failures.append(label)


def load_toml(path):
    """Parsed table plus a flag that says whether the file could be read and parsed."""
    try:
        text = Path(path).read_text(encoding='utf-8')
        return tomllib.loads(text), True
    except (OSError, tomllib.TOMLDecodeError):
        return {}, False


def naota_server(table):
    return (table.get('mcp_servers') or {}).get('naota') or {}


def backdate_one_hour(path):
    stamp = time.time() - 3600
    os.utime(path, (stamp, stamp))


def listed_servers(stdout):
    try:
        return [server.get('name') for server in json.loads(stdout or '[]')]
    except (ValueError, AttributeError):
        return []


def run_quietly(argv, timeout, **options):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, **options)


def check_with_real_codex(profile):
    """Load the profile with an installed Codex, or say why that step is skipped."""
    binary = os.environ.get('NAOTA_CODEX_BIN') or shutil.which('codex')
    if not binary:
        print('skip real Codex check: no codex binary')
        return
    env = {**os.environ, 'CODEX_HOME': str(Path.home() / '.codex')}
    try:
        version = run_quietly([binary, '--version'], 30).stdout.strip()
        listing = run_quietly(
            [binary, '-p', profile, 'mcp', 'list', '--json'], 60, env=env, cwd=str(SCRATCH)
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f'skip real Codex check: {type(exc).__name__}: {exc}')
        return
    stderr = listing.stderr or ''
    if 'profile' in stderr and 'not found' in stderr:
        print(f'skip real Codex check: {version} has no profile files')
        return
    check(
        f'an installed Codex ({version}) loads the profile that has the key',
        listing.returncode == 0 and 'naota' in listed_servers(listing.stdout),
        stderr[-300:],
    )


def check_shared_profile():
    profile = mcp_hub.codex_profile('full')
    check('the profile keeps its usual name', profile == mcp_hub.codex_profile_name(), profile)
    table, parsed = load_toml(mcp_hub.codex_profile_path())
    check('the profile is still valid TOML', parsed)
    server = naota_server(table)
    headers = server.get('http_headers') or {}
    check(
        'the hub entry approves calls to its own tools',
        server.get(APPROVAL_KEY) == 'approve',
        server,
    )
    check('the key is a server setting, not an HTTP header', APPROVAL_KEY not in headers)
    check(
        "the hub entry still has its url (Codex drops the whole file otherwise: 'invalid transport')",
        server.get('url') == mcp_hub.hub_url(),
        server.get('url'),
    )
    check(
        'headers as before: bearer token, mode full, engine codex',
        str(headers.get('Authorization', '')).startswith('Bearer ')
        and headers.get('X-Naota-Mode') == 'full'
        and headers.get('X-Naota-Engine') == 'codex',
        headers,
    )
    check(
        'the hub is the only server in the profile',
        set(table.get('mcp_servers') or {}) == {'naota'},
        table.get('mcp_servers'),
    )
    return profile


def check_app_server(profile):
    # Chat turns run on the app-server, which gets the profile as -c overrides.
    overrides = codex_steer.profile_overrides(profile, Path.home() / '.codex')
    check(
        'the app-server receives the approval as a -c override',
        APPROVAL_FLAG in overrides,
        overrides,
    )


def check_extra_account(profile):
    # A second ChatGPT account has a CODEX_HOME of its own, and an old copy there must go.
    folder = plan_accounts.home(CHATGPT, 'acct2')
    check(
        'the extra account folder is created', folder is not None and Path(folder).is_dir(), folder
    )
    copy = Path(folder) / mcp_hub.codex_profile_path().name
    copy.write_text(STALE_COPY, encoding='utf-8')
    backdate_one_hour(copy)
    plan_accounts.prepare(CHATGPT, folder)
    table, parsed = load_toml(copy)
    check('the profile copy of the extra account is valid TOML', parsed)
    check(
        'the profile copy of the extra account approves hub calls as well',
        naota_server(table).get(APPROVAL_KEY) == 'approve',
        naota_server(table),
    )
    check(
        'the app-server of the extra account gets the approval too',
        APPROVAL_FLAG in codex_steer.profile_overrides(profile, Path(folder)),
    )


def check_chat_warning():
    # A refusal must not tempt the model into editing the Codex config of the user.
    block = channel_context.build_channel_block('dashboard', port=7777)
    check(
        'the chat block warns against writing mcp_servers.naota into ~/.codex/config.toml',
        '~/.codex/config.toml' in block and 'mcp_servers.naota' in block,
    )


profile = check_shared_profile()
check_app_server(profile)
check_extra_account(profile)
check_chat_warning()
check_with_real_codex(profile)

if failures:
    print(f'\nFAIL {len(failures)}: ' + '; '.join(failures))
    sys.exit(1)
print('OK - test_codex_hub_tool_approval')
