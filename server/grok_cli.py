"""Engine for xAI's Grok Build CLI (binary `grok`), billed to the user's SuperGrok / X Premium+ plan.

Naota never holds a Grok token. It launches the `grok` found on this machine and relies on the
sign-in that the CLI itself keeps under `~/.grok/`.

Two things make this engine simpler than the Antigravity one:

- The sign-in lives in a readable file (`~/.grok/auth.json`, mode 0600), not in the OS keyring,
  so `auth_status()` is a disk read and the Models page can state the truth without spawning a
  process.
- MCP servers are read from the working folder (`<cwd>/.grok/config.toml`). Naota always runs
  `grok` with cwd = the brain root, so each brain gets its own hub entry and the user's personal
  `~/.grok/config.toml` is never touched.

It also has something Antigravity lacks: `grok login --device-auth` prints a link and a code, so
the dashboard can sign a VPS in with one button.

Flags: this CLI is young and renames flags often, and an unknown flag makes it exit before the
turn starts. Every optional flag below is therefore checked against `grok --help` first
(`co_co`). An old build then just loses the feature instead of the whole chat turn.

The event stream was measured on a real machine (`grok -p ... --output-format streaming-json`),
not guessed from docs. Its tail looks like:

    {"type":"text","data":" nay"}
    {"type":"available_commands","tools":[...],"commands":[...]}
    {"type":"usage","usage":{"input_tokens":9028,"output_tokens":54,
                             "cache_read_input_tokens":4352,"reasoning_tokens":32}}
    {"type":"end","stopReason":"end_turn","sessionId":"01a04b69-...","usage":{...}}

Things that bit earlier versions: the answer text is under `data` (not `text`), usage numbers are
nested one level down under `usage`, and `available_commands` (a tool listing, sent at both ends
of the stream) is not part of the answer. Section 12 of `tests/python/test_grok_cli.py` holds this
sample; run it before touching the event translation.

Still taken from the vendor docs and worth re-checking on a real build: `-p/--single` and
`--prompt-file` for headless runs, `--output-format json` returning one object with
`text`/`sessionId`/`usage`, `-r/--resume <ID>` for sessions, `--permission-mode` plus
`--allow`/`--deny` rules, `--max-turns N`, and `[mcp_servers.<name>]` tables with `url` + `headers`.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import AsyncIterator, Optional

import child_env
import localefmt
import own_writes
from claude_cli import _home_dir, _no_window, tim_binary

try:  # stdlib on 3.11+, read-only
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Naota needs 3.11; this only keeps imports alive
    tomllib = None  # type: ignore[assignment]

# Shown only until the CLI can be asked for its live list. Kept short on purpose and kept out of
# PROVIDER_DEFS: xAI renames models often, and a hand-kept table goes stale without a sound.
FALLBACK_MODELS = ['grok-4.6', 'grok-4.5']

INSTALL_COMMAND_UNIX = 'curl -fsSL https://x.ai/cli/install.sh | bash'
INSTALL_COMMAND_WINDOWS = 'irm https://x.ai/cli/install.ps1 | iex'

# Naota permission level -> Grok `--deny` rules (see `permission_cho_mode`).
#
# These must be GROK tool names. A copy of Claude Code's list once carried `NotebookEdit(*)`, which
# Grok does not have, and Grok rejects the whole run on an unknown prefix. Only the Models card's
# test turn runs at `suggest`, so that card alone went red while real chats (at `full`, no deny
# rules) worked. test_grok_cli guards every name added here.
_LUAT_CHAN = {
    'suggest': ('Write(*)', 'Edit(*)', 'Bash(*)'),  # read only
    'auto': ('Bash(*)',),  # may write drafts, may not run commands
    'full': (),  # nothing blocked at the CLI layer
}


def _config_dir(home=None) -> Path:
    """Grok's config folder: an extra plan account's folder, else GROK_HOME, else ~/.grok."""
    if home:
        return Path(home)
    override = (os.environ.get('GROK_HOME') or '').strip()
    return Path(override).expanduser() if override else _home_dir() / '.grok'


def _load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return None


def _exists(path) -> bool:
    try:
        return Path(path).exists()
    except Exception:
        return False


def find_grok_cli() -> Optional[str]:
    """Path of the `grok` binary, or None. NAOTA_GROK_BIN wins for unusual installs."""
    pinned = (os.environ.get('NAOTA_GROK_BIN') or '').strip()
    if pinned and _exists(pinned):
        return pinned
    on_path = tim_binary('grok')
    if on_path:
        return on_path
    # Where the official installers drop it, for a server started before PATH was refreshed.
    home = _home_dir()
    local_app_data = Path(os.environ.get('LOCALAPPDATA', ''))
    for candidate in (
        home / '.local' / 'bin' / 'grok',
        home / '.grok' / 'bin' / 'grok',
        home / '.grok' / 'bin' / 'grok.exe',
        local_app_data / 'Programs' / 'grok' / 'grok.exe',
    ):
        if _exists(candidate):
            return str(candidate)
    return None


def lenh_cai() -> str:
    return INSTALL_COMMAND_WINDOWS if os.name == 'nt' else INSTALL_COMMAND_UNIX


def _quietly(action, *args):
    """Call `action(*args)` for its side effect; a failure is ignored and gives None."""
    try:
        return action(*args)
    except Exception:
        return None


def _not_installed_text() -> str:
    return localefmt.chu(
        f'Chưa cài Grok CLI ({lenh_cai()}).', f'Grok CLI is not installed ({lenh_cai()}).'
    )


def _mark_env(env, tag):
    """Add turn `tag`'s background-work mark (tien_trinh_nen); any failure keeps `env` as is."""
    try:
        import tien_trinh_nen

        return tien_trinh_nen.mark_env(env, tag)
    except Exception:  # noqa: BLE001
        return env


def _grok_env(home=None) -> dict:
    """Environment for one `grok` process: the server's (minus Naota secrets), no self-update.

    A self-update in the middle of a headless turn can write to a read-only place or print into
    the NDJSON stream. The env var is set here and the `--no-auto-update` flag is also passed when
    `--help` lists it: an old build ignores the variable but would die on the flag, so the two
    cover each other.
    """
    env = child_env.for_engine()
    env.setdefault('GROK_DISABLE_AUTOUPDATER', '1')
    if home:
        env['GROK_HOME'] = str(home)
    return env


# ---- `grok --help`, cached ------------------------------------------------------------------
_HELP_CACHE: dict = {'path': None, 'text': '', 'ts': 0.0}
# A good answer is reused for 5 minutes, so a chat does not spawn `--help` each turn yet a CLI
# upgrade is noticed without a restart. An empty answer is cached too, for 2 minutes: a broken
# binary should not cost 20 seconds on every turn.
_HELP_FRESH_FOR = 300.0
_HELP_EMPTY_FRESH_FOR = 120.0


def _help_text() -> str:
    """Text of `grok --help` (stdout and stderr), cached; '' when it cannot run."""
    binary = find_grok_cli()
    if not binary:
        return ''
    now = time.time()
    cached = _HELP_CACHE
    if cached['path'] == binary:
        max_age = _HELP_FRESH_FOR if cached['text'] else _HELP_EMPTY_FRESH_FOR
        if now - cached['ts'] < max_age:
            return cached['text']
    try:
        # No stdin: a CLI that drops into an interactive prompt exits instead of waiting.
        done = subprocess.run(
            [binary, '--help'],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=20,
            creationflags=_no_window(),
            env=_grok_env(),
            stdin=subprocess.DEVNULL,
        )
        text = f'{done.stdout or ""}\n{done.stderr or ""}'
    except Exception:
        text = ''
    cached.update(path=binary, text=text, ts=now)
    return text


def co_co(*flags: str) -> bool:
    """True when `grok --help` mentions any of `flags`. Unreadable help counts as "no"."""
    help_text = _help_text()
    return bool(help_text) and any(flag in help_text for flag in flags)


