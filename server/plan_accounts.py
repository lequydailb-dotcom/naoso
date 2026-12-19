"""More than one account behind a subscription plan card (ChatGPT via Codex, Grok Build, Claude Code, Antigravity).

Spec: model-routing-spec sections 2.2 and 6.3.

Account 1 ("main") is simply the login the machine already has in `~/.codex`, `~/.grok` or `~/.claude`. Nothing about
it is moved, so a machine with a single account runs exactly as it did before this module existed. Every additional
account gets a private config folder at `STATE_DIR/accounts/<id>/<kind>/`; a run on that account points the CLI there
through `CODEX_HOME`, `GROK_HOME` or `CLAUDE_CONFIG_DIR`, and the CLI stores and refreshes its own login inside it.

Choosing an account is sequential. The first account that is switched on, signed in and not resting runs. When it
runs out of quota it rests (model_routing.mark_rest) and the next one takes over; once a rested account's reset time
has passed it is first in line again. A card uses all of its accounts before the next card in the usage order is
tried. Chat turns, background work, team turns and workflow steps all choose this way. (Team turns and workflow steps
only since 10/11/2026: before that they always used account 1, so a team kept replying "You've hit your weekly limit"
while another account on the same card still had quota.) The ChatGPT model list asks that same account (`current`),
so the model picker lists what the answering account can actually use.

Limits of an extra account, which the guide also spells out: the plan usage meters, image generation and the ChatGPT
paths that go over plain HTTP (chat without tools, bots) still use account 1. ChatGPT Live calls do rotate, since each
account gets its own Codex app-server (codex_realtime) and a call that runs dry rests that account. A conversation that
changes account cannot resume the other account's CLI thread, so that turn opens a new thread and rebuilds the history
(the normal resume fallback).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from contextlib import suppress
from pathlib import Path

import config as cfgmod
import model_routing
import plan_ban

MAIN = 'main'
# Provider id -> the CLI family whose config folder an account owns.
KIND = {
    'openai-oauth': 'codex',
    'grok-cli': 'grok',
    'anthropic-cli': 'claude',
    'antigravity-cli': 'agy',
}
# CLI family -> the environment variable that moves its config folder.
ENV = {'codex': 'CODEX_HOME', 'grok': 'GROK_HOME', 'claude': 'CLAUDE_CONFIG_DIR', 'agy': 'HOME'}

# Antigravity rotation. `agy` normally keeps a single Google login per machine in the OS keyring, so an extra account
# cannot just be handed its own folder. On Linux, setting GEMINI_FORCE_FILE_STORAGE=true makes it write the token to a
# file under its HOME instead (~/.gemini/antigravity-cli/); community multi-account tools for agy depend on exactly
# that. An extra account therefore runs `agy` with its own HOME plus that variable. macOS and Windows still allow one
# keyring login per machine, so the card only offers extra Google accounts on Linux (VPS, Docker). This has NOT been
# tried against a real `agy` here (no binary was available when it was built); the owner verifies it on a VPS first.
AGY_FILE_STORAGE = 'GEMINI_FORCE_FILE_STORAGE'
_AGY_TOKEN_SUBDIR = ('.gemini', 'antigravity-cli')

# Settings copied from account 1 into an extra account before every run, so both see the same configuration and MCP
# servers: Codex `config.toml` plus Naota's hub profile, Grok `config.toml`, Claude `settings.json`, and the MCP files
# agy reads from HOME (Naota's hub). Logins and history are never part of this.
_COPIED_FROM_MAIN = {
    'codex': ('*.toml',),
    'grok': ('config.toml',),
    'claude': ('settings.json',),
    'agy': ('.gemini/config/mcp_config.json', '.gemini/antigravity-cli/mcp_config.json'),
}
# Credential files that must never be copied between accounts.
_LOGIN_FILES = ('auth.json', '.credentials.json')
# Claude Code stores user-scope MCP servers (added with `--scope user`) in `.claude.json`, which sits BESIDE the config
# folder together with the login's account data; only its `mcpServers` entry is carried across (_share_claude_mcp).
_SIGNED_IN_MARK = '.naota-signed-in'
# Since 2026-11-22 (owner's request) an extra Claude account signs in with a long-lived `claude setup-token` token, the
# same way account 1 can (claude_auth.TOKEN), so its login never lapses in the middle of work. The token is stored
# encrypted inside the account's own folder and disappears with it when the account is removed.
_CLAUDE_TOKEN = '.naota-claude-token.json'


def _kind(provider: str) -> str:
    return KIND[provider]


def available(provider: str) -> bool:
    """Whether this machine can hold extra accounts for the card. Only Antigravity is limited (Linux only, see
    AGY_FILE_STORAGE); every other plan card works everywhere."""
    if provider == 'antigravity-cli':
        return sys.platform.startswith('linux')
    return provider in KIND


def supported(provider: str) -> bool:
    return provider in KIND and available(provider)


def _home_dir() -> Path:
    value = os.environ.get('USERPROFILE' if os.name == 'nt' else 'HOME')
    return Path(value) if value else Path.home()


def default_home(provider: str) -> Path:
    """Account 1's folder: where the CLI keeps the login the machine already has."""
    kind = _kind(provider)
    override = (os.environ.get(ENV[kind]) or '').strip()
    if override:
        return Path(override).expanduser()
    if kind == 'agy':
        return _home_dir()
    folder_name = {'codex': '.codex', 'grok': '.grok'}.get(kind, '.claude')
    return _home_dir() / folder_name


