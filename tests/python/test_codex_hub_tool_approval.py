"""Regression: Codex refused every Naota hub tool call whenever Naota sandboxed it.

Naota always runs Codex non-interactively (`codex exec --ask-for-approval never`, and the
app-server with `approvalPolicy: "never"`). Inside a sandbox (read-only for suggest jobs and
restricted workflow steps, workspace-write for auto jobs and gated Team steps) Codex wants
approval before any MCP tool call, so each hub call ended with "MCP tool call requires
approval, but approval policy is never" and Codex background jobs saw no data. The fix puts
`default_tools_approval_mode = "approve"` on the hub entry of the Codex profile; the hub
still enforces X-Naota-Mode on its own side.

Verified without a Codex binary:
  - the profile is still valid TOML, the key lives in the `naota` server table beside its
    `url`, and the headers are untouched;
  - the app-server path (codex_steer.profile_overrides) passes the key as a `-c` override;
  - an extra ChatGPT account folder (plan_accounts.prepare) receives a copy with the key,
    replacing an older copy;
  - the chat channel block tells the model not to "fix" a refusal by editing
    ~/.codex/config.toml.
If a real Codex is available (PATH or NAOTA_CODEX_BIN) it must still load the profile
(`codex -p <name> mcp list`).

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

_TMP = Path(tempfile.mkdtemp(prefix='naota-codex-approval-'))
os.environ['NAOTA_STATE_DIR'] = str(_TMP / 'state')
os.environ['HOME'] = str(_TMP / 'home')
os.environ['USERPROFILE'] = str(_TMP / 'home')
os.environ.pop('CODEX_HOME', None)
for _folder in ('state', 'home'):
    (_TMP / _folder).mkdir(parents=True, exist_ok=True)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channel_context  # noqa: E402
import codex_steer  # noqa: E402
import mcp_hub  # noqa: E402
import plan_accounts  # noqa: E402

fails = []

KEY = getattr(mcp_hub, 'CODEX_TOOLS_APPROVAL_KEY', 'default_tools_approval_mode')
OVERRIDE = f'mcp_servers.naota.{KEY}="approve"'
PROVIDER = 'openai-oauth'
OLD_PROFILE_COPY = '[mcp_servers.naota]\nurl = "http://127.0.0.1:7777/hub/mcp"\n'


def check(name, cond, detail='') -> None:
    suffix = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        fails.append(name)


def read_toml(path):
    """Return (parsed table, parsed ok)."""
    try:
        return tomllib.loads(Path(path).read_text(encoding='utf-8')), True
    except (OSError, tomllib.TOMLDecodeError):
        return {}, False


def hub_entry(table):
    return (table.get('mcp_servers') or {}).get('naota') or {}


def mark_as_old(path):
    an_hour_ago = time.time() - 3600
    os.utime(path, (an_hour_ago, an_hour_ago))


def check_real_codex(profile_name):
    codex_bin = os.environ.get('NAOTA_CODEX_BIN') or shutil.which('codex')
    if not codex_bin:
        print('skip real Codex check: no codex binary')
        return
    codex_env = dict(os.environ, CODEX_HOME=str(Path.home() / '.codex'))
    try:
        version = subprocess.run(
            [codex_bin, '--version'], capture_output=True, text=True, timeout=30
        ).stdout.strip()
        listing = subprocess.run(
            [codex_bin, '-p', profile_name, 'mcp', 'list', '--json'],
            capture_output=True,
            text=True,
            timeout=60,
            env=codex_env,
            cwd=str(_TMP),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f'skip real Codex check: {type(exc).__name__}: {exc}')
        return
    stderr = listing.stderr or ''
    if 'profile' in stderr and 'not found' in stderr:
        print(f'skip real Codex check: {version} has no profile files')
        return
    server_names = []
    try:
        server_names = [server.get('name') for server in json.loads(listing.stdout or '[]')]
    except (ValueError, AttributeError):
        pass
    check(
        f'real Codex ({version}) loads the profile with the key',
        listing.returncode == 0 and 'naota' in server_names,
        stderr[-300:],
    )


# The shared profile.
profile_name = mcp_hub.codex_profile('full')
check(
    'profile written under its usual name',
    profile_name == mcp_hub.codex_profile_name(),
    profile_name,
)
profile, profile_ok = read_toml(mcp_hub.codex_profile_path())
check('profile still parses as TOML', profile_ok)
entry = hub_entry(profile)
headers = entry.get('http_headers') or {}
check('hub entry approves its own tool calls', entry.get(KEY) == 'approve', entry)
check('the key sits in the server table, not among the HTTP headers', KEY not in headers)
check(
    "hub entry keeps its url (without one Codex refuses the whole file: 'invalid transport')",
    entry.get('url') == mcp_hub.hub_url(),
    entry.get('url'),
)
check(
    'headers unchanged: hub token, mode full, engine codex',
    str(headers.get('Authorization', '')).startswith('Bearer ')
    and headers.get('X-Naota-Mode') == 'full'
    and headers.get('X-Naota-Engine') == 'codex',
    headers,
)
check(
    'the profile holds the hub entry only',
    set(profile.get('mcp_servers') or {}) == {'naota'},
    profile.get('mcp_servers'),
)

# Chat turns go through the app-server, which receives the profile as -c overrides.
default_overrides = codex_steer.profile_overrides(profile_name, Path.home() / '.codex')
check(
    'app-server gets the approval as a -c override',
    OVERRIDE in default_overrides,
    default_overrides,
)

# A second ChatGPT account keeps its own CODEX_HOME; an outdated copy must be replaced.
account_dir = plan_accounts.home(PROVIDER, 'acct2')
check(
    'extra account folder exists',
    account_dir is not None and Path(account_dir).is_dir(),
    account_dir,
)
account_copy = Path(account_dir) / mcp_hub.codex_profile_path().name
account_copy.write_text(OLD_PROFILE_COPY, encoding='utf-8')
mark_as_old(account_copy)
plan_accounts.prepare(PROVIDER, account_dir)
copy_table, copy_ok = read_toml(account_copy)
check("extra account's profile copy parses as TOML", copy_ok)
check(
    "extra account's profile copy approves hub calls too",
    hub_entry(copy_table).get(KEY) == 'approve',
    hub_entry(copy_table),
)
check(
    'app-server on the extra account passes the approval',
    OVERRIDE in codex_steer.profile_overrides(profile_name, Path(account_dir)),
)

# The model must not try to work around a refusal by editing the user's Codex config.
channel_block = channel_context.build_channel_block('dashboard', port=7777)
check(
    'chat block warns against a hand-written mcp_servers.naota in ~/.codex/config.toml',
    '~/.codex/config.toml' in channel_block and 'mcp_servers.naota' in channel_block,
)

check_real_codex(profile_name)

if fails:
    print(f'\nFAIL {len(fails)}: ' + '; '.join(fails))
    sys.exit(1)
print('OK - test_codex_hub_tool_approval')