# Effort flags. Stricter than `co_co`: a real `--effort` that only accepts low|high still kills the
# turn when handed "medium", so both the flag AND the value must appear in `--help`. Otherwise
# nothing is passed and the depth falls back to a line in the prompt.
_EFFORT_FLAGS = ('--effort', '--reasoning-effort')


def co_effort(level: Optional[str]) -> list:
    """['--effort', level] when this build's help lists both the flag and the value, else []."""
    if not level:
        return []
    help_text = _help_text()
    value = str(level)
    if not help_text or not re.search(r'\b' + re.escape(value) + r'\b', help_text):
        return []
    flag = next((f for f in _EFFORT_FLAGS if f in help_text), None)
    return [flag, value] if flag else []


def phien_moi() -> str:
    return str(uuid.uuid4())


def permission_cho_mode(mode: Optional[str]) -> list:
    """Grok permission flags for a Naota level; anything unknown gets the strictest level.

    A typo in a mode string must never turn into full write and shell access. The real fence is
    the `X-Naota-Mode` header the MCP hub enforces; these flags only cover Grok's own native tools,
    which the hub cannot see.
    """
    key = str(mode or '').strip().lower()
    denied = _LUAT_CHAN[key] if key in _LUAT_CHAN else _LUAT_CHAN['suggest']
    flags: list = []
    if co_co('--permission-mode'):
        # Headless: a run that stops to ask for approval hangs, so always say it explicitly.
        flags.extend(['--permission-mode', 'bypassPermissions'])
    if co_co('--deny'):
        for rule in denied:
            flags.extend(['--deny', rule])
    return flags


# Used only when this CLI build lacks `--permission-mode` (see `GrokCLI.turn_cap`).
NO_PERMISSION_FLAG_CAP = 900.0


def turn_cap_seconds() -> float:
    """NAOTA_GROK_TIMEOUT in seconds; unset, zero, negative or unparsable means no cap."""
    raw = os.environ.get('NAOTA_GROK_TIMEOUT') or 0
    try:
        seconds = float(raw)
    except ValueError:
        return 0.0
    return seconds if seconds > 0 else 0.0


# ---- A tiny TOML writer, enough to round-trip Grok's config.toml -----------------------------
# The repo keeps its dependency list short and stdlib `tomllib` cannot write, so this serializer
# covers what is needed: strings, bools, numbers, lists and nested tables. A round trip drops
# comments, which is fine: the file lives in `<brain>/.grok/`, a folder Naota itself creates.
_BARE_KEY_EXTRA = frozenset('_-')


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (int, float)):
        return json.dumps(value)
    if isinstance(value, (list, tuple)):
        return '[' + ', '.join(map(_toml_value, value)) + ']'
    # A JSON string literal is also a valid TOML basic string.
    return json.dumps(str(value), ensure_ascii=False)


def _toml_key(key) -> str:
    """Bare key when TOML allows it (A-Z a-z 0-9 _ -), quoted otherwise, so the file stays readable."""
    text = str(key)
    is_bare = text and all(ch.isascii() and (ch.isalnum() or ch in _BARE_KEY_EXTRA) for ch in text)
    return text if is_bare else json.dumps(text, ensure_ascii=False)


def _toml_header(path: tuple) -> str:
    return '[' + '.'.join(_toml_key(part) for part in path) + ']\n'


def _toml_render(table: dict, path: tuple = ()) -> str:
    scalars = [
        f'{_toml_key(k)} = {_toml_value(v)}' for k, v in table.items() if not isinstance(v, dict)
    ]
    text = ''
    if scalars:
        if path:
            text = _toml_header(path)
        text += '\n'.join(scalars) + '\n'
    for key, sub in table.items():
        if not isinstance(sub, dict):
            continue
        sub_path = path + (key,)
        body = _toml_render(sub, sub_path)
        separator = '\n' if text.strip() else ''
        # An empty table still needs its header, or it would vanish from the file.
        text += separator + (body if body.strip() else _toml_header(sub_path))
    return text


def _doc_toml(p: Path) -> dict:
    """Read TOML where a broken file may be treated like a missing one (listing, status).

    Anything about to overwrite the file must use `_read_toml_for_write` instead."""
    readable, data = _read_toml_for_write(p)
    return data if readable else {}


def _read_toml_for_write(path: Path) -> tuple:
    """(safe_to_write, data).

    Missing file -> (True, {}); parsed file -> (True, data); file that will not parse ->
    (False, {}). The last case must never be overwritten: treating it like a missing file would
    silently wipe a user's whole Grok config the first time it had a typo, or syntax newer than
    `tomllib` understands.
    """
    try:
        if not path.exists():
            return True, {}
    except Exception:
        return False, {}
    if tomllib is None:  # pragma: no cover
        return False, {}
    try:
        with open(path, 'rb') as handle:
            data = tomllib.load(handle)
    except Exception as exc:
        print(f'[grok mcp settings] cannot parse `{path}`, left untouched: {exc}', file=sys.stderr)
        return False, {}
    return True, data if isinstance(data, dict) else {}


# ---- MCP: point the brain's own .grok/config.toml at Naota's hub -----------------------------
def hub_entry(url: str, headers: Optional[dict] = None) -> dict:
    """One HTTP MCP entry the way Grok reads it.

    Built here, next to the engine, rather than by hand in main.py: each CLI wants a different key
    (Grok `url`, agy `serverUrl`, Gemini `httpUrl`) and the wrong one is ignored without a word,
    leaving the engine with none of Naota's tools.
    """
    entry: dict = {'url': url}
    if headers:
        entry['headers'] = dict(headers)
    return entry


def mcp_config_path(vault_root) -> Path:
    return Path(vault_root).expanduser() / '.grok' / 'config.toml'


def ghi_mcp_settings(vault_root, hub: Optional[dict]) -> Optional[str]:
    """Write the `naota` MCP entry into `<vault>/.grok/config.toml`; `hub=None` removes it.

    The brain folder, not ~/.grok: the home file is the user's own and is shared by every brain, so
    writing there would leak one brain's headers into another. Other entries in the file are kept.
    Returns the path written, or None.
    """
    try:
        path = mcp_config_path(vault_root)
        safe, config = _read_toml_for_write(path)
        if not safe:
            # Running without Naota's tools beats deleting the user's config. `trang_thai_mcp`
            # will report co_naota=False, so the Models page can say the hub is missing.
            return None
        servers = config.get('mcp_servers')
        servers = servers if isinstance(servers, dict) else {}
        if hub:
            servers['naota'] = hub
        else:
            servers.pop('naota', None)
        if not servers:
            config.pop('mcp_servers', None)
        else:
            config['mcp_servers'] = servers
        path.parent.mkdir(parents=True, exist_ok=True)
        # Marked as the server's own write so a gated team step is not blamed for the change.
        with own_writes.server_write(path):
            path.write_text(_toml_render(config), encoding='utf-8')
            _quietly(os.chmod, path, 0o600)  # the file carries the hub token
        return str(path)
    except Exception as exc:
        print(f'[grok mcp settings] {exc}', file=sys.stderr)
        return None


def trang_thai_mcp(vault_root) -> dict:
    """Read back the file just written: "the write succeeded" proves nothing, the content does."""
    path = mcp_config_path(vault_root)
    status = {'file': str(path), 'ton_tai': False, 'co_naota': False, 'url': '', 'so_header': 0}
    try:
        status['ton_tai'] = path.exists()
    except Exception:
        return status
    if status['ton_tai']:
        servers = _doc_toml(path).get('mcp_servers') or {}
        entry = servers.get('naota')
        if isinstance(entry, dict):
            headers = entry.get('headers')
            status.update(
                co_naota=True,
                url=str(entry.get('url') or ''),
                so_header=len(headers) if isinstance(headers, dict) else 0,
            )
    return status