def root() -> Path:
    return Path(cfgmod.STATE_DIR) / 'accounts'


def _safe_id(account_id: str) -> str:
    return ''.join(ch for ch in str(account_id) if ch.isalnum() or ch in '_-')[:40]


def home(provider: str, account_id: str, create: bool = True):
    """The config folder of an extra account, or None for account 1 (which uses the CLI's own default)."""
    is_extra = supported(provider) and account_id and account_id != MAIN
    safe = _safe_id(account_id) if is_extra else ''
    if safe == '':
        return None
    folder = root() / safe / _kind(provider)
    if create and not _make_private_folder(folder):
        return None
    return folder


def _make_private_folder(folder: Path) -> bool:
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    _owner_only(folder)
    return True


def _owner_only(folder: Path) -> None:
    """Restrict an account folder, and the folders above it up to `root()`, to the user running Naota.

    The folder holds that account's login (a Codex `auth.json`, a Google token file) and `mkdir` leaves it readable to
    every user on the machine. Windows has no such permission bits, so this does nothing there. Best effort."""
    if os.name == 'nt':
        return
    top = root()
    for candidate in (folder, folder.parent, top):
        with suppress(OSError):
            if candidate == top or top in candidate.parents:
                os.chmod(candidate, 0o700)


def _extra_kind(provider: str, folder):
    """The CLI family when `folder` is an extra account's folder on a supported card, else None (account 1)."""
    return _kind(provider) if folder and supported(provider) else None


def env_for(provider: str, folder) -> dict:
    """Environment variables that send the CLI to an account's folder; {} for account 1."""
    kind = _extra_kind(provider, folder)
    if kind is None:
        return {}
    if kind == 'agy':
        return {'HOME': str(folder), AGY_FILE_STORAGE: 'true'}
    return {ENV[kind]: str(folder)}


def _copy_if_newer(source: Path, target: Path) -> None:
    # A folder that cannot be made raises before any copy, so nothing is copied then.
    with suppress(OSError):
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists() or source.stat().st_mtime > target.stat().st_mtime:
            shutil.copy2(source, target)


def prepare(provider: str, folder) -> None:
    """Bring account 1's shared settings into an extra account's folder whenever they are newer. Best effort."""
    kind = _extra_kind(provider, folder)
    if kind is None:
        return
    main_home = default_home(provider)
    for pattern in _COPIED_FROM_MAIN[kind]:
        matches = []
        with suppress(OSError):
            matches = list(main_home.glob(pattern))
        for source in matches:
            if not source.is_file() or source.name in _LOGIN_FILES:
                continue
            # agy's files keep their path under HOME; for the others the folder is flat.
            relative = source.relative_to(main_home) if kind == 'agy' else source.name
            _copy_if_newer(source, Path(folder) / relative)
    if kind == 'claude':
        _share_claude_mcp(main_home, Path(folder))


def _json_dict(path: Path):
    """The JSON object stored at `path`, or None when the file is missing or unreadable, is not JSON, or holds
    something other than an object. An empty document (null, 0, "") reads as {}."""
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not data:
        return {}
    return data if isinstance(data, dict) else None