# ---- Sign-in state ---------------------------------------------------------------------------
# xAI does not document the layout of auth.json, and the first version guessed it wrong (it
# demanded a top-level access_token), so users who had signed in stayed "not signed in" forever.
# The file is therefore searched by shape: any key that sounds like a token, holding a string of
# some length, anywhere in the tree.
_KHOA_TOKEN = (
    'access_token',
    'accesstoken',
    'refresh_token',
    'refreshtoken',
    'id_token',
    'idtoken',
    'session_token',
    'sessiontoken',
    'token',
    'api_key',
    'apikey',
    'credential',
    'credentials',
    'bearer',
    'jwt',
)
# Only weeds out obvious junk ('', 'none', 'Bearer'). Kept low on purpose: too loose shows a green
# card that the Re-check button's real turn will correct; too strict locks a signed-in user out
# with nothing to explain why.
_TOKEN_DAI_TOI_THIEU = 8
# Session file names tried first; `auth.json` is the documented one, the rest are cheap guesses.
_SESSION_FILE_NAMES = ('auth.json', 'credentials.json', 'session.json', 'tokens.json', 'oauth.json')
_MAX_DEPTH = 6
_MAX_LIST_ITEMS = 20


def _token_key(node, depth: int = 0) -> str:
    """Name of the first token-looking key in a JSON tree, or ''.

    Only the NAME ever leaves this function: the diagnostics built on it are shown on screen, and
    the value is a live credential.
    """
    if depth > _MAX_DEPTH:
        return ''
    if isinstance(node, dict):
        for key, value in node.items():
            normalized = str(key).lower().replace('-', '_')
            if (
                normalized in _KHOA_TOKEN
                and isinstance(value, str)
                and len(value.strip()) >= _TOKEN_DAI_TOI_THIEU
            ):
                return str(key)
            found = _token_key(value, depth + 1)
            if found:
                return found
    elif isinstance(node, list):
        for item in node[:_MAX_LIST_ITEMS]:
            found = _token_key(item, depth + 1)
            if found:
                return found
    return ''


def _first_string(node, keys, depth: int = 0) -> str:
    """First non-blank string under any of `keys`, this level before deeper ones; '' if none."""
    if depth > _MAX_DEPTH:
        return ''
    if isinstance(node, dict):
        for key, value in node.items():
            if str(key).lower() in keys and isinstance(value, str) and value.strip():
                return value.strip()
        children = list(node.values())
    elif isinstance(node, list):
        children = node[:_MAX_LIST_ITEMS]
    else:
        return ''
    for child in children:
        found = _first_string(child, keys, depth + 1)
        if found:
            return found
    return ''


def _session_candidates(folder: Path) -> list:
    paths = [folder / name for name in _SESSION_FILE_NAMES]
    try:
        # The CLI may rename its file one day; any other json there is worth a look too.
        extra = [f for f in sorted(folder.glob('*.json'))[:20] if f.name not in _SESSION_FILE_NAMES]
    except Exception:
        extra = []
    return paths + extra


def _doc_phien(home=None) -> tuple:
    """(path, parsed) of the first file in Grok's folder that holds a token, else (None, None)."""
    for candidate in _session_candidates(_config_dir(home)):
        try:
            usable = candidate.is_file() and candidate.stat().st_size <= 4_000_000
        except Exception:
            usable = False
        if not usable:
            continue
        data = _load_json(candidate)
        if isinstance(data, (dict, list)) and _token_key(data):
            return candidate, data
    return None, None


def _signed_out(error: str = '') -> dict:
    return {'connected': False, 'method': '', 'account': '', 'plan': '', 'error': error}


def auth_status(home=None) -> dict:
    """{connected, method, account, plan, error} from the files on disk, without running the CLI.

    Same order as the vendor's "Auth Precedence": a session in the config folder wins, and
    XAI_API_KEY is the fallback when there is none.
    """
    if not find_grok_cli():
        return _signed_out(_not_installed_text())
    session_file, session = _doc_phien(home)
    if session is not None:
        return {
            'connected': True,
            'method': _first_string(session, ('issuer', 'method', 'provider')) or 'oauth',
            'account': _first_string(
                session, ('email', 'account', 'username', 'handle', 'user', 'name')
            ),
            'plan': _first_string(session, ('plan', 'subscription', 'tier')),
            'error': '',
            'file': str(session_file),
        }
    if home:
        # An extra plan account counts only through its own sign-in file, never the server's key.
        return _signed_out()
    if (os.environ.get('XAI_API_KEY') or '').strip():
        return {'connected': True, 'method': 'xai-api-key', 'account': '', 'plan': '', 'error': ''}
    # Files present but no recognisable token is a different problem from never signing in, and
    # needs a different action, so say which one it is.
    names = [item['ten'] for item in _list_config_dir()]
    if names:
        folder = str(_config_dir())
        listed = ', '.join(names[:6])
        return _signed_out(
            localefmt.chu(
                f'Thư mục {folder} đã có file ({listed}) nhưng Naota không nhận ra token đăng '
                'nhập trong đó. Bấm "Kiểm tra lại" để xem chi tiết.',
                f'The folder {folder} has files ({listed}) but Naota does not recognize a sign-in '
                'token in them. Click "Re-check" for details.',
            )
        )
    return _signed_out(
        localefmt.chu(
            'Đã cài Grok CLI nhưng chưa đăng nhập. Bấm "Đăng nhập" ngay trên thẻ này.',
            'Grok CLI is installed but not signed in. Click "Sign in" on this card.',
        )
    )


def _list_config_dir() -> list:
    """Name and size of each entry in Grok's config folder (-1 for folders); contents unread."""
    entries = []
    try:
        children = sorted(_config_dir().iterdir())[:40]
    except Exception:
        return entries
    for child in children:
        try:
            size = child.stat().st_size if child.is_file() else -1
        except Exception:
            size = -1
        entries.append({'ten': child.name, 'bytes': size})
    return entries


def chan_doan() -> dict:
    """Everything needed to answer "why does the Grok card still say signed out", minus secrets.

    Binary path, config folder, file names in it, top-level key NAMES of the session file and the
    last lines `grok login` printed. Never a value: the values are the credentials.
    """
    folder = _config_dir()
    report = {
        'cli_path': find_grok_cli() or '',
        'home': str(folder),
        'home_ton_tai': False,
        'files': [],
        'file_phien': '',
        'khoa_cap_cao': [],
        'co_token': False,
        'khoa_token': '',
        'xai_api_key': bool((os.environ.get('XAI_API_KEY') or '').strip()),
        'nhat_ky': nhat_ky_dang_nhap(),
    }
    report['home_ton_tai'] = bool(_quietly(folder.is_dir))
    report['files'] = _list_config_dir()
    session_file, session = _doc_phien()
    if session_file is not None:
        report.update(file_phien=str(session_file), co_token=True, khoa_token=_token_key(session))
        if isinstance(session, dict):
            report['khoa_cap_cao'] = [str(k) for k in list(session)[:40]]
        return report
    # No token anywhere: list each json file's top-level keys to learn how the CLI writes them.
    for item in report['files']:
        if item['ten'].endswith('.json'):
            data = _load_json(folder / item['ten'])
            if isinstance(data, dict):
                report['khoa_cap_cao'] += [f'{item["ten"]}:{k}' for k in list(data)[:20]]
    return report


def login_huong_dan() -> dict:
    return {
        'cai': lenh_cai(),
        'dang_nhap': 'grok login --device-auth',
        'ghi_chu': localefmt.chu(
            'Cách khác: chạy `grok login` trong terminal. Qua SSH thì thêm '
            '`--device-auth`, nó in ra một link và một mã để mở trên máy bạn. '
            'Naota nhận ra cả tài khoản đăng nhập kiểu đó.',
            'Alternatively: run `grok login` in a terminal. Over SSH add '
            '`--device-auth`; it prints a link and a code to open on your own machine. '
            'Naota recognizes accounts signed in that way too.',
        ),
    }


# ---- Device-code sign-in driven from the dashboard -------------------------------------------
# `grok login --device-auth` prints a link and a code and then polls xAI by itself until the user
# confirms on the web. Naota has nothing to hand back: it starts the process, picks the link and
# code out of its output for the UI, lets it keep running and watches for the session file.
_LOGIN: dict = {
    'proc': None,
    'url': '',
    'code': '',
    'loi': '',
    'bat_dau': 0.0,
    'log': None,
    'ma_thoat': None,
}
NHAT_KY_TOI_DA = 60  # CLI lines kept: enough to read, not a heap in RAM

_LINK_PATTERN = re.compile(r'https?://[^\s"\'<>]+')
_DEVICE_CODE_PATTERN = re.compile(r'\b[A-Z0-9]{4,}(?:-[A-Z0-9]{4,})+\b')
# A long run of token characters that does not start like a device code (ABCD-...).
_SECRET_PATTERN = re.compile(r'\b(?![A-Z0-9]{4,}-)[A-Za-z0-9_\-]{32,}\b')


def _che_bi_mat(dong: str) -> str:
    """Mask token-like strings before a line goes into the on-screen log.

    That log ends up in screenshots. The device link must stay whole (the user clicks it), but
    the CLI may also print a token once the exchange is done.
    """
    if '://' in dong:
        return dong
    return _SECRET_PATTERN.sub('[đã che]', dong)


def _ghi_nhat_ky(dong: str) -> None:
    log = _LOGIN.get('log')
    if log is None:
        return
    masked = _che_bi_mat(dong.strip())
    if masked:
        log.append(masked)


def nhat_ky_dang_nhap() -> list:
    """Lines `grok login` printed so far, masked; [] before the first run.

    The first version threw the output away after taking the link, so a login stuck after the
    user confirmed left nothing to look at.
    """
    log = _LOGIN.get('log')
    return list(log) if log else []


def _bat_url_code(dong: str) -> None:
    """Take the first link and the first device code seen in the CLI output, wherever they are."""
    if not _LOGIN['url']:
        link = _LINK_PATTERN.search(dong)
        if link:
            _LOGIN['url'] = link.group(0).rstrip('.,);')
    if not _LOGIN['code']:
        # Also inside the link (`?user_code=N3FJ-B2J7`): showing it helps when the page asks again.
        code = _DEVICE_CODE_PATTERN.search(dong)
        if code:
            _LOGIN['code'] = code.group(0)


def _take_line(text: str) -> None:
    _bat_url_code(text)
    _ghi_nhat_ky(text)


def _follow_login_output(proc) -> None:
    """Read the login process output one character at a time, splitting on both \\n and \\r.

    Spinners redraw with a bare \\r, and `readline` would sit on the line holding the link until
    the next \\n. The output of a login is tiny, so per-character reads cost nothing.
    """
    pending = ''
    try:
        for char in iter(lambda: proc.stdout.read(1), ''):
            if char in '\r\n':
                if pending.strip():
                    _take_line(pending)
                pending = ''
                continue
            pending += char
            if len(pending) > 4000:  # a line that never ends: flush it rather than grow
                _take_line(pending)
                pending = ''
    except Exception as exc:
        _ghi_nhat_ky(f'[Naota đọc output lỗi] {type(exc).__name__}: {exc}')
    if pending.strip():
        _take_line(pending)
    try:
        _LOGIN['ma_thoat'] = proc.wait(timeout=5)
        _ghi_nhat_ky(f'[grok login kết thúc, mã thoát {_LOGIN["ma_thoat"]}]')
    except Exception:
        pass