def _share_claude_mcp(src_home: Path, folder: Path) -> None:
    """Put account 1's user-scope MCP servers into an extra Claude account's `.claude.json`, leaving everything else in
    that file (the account's own data) as it is. Best effort."""
    inside = src_home / '.claude.json'
    source = inside if inside.is_file() else src_home.parent / '.claude.json'
    servers = (_json_dict(source) or {}).get('mcpServers')
    if not isinstance(servers, dict):
        return
    target = folder / '.claude.json'
    with suppress(OSError, ValueError):
        data = json.loads(target.read_text(encoding='utf-8')) if target.is_file() else {}
        if isinstance(data, dict) and data.get('mcpServers') != servers:
            data['mcpServers'] = servers
            target.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')


def mark_signed_in(provider: str, folder) -> None:
    """Note that Naota watched this account complete its sign-in. Needed for Claude on macOS, where the token lives in
    the Keychain and nothing in the folder shows the login."""
    if not folder:
        return
    record = json.dumps({'provider': provider, 'at': time.time()})
    with suppress(OSError):
        (Path(folder) / _SIGNED_IN_MARK).write_text(record, encoding='utf-8')


def claude_token(folder) -> str:
    """The long-lived token an extra Claude account signed in with; "" when there is none or it cannot be read."""
    record = _json_dict(Path(folder) / _CLAUDE_TOKEN) if folder else None
    if record is None:
        return ''
    import secrets_store

    try:
        return str(secrets_store.decrypt(record.get('token') or '') or '').strip()
    except (OSError, ValueError, AttributeError):
        return ''


def save_claude_token(folder, token: str) -> bool:
    """Store an extra Claude account's token, encrypted, in its folder and readable only by this user. True on
    success."""
    if not folder or not token:
        return False
    import secrets_store

    target = Path(folder) / _CLAUDE_TOKEN
    staging = target.with_name(target.name + '.tmp')
    try:
        record = {'token': secrets_store.encrypt(str(token).strip()), 'at': int(time.time())}
        staging.write_text(json.dumps(record), encoding='utf-8')
        with suppress(OSError):
            os.chmod(staging, 0o600)
        os.replace(staging, target)
    except OSError:
        return False
    return True


def claude_token_info(folder, now: float = None) -> dict:
    """What the card shows about an extra account's token (never the token itself): whether it is set, and when it
    expires."""
    if not claude_token(folder):
        return {}
    record = _json_dict(Path(folder) / _CLAUDE_TOKEN) or {}
    try:
        saved_at = float(record.get('at') or 0)
    except ValueError:
        saved_at = 0.0
    import claude_auth

    info = {'token_set': True}
    if not saved_at:
        return info
    moment = time.time() if now is None else now
    expires = saved_at + claude_auth.TOKEN_DAYS * 86400
    info.update(
        token_expires_at=int(expires),
        token_days_left=claude_auth.token_days_left(expires, moment),
        token_expired=expires <= moment,
    )
    return info


def _codex_signed_in(folder: Path) -> bool:
    tokens = (_json_dict(folder / 'auth.json') or {}).get('tokens') or {}
    if not isinstance(tokens, dict):
        return False
    return bool(tokens.get('access_token') or tokens.get('refresh_token'))


def _grok_signed_in(folder: Path) -> bool:
    try:
        import grok_cli

        return bool(grok_cli.auth_status(home=folder).get('connected'))
    except Exception:  # noqa: BLE001
        return False


def _claude_signed_in(folder: Path) -> bool:
    if claude_token(folder) or (folder / '.credentials.json').exists():
        return True
    # Only macOS hides the Claude token in the Keychain where no file can show it. Anywhere else a missing credentials
    # file means the account is signed out, whatever Naota noted earlier.
    return sys.platform == 'darwin' and (folder / _SIGNED_IN_MARK).exists()


def _folder_on_disk(provider: str, account_id: str):
    """An extra account's folder when it already exists; None for account 1 or a folder never made."""
    folder = home(provider, account_id, create=False)
    return folder if folder is not None and folder.exists() else None


def _agy_signed_in(folder: Path) -> bool:
    return bool(agy_token_file(folder))


_SIGN_IN_CHECKS = {
    'codex': _codex_signed_in,
    'grok': _grok_signed_in,
    'agy': _agy_signed_in,
    'claude': _claude_signed_in,
}