def login_start(cho_giay: float = 30.0, home=None) -> dict:
    """Start `grok login --device-auth` and return {ok, url, code} for the UI.

    The process keeps running after this returns, polling xAI until the user confirms; the UI
    follows it with `login_trang_thai()`.
    """
    binary = find_grok_cli()
    if not binary:
        return {'ok': False, 'error': _not_installed_text()}
    logout_huy_tien_trinh()
    command = [binary, 'login']
    if co_co('--device-auth', '--device-code'):
        command.append('--device-auth')
    try:
        proc = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding='utf-8',
            errors='replace',
            bufsize=1,
            creationflags=_no_window(),
            env=_grok_env(home),
            start_new_session=(os.name != 'nt'),
        )
    except Exception as exc:
        return {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
    _LOGIN.update(
        proc=proc,
        url='',
        code='',
        loi='',
        bat_dau=time.time(),
        log=deque(maxlen=NHAT_KY_TOI_DA),
        ma_thoat=None,
    )
    # Record the command: a bare `grok login` (no --device-auth on this build) fails differently.
    _ghi_nhat_ky('[Naota chạy] ' + ' '.join(command[1:]))
    threading.Thread(
        target=_follow_login_output, args=(proc,), name='naota-grok-login', daemon=True
    ).start()
    deadline = time.time() + cho_giay
    while time.time() < deadline and not _LOGIN['url'] and proc.poll() is None:
        time.sleep(0.2)
    if _LOGIN['url']:
        return {
            'ok': True,
            'xong': False,
            'url': _LOGIN['url'],
            'code': _LOGIN['code'],
            'nhat_ky': nhat_ky_dang_nhap(),
        }
    if proc.poll() is not None and auth_status(home).get('connected'):
        return {'ok': True, 'xong': True, 'url': '', 'code': ''}
    seconds = int(cho_giay)
    return {
        'ok': False,
        'error': localefmt.chu(
            f'Grok CLI không in ra link đăng nhập trong {seconds}s. '
            'Thử chạy `grok login --device-auth` trong terminal của máy chủ.',
            f'Grok CLI printed no sign-in link within {seconds}s. '
            "Try running `grok login --device-auth` in the server's terminal.",
        ),
        'nhat_ky': nhat_ky_dang_nhap(),
    }


def login_trang_thai(home=None) -> dict:
    """Progress of the sign-in started by `login_start`, polled by the UI.

    Carries the CLI's own lines (`nhat_ky`), so a CLI that froze or died is visible instead of a
    spinner that never stops.
    """
    proc = _LOGIN.get('proc')
    running = bool(proc and proc.poll() is None)
    status = auth_status(home)
    if not status.get('connected') and proc is not None and not running:
        # It just exited and may still be writing the session file: look once more before failing.
        time.sleep(0.6)
        status = auth_status(home)
    error = ''
    if not status.get('connected') and not running:
        error = status.get('error') or localefmt.chu(
            'Đăng nhập chưa xong.', 'Sign-in not finished.'
        )
        exit_code = _LOGIN.get('ma_thoat')
        if exit_code not in (None, 0):
            error = (
                localefmt.chu(
                    f'`grok login` thoát với mã {exit_code}. ',
                    f'`grok login` exited with code {exit_code}. ',
                )
                + error
            )
        cli_lines = [line for line in nhat_ky_dang_nhap() if not line.startswith('[')]
        if cli_lines:
            error += localefmt.chu(' CLI nói: ', ' CLI says: ') + cli_lines[-1][:200]
    return {
        'connected': bool(status.get('connected')),
        'dang_cho': running,
        'url': _LOGIN.get('url', ''),
        'code': _LOGIN.get('code', ''),
        'account': status.get('account', ''),
        'plan': status.get('plan', ''),
        'ma_thoat': _LOGIN.get('ma_thoat'),
        'nhat_ky': nhat_ky_dang_nhap(),
        'error': error,
    }


def logout_huy_tien_trinh() -> None:
    proc = _LOGIN.get('proc')
    if proc and proc.poll() is None:
        _quietly(proc.kill)
    _LOGIN.update(proc=None, url='', code='', loi='', bat_dau=0.0)


def logout() -> dict:
    """Run `grok logout`. Unlike agy (keyring token), Grok has its own sign-out command."""
    logout_huy_tien_trinh()
    binary = find_grok_cli()
    if not binary:
        return {
            'ok': False,
            'error': localefmt.chu('Chưa cài Grok CLI.', 'Grok CLI is not installed.'),
        }
    try:
        done = subprocess.run(
            [binary, 'logout'],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=30,
            creationflags=_no_window(),
            env=_grok_env(),
            stdin=subprocess.DEVNULL,
        )
    except Exception as exc:
        return {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
    if done.returncode == 0:
        return {'ok': True}
    said = (done.stderr or done.stdout or '').strip()[:300]
    return {
        'ok': False,
        'error': said
        or localefmt.chu(f'Thoát mã {done.returncode}', f'Exit code {done.returncode}'),
    }


def _models_from_cli(binary: str) -> list:
    """Model ids reported by `grok models --json`; [] on any problem."""
    found: list = []
    try:
        done = subprocess.run(
            [binary, 'models', '--json'],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=20,
            creationflags=_no_window(),
            env=_grok_env(),
            stdin=subprocess.DEVNULL,
        )
        if done.returncode != 0:
            return found
        payload = json.loads((done.stdout or '').strip() or '[]')
        if isinstance(payload, dict):
            payload = payload.get('models') or payload.get('data') or []
        for item in payload if isinstance(payload, list) else []:
            model_id = (item.get('id') or item.get('name')) if isinstance(item, dict) else item
            if isinstance(model_id, str) and model_id.strip() and model_id not in found:
                found.append(model_id.strip())
    except Exception:
        pass
    return found


def list_models() -> Optional[list]:
    """Models for the picker: the CLI's own list when it has one, else the fallback table.

    The default model set in ~/.grok/config.toml goes first, so a machine given a preview model
    still sees the name it uses.
    """
    binary = find_grok_cli()
    if not binary:
        return None
    ids = (_models_from_cli(binary) if co_co('models') else []) or list(FALLBACK_MODELS)
    config = _doc_toml(_config_dir() / 'config.toml')
    default = str((config.get('models') or {}).get('default') or '').strip()
    if default and default not in ids:
        ids.insert(0, default)
    return ids


# ---- Per-turn diagnostics --------------------------------------------------------------------
# Raw stdout kept for one turn, split between the HEAD and the TAIL. Keeping only the first 40
# lines once hid exactly the part that mattered: the answer comes last, after the tool listing and
# a run of `thought` events.
_CHAN_DAU_TOI_DA = 20
_CHAN_DUOI_TOI_DA = 20
_MAX_EVENT_TYPES = 40  # distinct event types remembered
_MAX_SALVAGED = 60  # text fragments salvaged from unknown events

# Flags whose value is the user's prompt: that value must never appear in an error message.
_PROMPT_FLAGS = frozenset(('-p', '--single', '--prompt', '--prompt-file'))


def _flags_for_display(argv: list) -> list:
    """The flags of a run, for an error message, without the prompt or any long value.

    The prompt is the whole system prompt plus brain context: private and huge. Only tokens that
    start with '-' are kept, plus a SHORT value right after a flag. A prompt flag's value is
    replaced by '<prompt>' whatever its length, since a short prompt is still a prompt.
    """
    shown: list = []
    previous = ''
    for token in map(str, argv[1:]):
        if token.startswith('-'):
            shown.append(token)
            previous = token
            continue
        if previous in _PROMPT_FLAGS:
            shown.append('<prompt>')
        elif (
            previous
            and len(token) <= 40
            and '\n' not in token
            and not token.startswith(('/', '\\'))
        ):
            shown.append(token)
        previous = ''
    return shown[:16]


def _chan_moi() -> dict:
    return {
        'raw': [],
        'duoi': deque(maxlen=_CHAN_DUOI_TOI_DA),
        'loai': set(),
        'vot': [],
        'ma_thoat': None,
        'stderr': '',
        'args': [],
        'qua_file': False,
        'lan_hai': False,
        'so_dong': 0,
    }


# Keys that carry human-readable text. `tools`, `commands` and `name` are deliberately absent: they
# belong to tool listings, not answers.
_TEXT_KEYS = frozenset(
    (
        'data',
        'text',
        'content',
        'delta',
        'response',
        'output',
        'answer',
        'message',
        'reply',
        'result',
        'completion',
    )
)
# Event types that are never the answer, even when salvaging: reasoning, bookkeeping and the tool
# listing (salvaging that would paste tool names where the reply should be).
_NOT_ANSWER_TYPES = frozenset(
    (
        'thought',
        'usage',
        'available_commands',
        'tool_call',
        'tool_call_update',
        'ping',
        'heartbeat',
        'init',
        'system',
    )
)


def _is_not_answer(node: dict) -> bool:
    return str(node.get('type') or '') in _NOT_ANSWER_TYPES


def _salvage_text(event) -> list:
    """Every readable text fragment in one event, whatever its schema; [] if none.

    Used for event types `_doi_su_kien` does not know. Matching on shape instead of type names
    keeps working when xAI adds a type.
    """
    if _is_not_answer(event or {}):
        return []
    found: list = []

    def walk(node, depth):
        if depth > _MAX_DEPTH or len(found) >= 20:
            return
        if isinstance(node, list):
            for item in node[:_MAX_LIST_ITEMS]:
                walk(item, depth + 1)
            return
        if not isinstance(node, dict) or _is_not_answer(node):
            return  # nested blocks carry a `type` too (a thought block, say)
        for key, value in node.items():
            if isinstance(value, str) and value.strip() and str(key).lower() in _TEXT_KEYS:
                found.append(value)
            else:
                walk(value, depth + 1)

    walk(event, 0)
    return found


def _chan_dong(chan: dict) -> list:
    """Raw lines to show: head plus tail, with a marker for the lines skipped in between."""
    head = list(chan.get('raw') or [])
    tail = list(chan.get('duoi') or [])
    skipped = int(chan.get('so_dong') or 0) - len(head) - len(tail)
    middle = [f'... (lược {skipped} dòng giữa) ...'] if skipped > 0 else []
    return head + middle + tail


def _keep_salvage(diag: Optional[dict], event) -> None:
    if diag is None:
        return
    bucket = diag.setdefault('vot', [])
    if len(bucket) < _MAX_SALVAGED:
        bucket.extend(_salvage_text(event))


def _looks_signed_out(message: str) -> bool:
    lowered = message.lower()
    return any(s in lowered for s in ('xai_api_key', 'not authenticated', 'unauthorized'))


_DONE_STATUSES = frozenset(('completed', 'success', 'failed', 'error'))


# ----------------------------------------------------------------------------------------------
class GrokCLI:
    """One headless `grok` turn, speaking the same event contract as the other engines.

    query() yields {"type": "tool_call" | "tool_result" | "delta" | "final" | "error" | "usage"}
    so callers (dashboard chat, Telegram, background work) never need to know the engine.
    """

    def __init__(
        self,
        cwd: Optional[str] = None,
        tag: str = 'chat',
        model: Optional[str] = None,
        instructions: Optional[str] = None,
    ):
        self.cli_path = find_grok_cli()
        self.cwd = cwd or os.getcwd()
        self.tag = tag
        self.model = model
        self.instructions = instructions
        self.session_id = None  # set -> `--resume <id>`; None -> a fresh session
        self.mode = 'full'
        self.max_turns = 0  # 0 leaves it to the CLI
        self.extra_args: list = []
        # Thinking depth, set by main._cli_do_sau_khac; passed only when `co_effort` allows it.
        self.effort = None
        # Wall-clock cap of one turn in seconds, 0 = none. Read it through `turn_cap()`.
        self.timeout = turn_cap_seconds()
        # Folder of an extra plan account (plan_accounts.use); None = ~/.grok.
        self.grok_home = None

    def turn_cap(self) -> float:
        """Cap this turn really runs under (0 = none).

        Without `--permission-mode` no approval flag can be passed and a run that stops to ask
        would hang forever, so that build alone keeps NO_PERMISSION_FLAG_CAP.
        """
        if self.timeout and self.timeout > 0:
            return float(self.timeout)
        if co_co('--permission-mode'):
            return 0.0
        return NO_PERMISSION_FLAG_CAP

    def is_available(self) -> bool:
        return self.cli_path is not None

    def _build_args(
        self,
        prompt_file: Optional[str] = None,
        prompt_argv: Optional[str] = None,
        output_format: str = 'streaming-json',
    ) -> list:
        argv = [self.cli_path]
        if self.model and co_co('--model'):
            argv.extend(['--model', self.model])
        argv.extend(permission_cho_mode(self.mode))
        argv.extend(co_effort(self.effort))
        if self.max_turns and co_co('--max-turns'):
            argv.extend(['--max-turns', str(int(self.max_turns))])
        if co_co('--output-format'):
            argv.extend(['--output-format', output_format])
        if co_co('--no-auto-update'):
            argv.append('--no-auto-update')
        # Resume a known session; a new one gets no id from us. Grok's ids are UUIDv7 and a uuid4
        # of ours would fail the first turn, so the CLI picks one and we read it back from events.
        if self.session_id and co_co('--resume'):
            argv.extend(['--resume', self.session_id])
        argv.extend(self.extra_args)
        # The prompt goes in a file when possible: system prompt plus brain context easily passes
        # Windows' 32767-character command line (36k measured on an empty brain).
        if prompt_file and co_co('--prompt-file'):
            argv.extend(['--prompt-file', prompt_file])
        else:
            argv.extend(['-p', '' if prompt_argv is None else prompt_argv])
        return argv

    async def query(self, prompt: str) -> AsyncIterator[dict]:
        if not self.cli_path:
            yield {
                'type': 'error',
                'content': localefmt.chu(
                    f'Không tìm thấy Grok CLI. Cài bằng `{lenh_cai()}` rồi chạy '
                    '`grok login` một lần để đăng nhập.',
                    f'Grok CLI not found. Install it with `{lenh_cai()}`, then run '
                    '`grok login` once to sign in.',
                ),
            }
            return
        # Headless Grok has no separate system prompt, so it goes in front, as for Codex.
        full_prompt = f'{self.instructions.strip()}\n\n{prompt}' if self.instructions else prompt
        prompt_path = _write_prompt_file(full_prompt)
        # Warm the help cache off the event loop: `_build_args` asks it for every flag, and a cold
        # cache would run `grok --help` right here and freeze the loop for seconds.
        await asyncio.to_thread(_help_text)
        argv = self._build_args(prompt_file=prompt_path, prompt_argv=full_prompt)
        diag = _chan_moi()
        diag['qua_file'] = bool(prompt_path and '--prompt-file' in argv)
        pieces: list = []
        failed = False
        async for event in self._mot_lan(argv, pieces, diag, xoa_tep=prompt_path):
            failed = failed or event.get('type') == 'error'
            yield event
        answer = ''.join(pieces).strip()

        # No text came back. Two very different causes hide behind that:
        #  a) JSON did arrive, but only in event types not recognised here -> salvage by shape;
        #  b) nothing arrived and exit 0: some builds treat `-p` as the headless switch and
        #     `--prompt-file` as mere content, so without `-p` they go interactive, see no stdin
        #     and quit -> retry once with the prompt on argv.
        if not answer and not failed:
            answer = self._vot_chu(diag)
        if not answer and not failed:
            # The retry is keyed on "no text yet", not "no output": a real case printed 40 lines of
            # tool listing and thoughts. `json` returns a single object, simpler to salvage, and
            # is the format `kiem_tra_nhanh` uses.
            retry_argv = self._build_args(prompt_argv=full_prompt, output_format='json')
            retry_diag = _chan_moi()
            retry_diag['lan_hai'] = True
            retry_pieces: list = []
            async for event in self._mot_lan(retry_argv, retry_pieces, retry_diag):
                failed = failed or event.get('type') == 'error'
                yield event
            answer = ''.join(retry_pieces).strip() or self._vot_chu(retry_diag)
            if answer:
                print(
                    '[grok] streaming-json gave no text but json on argv did: this build emits '
                    'events Naota does not map yet.',
                    file=sys.stderr,
                )
            else:
                # Let the error describe both attempts.
                retry_diag['loai'] |= set(diag.get('loai') or ())
            diag = retry_diag

        if answer:
            yield {'type': 'final', 'content': answer}
        elif not failed:
            yield {'type': 'error', 'content': self._loi_trong(diag)}

    async def _mot_lan(
        self, args: list, cac_manh: list, chan: dict, xoa_tep: Optional[str] = None
    ) -> AsyncIterator[dict]:
        """Run ONE `grok` process and yield contract events.

        Split from `query` so the retry can reuse it. `chan` collects raw lines, event types,
        exit code and stderr: what `_loi_trong` needs to tell the truth.
        """
        chan['args'] = _flags_for_display(args)
        loop = asyncio.get_running_loop()
        inbox: asyncio.Queue = asyncio.Queue()
        finished = object()

        def post(item):
            loop.call_soon_threadsafe(inbox.put_nowait, item)

        threading.Thread(
            target=self._pump,
            args=(args, chan, post, finished, xoa_tep),
            name=f'naota-grok-{self.tag}',
            daemon=True,
        ).start()

        import text_breaks

        tool_seen = False  # a tool call since the last text: the next text opens a new paragraph
        while True:
            event = await inbox.get()
            if event is finished:
                break
            before = len(cac_manh)
            for out in self._doi_su_kien(event, cac_manh, chan):
                if out.get('type') == 'tool_call':
                    tool_seen = True
                yield out
            # Lines that were not JSON (`_raw`) may be stray logs, so they are not previewed.
            new_text = len(cac_manh) > before and '_raw' not in event
            if not new_text:
                continue
            if tool_seen:
                # Text before and after a tool call used to arrive glued together (2026-11-16).
                text_breaks.break_after_tool(cac_manh, before)
                tool_seen = False
            # Live preview, piece by piece; the real answer is still the `final` at the end.
            for piece in cac_manh[before:]:
                if piece:
                    yield {'type': 'delta', 'content': piece}

    def _pump(self, argv, diag, post, finished, prompt_path) -> None:
        """Worker thread: run the process, push each stdout line, then one closing marker."""
        proc = None
        watchdog = None
        timed_out = threading.Event()
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=self.cwd,
                text=True,
                encoding='utf-8',
                errors='replace',
                bufsize=1,
                creationflags=_no_window(),
                env=_mark_env(_grok_env(getattr(self, 'grok_home', None)), self.tag),
                start_new_session=(os.name != 'nt'),
            )
            try:  # commands Grok leaves running are followed up after the turn
                import tien_trinh_nen

                tien_trinh_nen.ghi_nhom(self.tag, proc.pid)
            except Exception:
                pass

            def kill_when_late():
                # Killing is the only way out: a silent CLI keeps this thread inside readline(),
                # where `proc.wait(timeout=...)` would never be reached.
                if proc.poll() is None:
                    timed_out.set()
                    _quietly(proc.kill)

            cap = self.turn_cap()
            if cap > 0:
                watchdog = threading.Timer(cap, kill_when_late)
                watchdog.daemon = True
                watchdog.start()
            for raw_line in iter(proc.stdout.readline, ''):
                line = raw_line.strip()
                if line:
                    _record_line(diag, line)
                    try:
                        post(json.loads(line))
                    except json.JSONDecodeError:
                        # An old build without streaming-json, or a warning on stdout: keep it.
                        post({'_raw': line})
            try:
                stderr_text = (proc.stderr.read() or '').strip()
            except Exception:
                stderr_text = ''
            exit_code = proc.wait()
            diag['ma_thoat'] = exit_code
            diag['stderr'] = stderr_text[:1000]
            if timed_out.is_set():
                post({'_exit': -1, '_err': _timeout_text(cap)})
            elif exit_code != 0:
                post({'_exit': exit_code, '_err': stderr_text})
            elif stderr_text:
                # Exit 0 with stderr is not a failure: headless logs go to stderr (RUST_LOG adds
                # more). Keep it in the server log only.
                print(f'[grok stderr] {stderr_text[:2000]}', file=sys.stderr)
        except OSError as exc:
            too_long = getattr(exc, 'errno', None) in (errno.E2BIG, errno.ENAMETOOLONG)
            post({'_exit': -1, '_err': _argv_too_long_text() if too_long else _describe(exc)})
        except Exception as exc:
            post({'_exit': -1, '_err': _describe(exc)})
        finally:
            if watchdog:
                watchdog.cancel()
            if proc:
                _quietly(_terminate_if_running, proc)
            # Removed here, not by the reader: this thread always finishes, even when the tab was
            # closed and nobody drains the queue any more.
            if prompt_path:
                _quietly(os.unlink, prompt_path)
            post(finished)

    # -- when a turn produced no text ------------------------------------------------------
    @staticmethod
    def _vot_chu(chan: dict) -> str:
        """Text salvaged from events `_doi_su_kien` did not recognise.

        Only reached when the normal path came back empty, so nothing is counted twice. A stray
        log line shown by mistake is obvious to the user; an empty box leads nowhere. Fragments
        salvaged during the stream come first (the raw buffer is capped and the answer is at the
        end); re-parsing raw lines serves callers that build `chan` by hand, like
        `kiem_tra_nhanh` with its single JSON object.
        """
        salvaged = [piece for piece in chan.get('vot') or [] if str(piece).strip()]
        if not salvaged:
            for line in list(chan.get('raw') or []) + list(chan.get('duoi') or []):
                try:
                    parsed = json.loads(line)
                except Exception:
                    continue
                salvaged.extend(_salvage_text(parsed))
        return '\n'.join(salvaged).strip()

    @staticmethod
    def _loi_trong(chan: dict) -> str:
        """Error for a turn with no text, stating what was actually seen.

        "Printed nothing" and "printed a lot Naota could not read" need different fixes, so the
        message tells them apart and shows the first and LAST raw line (the answer, if any, is at
        the end; the first line is always the tool listing).
        """
        lines = _chan_dong(chan)
        count = int(chan.get('so_dong') or 0) or len(lines)
        exit_code = chan.get('ma_thoat')
        if count:
            vi = [
                f'Grok CLI in ra {count} dòng nhưng Naota không nhận ra loại sự kiện nào là câu trả lời'
            ]
            en = [
                f'Grok CLI printed {count} lines but Naota recognized no event type as the answer'
            ]
            types = sorted(t for t in chan.get('loai') or [] if t)
            if types:
                seen = ', '.join(types[:12])
                vi.append(f' (thấy: {seen})')
                en.append(f' (seen: {seen})')
            vi.append('.')
            en.append('.')
            if lines:
                vi.append('\nDòng đầu: ' + lines[0][:250])
                en.append('\nFirst line: ' + lines[0][:250])
            if len(lines) > 1:
                vi.append('\nDòng cuối: ' + lines[-1][:400])
                en.append('\nLast line: ' + lines[-1][:400])
        else:
            vi = [f'Grok CLI chạy xong (mã thoát {exit_code}) nhưng KHÔNG in ra gì cả']
            en = [f'Grok CLI finished (exit code {exit_code}) but printed NOTHING']
            if chan.get('lan_hai'):
                vi.append(', kể cả khi thử lại với prompt đưa thẳng qua dòng lệnh')
                en.append(', even when retried with the prompt passed directly on the command line')
            vi.append(
                '. Thử chạy tay trên máy chủ để xem nó nói gì:\n'
                '`grok -p "chào" --output-format streaming-json`'
            )
            en.append(
                '. Try running it by hand on the server to see what it says:\n'
                '`grok -p "hello" --output-format streaming-json`'
            )
        stderr_text = chan.get('stderr')
        if stderr_text:
            vi.append('\nCLI báo ở stderr: ' + stderr_text[:300])
            en.append('\nCLI stderr: ' + stderr_text[:300])
        flags = chan.get('args')
        if flags:
            vi.append('\nCờ đã truyền: ' + ' '.join(flags))
            en.append('\nFlags passed: ' + ' '.join(flags))
        return localefmt.chu(''.join(vi), ''.join(en))

    # -- event translation -----------------------------------------------------------------
    @staticmethod
    def _lay(ev: dict, *ten, default=''):
        """First non-empty value among several plausible key names.

        The stream's field names are not documented key by key and the CLI changes often. A
        wrong guess about a tool label costs a label; missing the answer text costs the turn.
        """
        return next((ev[k] for k in ten if ev.get(k) not in (None, '')), default)

    def _remember_session(self, ev: dict) -> None:
        # The id may ride on several event types; any of them will do for the next `--resume`.
        session = str(self._lay(ev, 'sessionId', 'session_id') or '').strip()
        meta = ev.get('metadata')
        if not session and isinstance(meta, dict):
            session = str(meta.get('sessionId') or meta.get('session_id') or '').strip()
        if session:
            self.session_id = session

    @staticmethod
    def _exit_events(ev: dict) -> list:
        message = str(ev.get('_err') or '').strip()
        if ev.get('_exit') == 0 and not message:
            return []
        if _looks_signed_out(message):
            message = localefmt.chu(
                'Grok CLI chưa đăng nhập. Mở trang Models bấm "Đăng nhập", '
                'hoặc chạy `grok login --device-auth` trong terminal.',
                'Grok CLI is not signed in. Open the Models page and click "Sign in", '
                'or run `grok login --device-auth` in a terminal.',
            )
            return [{'type': 'error', 'content': message}]
        if not message:
            message = localefmt.chu(
                f'Grok CLI thoát với mã {ev.get("_exit")}.',
                f'Grok CLI exited with code {ev.get("_exit")}.',
            )
        return [{'type': 'error', 'content': message[:1500]}]

    def _doi_su_kien(self, ev: dict, cac_manh: list, chan: Optional[dict] = None) -> list:
        """Translate one Grok NDJSON line into 0..n Naota events."""
        if '_raw' in ev:
            cac_manh.append(str(ev['_raw']))
            return []
        if '_exit' in ev:
            return self._exit_events(ev)

        kind = str(ev.get('type') or '')
        if chan is not None and kind:
            seen = chan.setdefault('loai', set())
            if len(seen) < _MAX_EVENT_TYPES:
                seen.add(kind)
        self._remember_session(ev)

        if kind == 'text':
            # `data` first: that is the key measured on a real machine. Reading only text/content
            # once turned every correct answer into an empty box.
            cac_manh.append(str(self._lay(ev, 'data', 'text', 'content', 'delta', 'value')))
            return []
        if kind == 'thought':
            return []  # internal reasoning, never part of the answer
        call_id = str(self._lay(ev, 'id', 'tool_call_id', 'toolCallId'))
        if kind == 'tool_call':
            return [
                {
                    'type': 'tool_call',
                    'name': str(self._lay(ev, 'name', 'tool_name', 'tool')),
                    'id': call_id,
                    'input': self._lay(ev, 'input', 'parameters', 'arguments', default={}),
                }
            ]
        if kind == 'tool_call_update':
            state = str(self._lay(ev, 'status', 'state'))
            if state not in _DONE_STATUSES:
                return []  # progress of a running tool, not its result
            output = str(self._lay(ev, 'output', 'result', 'content'))
            return [
                {'type': 'tool_result', 'id': call_id, 'status': state, 'content': output[:2000]}
            ]
        usage = ev.get('usage')
        if kind == 'usage':
            # The real stream nests the numbers: {"type":"usage","usage":{...}}.
            return [self._usage(usage if isinstance(usage, dict) else ev)]
        if kind == 'end':
            events = [self._usage(usage)] if isinstance(usage, dict) else []
            # Some builds put the whole answer in the end event. It goes to the salvage pile, used
            # only if no `text` events came.
            _keep_salvage(chan, ev)
            reason = str(self._lay(ev, 'stopReason', 'stop_reason'))
            if reason in ('error', 'max_turns'):
                detail = str(self._lay(ev, 'error', 'message'))
                events.append(
                    {
                        'type': 'error',
                        'content': detail
                        or localefmt.chu(
                            f'Grok CLI kết thúc sớm ({reason}).',
                            f'Grok CLI ended early ({reason}).',
                        ),
                    }
                )
            return events
        if kind == 'error':
            detail = str(self._lay(ev, 'message', 'error', 'content'))
            return [
                {
                    'type': 'error',
                    'content': detail or localefmt.chu('Grok CLI lỗi.', 'Grok CLI error.'),
                }
            ]
        # Unknown type: never treated as the answer on the main path (every turn would carry junk),
        # but its text is salvaged now, while the line is at hand. The raw buffer is capped and the
        # answer sits at the end, exactly where an older cap cut it off.
        _keep_salvage(chan, ev)
        return []

    @staticmethod
    def _usage(u: dict) -> dict:
        """Token counts of a turn, using the real stream's key names and the older guesses.

        Real sample: {"input_tokens":9028,"output_tokens":54,"cache_read_input_tokens":4352,
        "reasoning_tokens":32,"total_tokens":13434}
        """

        def pick(*keys):
            return next((u.get(k) for k in keys if u.get(k)), 0)

        tokens_in = int(pick('input_tokens', 'input', 'inputTokens'))
        tokens_out = int(pick('output_tokens', 'output', 'outputTokens'))
        cached = int(pick('cache_read_input_tokens', 'cache_read', 'cacheRead', 'cached'))
        total = int(pick('total_tokens', 'total') or (tokens_in + tokens_out))
        return {
            'type': 'usage',
            'input_tokens': tokens_in,
            'output_tokens': tokens_out,
            'total_tokens': total,
            'cached': cached,
        }


def _write_prompt_file(text: str) -> Optional[str]:
    """Put the prompt in a temp file for `--prompt-file`; None when that fails."""
    try:
        handle, path = tempfile.mkstemp(prefix='naota-grok-', suffix='.txt')
        with os.fdopen(handle, 'w', encoding='utf-8') as out:
            out.write(text)
        return path
    except Exception:
        return None


def _record_line(diag: dict, line: str) -> None:
    diag['so_dong'] += 1
    clipped = line[:1000]
    if len(diag['raw']) < _CHAN_DAU_TOI_DA:
        diag['raw'].append(clipped)
    else:
        diag['duoi'].append(clipped)


def _terminate_if_running(proc) -> None:
    if proc.poll() is None:
        proc.terminate()


def _describe(exc: BaseException) -> str:
    return f'{type(exc).__name__}: {exc}'


def _timeout_text(cap: float) -> str:
    seconds = int(cap)
    return localefmt.chu(
        f'Grok CLI chạy quá {seconds}s nên bị cắt. Nếu việc thật sự dài thì nâng biến môi '
        'trường NAOTA_GROK_TIMEOUT, hoặc đặt 0 để bỏ trần.',
        f'Grok CLI ran over {seconds}s and was cut off. If the job really is long, raise the '
        'environment variable NAOTA_GROK_TIMEOUT, or set it to 0 for no cap.',
    )


def _argv_too_long_text() -> str:
    # Only on builds without --prompt-file, where the prompt falls back to argv: there is no other
    # route, so say what the user can do instead of "Argument list too long".
    return localefmt.chu(
        'Hội thoại đã quá dài so với trần dòng lệnh của hệ điều hành, mà bản '
        'Grok CLI trên máy này chưa có `--prompt-file` để đi đường khác. '
        'Nâng cấp Grok CLI (' + lenh_cai() + ') hoặc mở một hội thoại mới.',
        "The conversation is longer than the operating system's command-line limit, and the "
        'Grok CLI on this machine has no `--prompt-file` to take another route. '
        'Upgrade Grok CLI (' + lenh_cai() + ') or start a new conversation.',
    )


# ----------------------------------------------------------------------------------------------
def kiem_tra_nhanh(timeout: float = 30.0) -> dict:
    """Run one tiny real turn to learn whether the CLI and the sign-in actually work.

    auth.json survives an expired token with a broken refresh, and Grok Build access belongs to
    the PLAN, not the binary, so "can it chat" is only answered by chatting.
    """
    binary = find_grok_cli()
    if not binary:
        return {'ok': False, 'error': _not_installed_text()}
    argv = [binary, *permission_cho_mode('suggest')]
    if co_co('--output-format'):
        argv.extend(['--output-format', 'json'])
    if co_co('--no-auto-update'):
        argv.append('--no-auto-update')
    argv.extend(['-p', 'Trả lời đúng một chữ: ok'])
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
            creationflags=_no_window(),
            env=_grok_env(),
            cwd=str(Path.home()),
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return {
            'ok': False,
            'error': localefmt.chu(
                'Grok CLI không trả lời kịp.', 'Grok CLI did not answer in time.'
            ),
        }
    except Exception as exc:
        return {'ok': False, 'error': _describe(exc)}
    if done.returncode != 0:
        return {'ok': False, 'error': _quick_check_error(done)}
    printed = (done.stdout or '').strip()
    try:
        parsed = json.loads(printed or '{}')
    except json.JSONDecodeError:
        # Not JSON but some text: an old build without --output-format. It still works.
        if printed:
            return {'ok': True, 'reply': printed[:200]}
        return {
            'ok': False,
            'error': localefmt.chu(
                'Grok CLI thoát 0 nhưng không in ra gì cả. Thử chạy tay trên máy chủ: '
                '`grok -p "chào" --output-format json`',
                'Grok CLI exited 0 but printed nothing. Try running it by hand on the server: '
                '`grok -p "hello" --output-format json`',
            ),
        }
    # A different JSON shape: salvage before giving up, and when giving up show the raw output
    # instead of reporting "usable" while chats come back empty.
    reply = str(parsed.get('text') or parsed.get('response') or '').strip()
    reply = reply or GrokCLI._vot_chu({'raw': [printed]}).strip()
    if reply:
        return {'ok': True, 'reply': reply[:200]}
    return {
        'ok': False,
        'error': localefmt.chu(
            'Grok CLI chạy xong nhưng Naota không đọc ra câu trả lời trong thứ nó in ra. '
            'Nguyên văn: ' + printed[:300],
            'Grok CLI finished but Naota could not read an answer from its output. '
            'Raw output: ' + printed[:300],
        ),
    }


def _quick_check_error(done) -> str:
    said = (done.stderr or done.stdout or '').strip()
    lowered = said.lower()
    if _looks_signed_out(said):
        said = localefmt.chu(
            'Chưa đăng nhập. Bấm "Đăng nhập" trên thẻ này, hoặc chạy `grok login --device-auth`.',
            'Not signed in. Click "Sign in" on this card, or run `grok login --device-auth`.',
        )
    elif any(s in lowered for s in ('subscription', 'not eligible', 'forbidden')):
        said = localefmt.chu(
            'Tài khoản đăng nhập không có quyền dùng Grok Build. Nó đi kèm gói SuperGrok '
            'hoặc X Premium+, không phải cứ có API key là chạy được.',
            'The signed-in account has no access to Grok Build. It comes with a SuperGrok '
            'or X Premium+ plan; an API key alone is not enough.',
        )
    return said[:400] or localefmt.chu(
        f'Thoát mã {done.returncode}', f'Exit code {done.returncode}'
    )