def signed_in(provider: str, account_id: str) -> bool:
    """Whether an account is able to run. Account 1 always counts: its own card already reports when it is not."""
    if account_id == MAIN:
        return True
    folder = _folder_on_disk(provider, account_id)
    return folder is not None and _SIGN_IN_CHECKS[_kind(provider)](folder)


def agy_token_file(folder):
    """The file in which an extra Antigravity account keeps its Google token (file storage), or None."""
    token_dir = Path(folder).joinpath(*_AGY_TOKEN_SUBDIR)
    try:
        for entry in token_dir.iterdir():
            if entry.is_file() and 'token' in entry.name.lower():
                return entry
    except OSError:
        return None
    return None


def _entry(account: dict, account_id: str) -> dict:
    return {
        'id': account_id,
        'label': str(account.get('label') or '')[:60],
        'enabled': account.get('enabled') is not False,
    }


def _main_entry() -> dict:
    return {'id': MAIN, 'label': '', 'enabled': True}


def _first_of_each(rows, wanted=lambda account_id: True) -> dict:
    """Clean entries keyed by id, in order: rows that are not dicts, have no id, repeat an earlier id, or whose id
    `wanted` turns down are skipped."""
    kept: dict = {}
    for row in rows:
        account_id = str(row.get('id') or '') if isinstance(row, dict) else ''
        if account_id and account_id not in kept and wanted(account_id):
            kept[account_id] = _entry(row, account_id)
    return kept


def accounts(m: dict, provider: str) -> list:
    """[{'id', 'label', 'enabled'}] in the owner's order. Account 1 is always included, even before a list is saved."""
    by_id = _first_of_each(((m or {}).get('accounts') or {}).get(provider) or [])
    listed = list(by_id.values())
    if MAIN not in by_id:
        listed.insert(0, _main_entry())
    return listed


def _ready(provider: str, account: dict, now) -> bool:
    return bool(
        account['enabled']
        and not model_routing.resting_until(provider, account['id'], now)
        and signed_in(provider, account['id'])
    )


def usable(m: dict, provider: str, now: float = None) -> list:
    # While an account of this card is locked by the provider, the whole card waits for the owner (plan_ban).
    paused = plan_ban.paused(provider)
    return [] if paused else [a for a in accounts(m, provider) if _ready(provider, a, now)]


def has_extra(m: dict, provider: str) -> bool:
    return any(account['id'] != MAIN for account in accounts(m, provider))


def pick(m: dict, provider: str):
    """The account a run should use right now, or None when nothing can run (all off, resting or signed out)."""
    ready = usable(m, provider)
    return ready[0] if ready else None


def fallback(m: dict, provider: str):
    """What to run when no account is usable: the first account that is switched on and signed in, even while resting
    (the provider then reports the quota itself). An account the owner switched off is never chosen; None when every
    account is off.

    While the card is paused because the provider locked one of its accounts (plan_ban), the answer is that LOCKED
    account. A caller that runs the card regardless (the last card left for a chat turn, a single background link, a
    voice call) is then turned away by the provider again, instead of reaching a healthy account on the card such as
    the owner's main one."""
    locked = plan_ban.locked(provider)
    for account in accounts(m, provider):
        if locked:
            if account['id'] in locked:
                return account
        elif account['enabled'] and signed_in(provider, account['id']):
            return account
    return None


def save(m: dict, provider: str, items: list, removed=None) -> None:
    """Store the account list (order, label, on/off).

    Only the accounts named in `removed` are deleted, together with their login folder. An account that is merely
    absent from `items` (for instance a page drawn before that account signed in) is kept and moved to the end.
    Account 1 can never be removed."""
    current_list = accounts(m, provider)
    known = {account['id'] for account in current_list}
    deleted = {str(x) for x in (removed or []) if str(x) != MAIN} & known
    by_id = _first_of_each(items or [], lambda account_id: account_id in known - deleted)
    ordered, placed = list(by_id.values()), set(by_id)
    if MAIN not in placed:
        main_now = next((dict(a) for a in current_list if a['id'] == MAIN), None)
        ordered.insert(0, main_now or _main_entry())
        placed.add(MAIN)
    # Left out by a stale page but not deleted: keep it.
    ordered.extend(
        dict(a) for a in current_list if a['id'] not in placed and a['id'] not in deleted
    )
    m.setdefault('accounts', {})[provider] = ordered
    for account_id in deleted:
        remove_folder(provider, account_id)
        model_routing.clear_rest(provider, account_id)
    # A locked account that was switched off or removed no longer holds the card back (plan_ban).
    switched_off = [a['id'] for a in ordered if not a['enabled']]
    plan_ban.forget(provider, switched_off + sorted(deleted))


def add(m: dict, provider: str, account_id: str, label: str = '') -> None:
    """Put a newly signed-in account at the END of the card's list (spec 2.2.6)."""
    listed = accounts(m, provider)
    if any(account['id'] == account_id for account in listed):
        return
    listed.append({'id': account_id, 'label': str(label or '')[:60], 'enabled': True})
    m.setdefault('accounts', {})[provider] = listed


def remove_folder(provider: str, account_id: str) -> None:
    folder = home(provider, account_id, create=False)
    if not folder:
        return
    # Remove the whole `accounts/<id>` folder when the kind folder sits directly under it.
    target = folder.parent if folder.parent.parent == root() else folder
    with suppress(OSError):
        shutil.rmtree(target, ignore_errors=True)


def _claude_identity(folder: Path, found: dict, plan_limits) -> None:
    # `.claude.json` keeps the profile Claude Code fetched for this login (no token inside).
    for candidate in plan_limits._file_claude_json(folder):
        stored = _json_dict(candidate)
        profile = (stored or {}).get('oauthAccount') or {}
        if stored is not None and isinstance(profile, dict) and profile.get('emailAddress'):
            found['email'] = str(profile['emailAddress']).strip()[:120]
            break
    found['plan'] = plan_limits.ten_goi_claude(folder, found['email'])


def _codex_identity(folder: Path, found: dict, plan_limits) -> None:
    import openai_oauth

    auth = json.loads((folder / 'auth.json').read_text(encoding='utf-8')) or {}
    tokens = auth.get('tokens') or {}
    claims = openai_oauth._decode_jwt_claims(str(tokens.get('id_token') or ''))
    found['email'] = str(claims.get('email') or '').strip()[:120]
    plan_code = (claims.get('https://api.openai.com/auth') or {}).get('chatgpt_plan_type') or ''
    found['plan'] = plan_limits.ten_goi(str(plan_code), 'codex')


def _grok_identity(folder: Path, found: dict, plan_limits) -> None:
    import grok_cli

    status = grok_cli.auth_status(home=folder)
    found['email'] = str(status.get('account') or '').strip()[:120]
    found['plan'] = plan_limits.ten_goi(str(status.get('plan') or ''), 'grok')


_IDENTITY_READERS = {'claude': _claude_identity, 'codex': _codex_identity, 'grok': _grok_identity}


def identity(provider: str, account_id: str) -> dict:
    """{'email', 'plan'} of an EXTRA account, as its own CLI recorded them in its folder ("" where unknown).

    The card's status line names the account that runs now. It used to show account 1's e-mail and plan no matter which
    account was in use, so a card running on a Max account still said "Pro" (owner's video, 10/11/2026). Account 1 is
    the card's own login, which the card reads already, so it gets {}. No CLI is started and nothing is guessed."""
    if account_id == MAIN:
        return {}
    found = {'email': '', 'plan': ''}
    folder = _folder_on_disk(provider, account_id)
    if folder is None:
        return found
    try:
        import plan_limits

        reader = _IDENTITY_READERS.get(_kind(provider))
        if reader is not None:
            reader(folder, found, plan_limits)
    except Exception as e:  # noqa: BLE001 - without a name the status line is just shorter
        print(f'[plan accounts] identity {provider}: {type(e).__name__}: {e}', file=sys.stderr)
    return found


def _main_claude_token_dates() -> dict:
    """Token dates for Claude account 1, taken from the card's own long-lived token; {} when it runs otherwise."""
    try:
        import claude_auth

        if claude_auth.che_do() != claude_auth.TOKEN:
            return {}
        info = claude_auth.token_info()
        if not (info.get('set') and info.get('expires_at')):
            return {}
        return {
            'token_set': True,
            'token_expires_at': info['expires_at'],
            'token_days_left': info.get('days_left', 0),
            'token_expired': bool(info.get('expired')),
        }
    except Exception:  # noqa: BLE001
        return {}


def view(m: dict, provider: str) -> list:
    """The rows the Models page draws for a plan card's accounts. `locked`: the provider locked it (plan_ban)."""
    locked = plan_ban.locked(provider)
    is_claude = KIND.get(provider) == 'claude'
    rows = []
    for account in accounts(m, provider):
        account_id = account['id']
        row = {
            'id': account_id,
            'label': account['label'],
            'enabled': account['enabled'],
            'main': account_id == MAIN,
            'signed_in': signed_in(provider, account_id),
            'resting_until': model_routing.resting_until(provider, account_id),
            'locked': account_id in locked,
        }
        if row['signed_in']:
            row.update(identity(provider, account_id))
        if is_claude:
            if account_id == MAIN:
                row.update(_main_claude_token_dates())
            else:
                row.update(claude_token_info(home(provider, account_id, create=False)))
        rows.append(row)
    return rows


# ---------------------------------------------------------------- pointing engines at an account


def in_use(provider: str) -> bool:
    """Whether the account list decides this provider's runs right now. False for Claude Code on an Anthropic API key:
    the key pays, so there is no plan account to choose or move on to."""
    if not supported(provider):
        return False
    if provider != 'anthropic-cli':
        return True
    try:
        import claude_auth

        return claude_auth.che_do() != claude_auth.API_KEY
    except Exception:  # noqa: BLE001
        return True


def current(m: dict, provider: str) -> str:
    """Id of the account a run on this provider uses now. MAIN when account 1 runs, when the card has no extra account,
    or when nothing can run (the turn then shows the provider's own error, as it always did).

    `apply` points engines at this account and the ChatGPT model list queries the same one, so the picker always lists
    the models of the account that will answer. Earlier the list always came from account 1: with a Free account 1
    switched off and a Plus account on, the picker offered 3 models while turns were running on Plus."""
    if not in_use(provider) or not has_extra(m, provider):
        return MAIN
    chosen = pick(m, provider) or fallback(m, provider)
    return chosen['id'] if chosen else MAIN


def _folder_for(provider: str, account_id: str):
    return home(provider, account_id) if account_id != MAIN else None


def run_env(m: dict, provider: str) -> tuple:
    """(account id, environment) for a CLI started directly (a model list, say) on the account that runs now
    (`current`). The variables send the CLI to that account's folder; {} for account 1, which runs unchanged."""
    account_id = current(m or {}, provider)
    folder = _folder_for(provider, account_id)
    prepare(provider, folder)
    return account_id, env_for(provider, folder)


def apply(engine, provider: str, m: dict):
    """Point one engine at whichever account should run now and return that account's id (see `current`)."""
    if engine is None or not in_use(provider):
        return MAIN
    account_id = current(m, provider)
    use(engine, provider, account_id)
    return account_id


def claude_env(m: dict, base_env: dict) -> dict:
    """Environment for a `claude` process that builds its own SDK options (a voice call, for example), on the Claude
    account that should run now.

    For account 1 this is `base_env` untouched (it already carries claude_auth.env_cho_cli()). An extra account gets its
    own config folder and its own long-lived token, never account 1's: once, with account 1 switched off, a voice call
    still ran on it."""
    folder = _folder_for('anthropic-cli', current(m or {}, 'anthropic-cli'))
    if not folder:
        return base_env
    # Account 1's token must not leak into another account's run; the account's own token, if any, replaces it.
    env = {k: v for k, v in base_env.items() if k != 'CLAUDE_CODE_OAUTH_TOKEN'}
    env['CLAUDE_CONFIG_DIR'] = str(folder)
    own_token = claude_token(folder)
    if own_token:
        env['CLAUDE_CODE_OAUTH_TOKEN'] = own_token
    return env


def use(engine, provider: str, account_id: str):
    """Point `engine` at one particular account. Background work builds one link per account through this."""
    folder = home(provider, account_id)
    prepare(provider, folder)
    engine.account_provider = provider
    engine.account_id = account_id
    where = str(folder) if folder else None
    kind = _kind(provider)
    if kind == 'codex':
        engine.codex_home = where
    elif kind == 'grok':
        engine.grok_home = where
    elif kind == 'agy':
        engine.agy_home = where
    else:
        _claude_use(engine, folder)
        _claude_drop_foreign_thread(engine, folder)
    return engine


_SESSION_ID_CHARS = frozenset('0123456789abcdefABCDEF-')


def _claude_thread_in(folder: Path, session_id: str) -> bool:
    """Whether a Claude config folder holds the transcript of `session_id` (projects/<cwd>/<id>.jsonl)."""
    try:
        return any(Path(folder, 'projects').glob(f'*/{session_id}.jsonl'))
    except OSError:
        return False


def _all_claude_folders() -> list:
    folders = [default_home('anthropic-cli')]
    with suppress(OSError):
        folders += [entry / 'claude' for entry in root().iterdir() if entry.is_dir()]
    return folders


def claude_thread_owner(session_id: str, folder=None):
    """Which account folder holds a Claude thread: `folder` itself when it does (None meaning account 1), the one other
    account's folder that does, or "" when none has it (Claude Code then reports it)."""
    sid = str(session_id or '')
    if not sid or len(sid) > 80 or not set(sid) <= _SESSION_ID_CHARS:
        return ''
    own_folder = Path(folder) if folder else default_home('anthropic-cli')
    if _claude_thread_in(own_folder, sid):
        return own_folder
    for other in _all_claude_folders():
        if other != own_folder and _claude_thread_in(other, sid):
            return other
    return ''


def _claude_drop_foreign_thread(engine, folder) -> None:
    """Keep a chat that moved to another Claude account from resuming the thread of the account it used before.

    Claude Code stores a thread in the config folder of the account that wrote it, so `--resume` from a different
    account finds nothing and exits with code 1 straight away. That happened when account 1 ran out and the chat moved
    to account 2: every turn died with "SDK engine: ProcessError: Command failed with exit code 1". Clearing the id here
    sends the turn down the ordinary "no thread" path, which seeds a new thread from the saved history. The id is only
    cleared on clear evidence: the transcript is in another account's folder and not in this one."""
    sid = getattr(engine, 'session_id', None)
    if not sid:
        return
    try:
        owner = claude_thread_owner(sid, folder)
        own_folder = Path(folder) if folder else default_home('anthropic-cli')
        if not owner or owner == own_folder:
            return
        engine.session_id = None
        print(
            f'[plan accounts] claude: thread {str(sid)[:8]} belongs to another account, priming a new one',
            file=sys.stderr,
        )
    except Exception as e:  # noqa: BLE001 - picking an account must never block a turn
        print(f'[plan accounts] claude thread check: {type(e).__name__}: {e}', file=sys.stderr)


def _claude_use(engine, folder) -> None:
    """Point a Claude engine at an account.

    Claude runs through claude-agent-sdk, which builds its options for each run, so the account's folder has to reach
    the environment the SDK gives the `claude` process. The engine file is pinned (improvement profile) and is not
    edited; instead the options it builds are wrapped here. An extra account that signed in with a long-lived token
    gets that token, never account 1's."""
    engine.claude_config_dir = str(folder) if folder else None
    engine.claude_account_token = claude_token(folder) if folder else ''
    # The wrapper is installed once PER INSTANCE. Background work clones the chat's engine (copy.copy) for a second
    # account, and the clone has to build options from its own attributes rather than through the original's closure.
    if getattr(engine, '_naota_wrap_owner', None) is engine:
        return
    unbound = getattr(type(engine), '_options', None)
    if unbound is None:
        return
    build_options = unbound.__get__(engine, type(engine))

    def _options(*args, **kwargs):
        options = build_options(*args, **kwargs)
        config_dir = getattr(engine, 'claude_config_dir', None)
        if not config_dir or not hasattr(options, 'env'):
            return options
        env = dict(getattr(options, 'env', None) or {}) or dict(os.environ)
        env['CLAUDE_CONFIG_DIR'] = config_dir
        # The CLI checks CLAUDE_CODE_OAUTH_TOKEN before its config folder, so account 1's long-lived token
        # (claude_auth.TOKEN) would make every extra account run on account 1's plan. Swap in the account's own.
        env.pop('CLAUDE_CODE_OAUTH_TOKEN', None)
        own_token = getattr(engine, 'claude_account_token', '') or ''
        if own_token:
            env['CLAUDE_CODE_OAUTH_TOKEN'] = own_token
        options.env = env
        return options

    engine._options = _options
    engine._naota_wrap_owner = engine
