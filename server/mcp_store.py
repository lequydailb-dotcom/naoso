"""Naota's store of MCP connections.

A connector is a template from the catalog (`mcp_catalog`); a connection is one account made from
it. Everything lives in STATE_DIR/mcp_servers.json, format version 2:

    {"version": 2, "connections": [{...}, ...]}

- A version 1 file (a flat "servers" list) is converted on first read; the original is kept as
  mcp_servers.v1.bak.json so no data is lost.
- Secrets (fields, headers, env values) are encrypted at rest through `secrets_store`.
- The legacy functions (list_servers, add_server, ..., servers_for_client, rebuild_config,
  disallowed_tools) stay so the old /mcp/* endpoints and the no-hub fallback keep working.
"""

import collections
import contextlib
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import unicodedata
import uuid
from pathlib import Path

import mcp_catalog
import localefmt
import secrets_store
import config as cfgmod
from config import STATE_DIR

# The store is written from the event loop (endpoints) and from plain threads (zalo_login), so
# every read-change-write cycle holds this lock. Re-entrant: locked functions may call each other.
_LOCK = threading.RLock()

STORE = STATE_DIR / 'mcp_servers.json'
_LEGACY_STORE = Path(__file__).parent / 'mcp_servers.json'  # where the store lived before STATE_DIR
CONFIG = Path(__file__).parent / '.mcp_config.json'

WRITE_HINTS = mcp_catalog.WRITE_HINTS  # older code imports it from here

_CUSTOM = 'custom'


def _warn(text: str) -> None:
    print(f'[mcp_store] {text}', file=sys.stderr)


def _describe(error: Exception) -> str:
    return f'{type(error).__name__}: {error}'


def _slugify(s):
    """ASCII slug of a label, at most 32 characters, 'acc' when nothing is left.

    The slug becomes part of tool names (namespace__tool, 64 characters at most), so a long shop
    name must not crowd out the tool name (see _mk_fn in mcp_client).
    """
    decomposed = unicodedata.normalize('NFD', str(s or ''))
    plain = ''.join(ch for ch in decomposed if unicodedata.category(ch) != 'Mn')
    plain = plain.replace('đ', 'd').replace('Đ', 'D')
    dashed = re.sub(r'[^a-zA-Z0-9]+', '-', plain.strip().lower()).strip('-')
    return dashed[:32].strip('-') or 'acc'


def _first_free(base, is_taken):
    """`base`, or `base-2`, `base-3`... whichever is not taken yet."""
    name, suffix = base, 2
    while is_taken(name):
        name = f'{base}-{suffix}'
        suffix += 1
    return name


def _command_text(command, args) -> str:
    """Command and arguments as one lowercase string, to recognise a server by what it runs."""
    return (str(command or '') + ' ' + ' '.join(str(arg) for arg in args)).lower()


# ---- Reading, writing and converting the store ----
def _locked(fn):
    """Run `fn` while holding the store lock."""

    def guarded(*args, **kwargs):
        with _LOCK:
            return fn(*args, **kwargs)

    guarded.__name__ = fn.__name__
    guarded.__doc__ = fn.__doc__
    return guarded


def _empty_store():
    return dict(version=2, connections=[])


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception as exc:
        _warn(f'lỗi đọc {path.name}: {exc}')
        return None


@_locked
def _load():
    source = next((path for path in (STORE, _LEGACY_STORE) if path.exists()), None)
    data = _read_json(source) if source else None
    if not data:
        return _empty_store()
    is_current = data.get('version') == 2 and 'connections' in data
    return data if is_current else _migrate_v1(data, source)


def _connection_from_v1(server, connector_id, slug):
    """A v2 connection built from one v1 server entry (keys in the order the store keeps)."""
    perm = server.get('perm')
    return dict(
        id=server.get('id') or uuid.uuid4().hex[:12],
        connector_id=connector_id,
        label=server.get('name') or connector_id,
        slug=slug,
        transport=server.get('transport') or 'http',
        url=(server.get('url') or '').strip(),
        command=(server.get('command') or '').strip(),
        args=server.get('args') or [],
        headers=secrets_store.encrypt_map(server.get('headers') or {}),
        env=secrets_store.encrypt_map(server.get('env') or {}),
        secrets=dict(),
        config=dict(),
        auth=server.get('auth') or 'header',
        enabled=bool(server.get('enabled')),
        perm=perm if perm in mcp_catalog.PERM_RANK else 'full',
        deny_tools=server.get('deny_tools') or [],
        is_default=False,
    )


def _migrate_v1(raw, src_path):
    """Turn a v1 store ({"servers": [...]}) into v2 connections, once, keeping a backup."""
    connections = []
    used = set()
    for server in raw.get('servers', []) or []:
        connector_id = mcp_catalog.match_url(server.get('url')) or _CUSTOM
        slug = _first_free(
            _slugify(server.get('name') or connector_id),
            lambda name: (connector_id, name) in used,
        )
        used.add((connector_id, slug))
        connections.append(_connection_from_v1(server, connector_id, slug))
    # The first account of each connector becomes its default.
    defaulted = set()
    for conn in connections:
        if conn['connector_id'] not in defaulted:
            conn['is_default'] = True
            defaulted.add(conn['connector_id'])
    converted = _empty_store()
    converted['connections'] = connections
    backup = src_path.with_name('mcp_servers.v1.bak.json') if src_path else None
    try:
        if backup is not None and src_path.exists():
            src_path.replace(backup)
    except Exception as exc:
        _warn(f'không backup được v1: {exc}')
    _save(converted)
    _warn(f'đã migrate {len(connections)} server v1 → connection v2')
    return converted


def _hub_on():
    try:
        return bool(cfgmod.read_settings().get('mcp', {}).get('hub', True))
    except Exception:
        return True


# Called with no argument after every save of the store (a connection added, edited, switched).
# They may run on a worker thread, so they must return quickly.
ON_SAVE: list = []


def _save(d):
    with _LOCK:
        STORE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding='utf-8')
    for listener in list(ON_SAVE):
        try:
            listener()
        except Exception as exc:  # noqa: BLE001 - a listener must never break a save
            _warn(f'on-save listener: {_describe(exc)}')
    if not _hub_on():
        rebuild_config()
        return
    # With the hub on, the fallback .mcp_config.json must not exist: it would hold decrypted
    # headers and env values in plain text next to the encrypted store.
    with contextlib.suppress(Exception):
        CONFIG.unlink()


def _find(d, cid):
    for conn in d['connections']:
        if conn.get('id') == cid:
            return conn
    return None


def _public(c):
    """A connection as the dashboard may see it: secret names listed, values left out."""
    return {
        'id': c.get('id'),
        'connector_id': c.get('connector_id', _CUSTOM),
        'name': c.get('label'),
        'label': c.get('label'),
        'slug': c.get('slug', ''),
        'transport': c.get('transport'),
        'url': c.get('url'),
        'auth': c.get('auth'),
        'enabled': bool(c.get('enabled')),
        'perm': c.get('perm') or 'full',
        'deny_tools': c.get('deny_tools') or [],
        'is_default': bool(c.get('is_default')),
        'command': c.get('command', ''),
        'args': c.get('args') or [],
        'header_keys': list((c.get('headers') or {}).keys()),
        'env_keys': list((c.get('env') or {}).keys()),
        'secret_keys': list((c.get('secrets') or {}).keys()),
    }


# ---- Connections (v2) ----
def list_connections():
    return [_public(conn) for conn in _load()['connections']]


def get_connection(cid):
    conn = _find(_load(), cid)
    return _public(conn) if conn else None


def connection_secrets(cid):
    """The decrypted secret fields of one connection, for server code only (for example oauth_mcp
    reading a bring-your-own client id and secret). Never send this to the dashboard."""
    conn = _find(_load(), cid) or {}
    return secrets_store.decrypt_map(conn.get('secrets') or {})


# Sign-in keys one Google service can lend another: an OAuth client, or a service account file
# (Sheets and Search Console both accept one). The dashboard offers a donor only when it holds a
# whole set; console.js keeps the same list as REUSE_SETS.
REUSABLE_KEY_SETS = (('client_id', 'client_secret'), ('service_account',))


def donor_connector(conn_id):
    """The catalog connector behind a connection, or None. A function so tests can replace it."""
    conn = _find(_load(), conn_id) if conn_id else None
    if not conn:
        return None
    return mcp_catalog.get(conn.get('connector_id'))


def reuse_client_fields(target_con, fields, from_cid, keys=None):
    """Fill sign-in keys from ANOTHER connection, entirely on the server.

    Google connectors can share one OAuth client, so someone who made a key for Calendar can tell
    Gmail to reuse it instead of repeating the setup. The browser only sends `reuse_from=<conn_id>`;
    the secret values never travel through it. Only keys the TARGET connector asks for are copied,
    and a value the user typed is never overwritten.

    The donor must belong to the target's key family (`mcp_catalog.key_family`); otherwise a crafted
    request could pour, say, a Meta app secret into a Google form. `keys` defaults to every key of
    `REUSABLE_KEY_SETS`, so a Search Console form can take the service account given to Sheets.
    """
    filled = dict(fields or {})
    if not from_cid:
        return filled
    family = mcp_catalog.key_family(target_con)
    if not family or mcp_catalog.key_family(donor_connector(from_cid)) != family:
        return filled
    wanted = {
        field.get('key') for field in ((target_con or {}).get('auth') or {}).get('fields', [])
    }
    donor = connection_secrets(from_cid)
    for key in keys or [key for key_set in REUSABLE_KEY_SETS for key in key_set]:
        if key in wanted and not filled.get(key) and donor.get(key):
            filled[key] = donor[key]
    return filled


def _family_of(conn):
    return mcp_catalog.key_family(mcp_catalog.get(conn.get('connector_id')))


def holds_last_key(conn_id):
    """True when this connection holds a reusable sign-in key set (REUSABLE_KEY_SETS) that no other
    connection of the same key family holds.

    Google shows a client secret or a service account key only once, when it is created. Deleting
    the last connection that holds it loses it for good, so the delete dialog warns first
    (purge.plan_connection). The values are compared here on the server; only yes or no leaves.
    """
    store = _load()
    conn = _find(store, conn_id)
    if not conn:
        return False
    family = _family_of(conn)
    if not family:
        return False
    own = connection_secrets(conn_id)
    alone = [key_set for key_set in REUSABLE_KEY_SETS if all(own.get(key) for key in key_set)]
    for other in store['connections']:
        if not alone:
            break
        if other.get('id') == conn_id or _family_of(other) != family:
            continue
        theirs = connection_secrets(other.get('id'))
        alone = [
            key_set
            for key_set in alone
            if not all(theirs.get(key) == own.get(key) for key in key_set)
        ]
    return bool(alone)


@_locked
def add_connection(connector_id, data):
    """Add one account. data: {label?, fields{}, headers{}, env{}, url?, command?, args?, transport?,
    perm?, config{}, auth?, deny_tools?}. Returns (id, None) or (None, error message)."""
    connector_id = (connector_id or _CUSTOM).strip() or _CUSTOM
    template = mcp_catalog.get(connector_id)
    if not template and connector_id != _CUSTOM:
        return None, localefmt.chu(
            f"Không có connector '{connector_id}' trong kho",
            f"There is no connector '{connector_id}' in the catalog",
        )
    if template and template.get('status') == 'soon':
        return None, localefmt.chu(
            'Connector này chưa mở (đang chờ xác minh endpoint)',
            'This connector is not open yet (waiting for endpoint verification)',
        )
    spec = template or {}
    store = _load()
    siblings = [conn for conn in store['connections'] if conn.get('connector_id') == connector_id]
    label = (data.get('label') or '').strip() or spec.get('name') or connector_id
    used_slugs = {conn['slug'] for conn in siblings}
    fields = data.get('fields') or {}
    if data.get('args') is not None:
        args = data.get('args')
    else:
        args = list(spec.get('args') or [])
    perm = data.get('perm')
    if perm not in mcp_catalog.PERM_RANK:
        perm = spec.get('default_perm') or 'full'
    # A url_template (self-hosted servers) wins over the template's fixed url.
    url = data.get('url') or mcp_catalog.build_url(template, fields) or spec.get('url') or ''
    created = {
        'id': uuid.uuid4().hex[:12],
        'connector_id': connector_id,
        'label': label,
        'slug': _first_free(_slugify(label), used_slugs.__contains__),
        'transport': data.get('transport') or spec.get('transport') or 'http',
        'url': url.strip(),
        'command': (data.get('command') or spec.get('command') or '').strip(),
        'args': args,
        'headers': secrets_store.encrypt_map(data.get('headers') or {}),
        'env': secrets_store.encrypt_map(data.get('env') or {}),
        'secrets': secrets_store.encrypt_map(fields),
        'config': data.get('config') or {},
        'auth': data.get('auth') or (spec.get('auth') or {}).get('type') or 'header',
        'enabled': True,
        'perm': perm,
        'deny_tools': data.get('deny_tools') or [],
        'is_default': not siblings,
    }
    store['connections'].append(created)
    _save(store)
    return created['id'], None


def _merge_secret_maps(conn, patch) -> bool:
    """Write the new non-empty values of fields, headers and env into `conn`, encrypted.

    An empty value keeps the old one, as the edit form promises. Returns True when a sign-in
    field (a secret) really changed value.
    """
    sign_in_changed = False
    for stored_key, patch_key in (('secrets', 'fields'), ('headers', 'headers'), ('env', 'env')):
        incoming = patch.get(patch_key)
        if not incoming:
            continue
        merged = dict(conn.get(stored_key) or {})
        for name, value in incoming.items():
            if not value:
                continue
            if stored_key == 'secrets' and secrets_store.decrypt(merged.get(name, '')) != value:
                sign_in_changed = True
            merged[name] = secrets_store.encrypt(value)
        conn[stored_key] = merged
    return sign_in_changed


@_locked
def update_connection(cid, patch):
    """Edit a connection. Secret values (fields, headers, env) are replaced only where a new value
    is given. A new label keeps the old slug, so tool names stay stable."""
    store = _load()
    conn = _find(store, cid)
    if not conn:
        return False
    for key in ('label', 'transport', 'url', 'command', 'auth'):
        value = patch.get(key)
        if value is not None:
            conn[key] = value.strip() if isinstance(value, str) else value
    if patch.get('name') is not None:  # older callers send the label as `name`
        conn['label'] = str(patch['name']).strip() or conn['label']
    if patch.get('perm') in mcp_catalog.PERM_RANK:
        conn['perm'] = patch['perm']
    for key in ('args', 'deny_tools', 'config'):
        if patch.get(key) is not None:
            conn[key] = patch[key]
    if patch.get('enabled') is not None:
        conn['enabled'] = bool(patch['enabled'])
    # `prune`: the edit form sends the FULL list of header and env names it keeps, so a missing
    # name is a row the user deleted. Without it values are only added, and a mistyped header could
    # never be removed short of deleting the whole connection.
    if patch.get('prune'):
        for key in ('headers', 'env'):
            kept = patch.get(key)
            if isinstance(kept, dict):
                current = conn.get(key) or {}
                conn[key] = {name: value for name, value in current.items() if name in kept}
    # A connector that keeps its own OAuth token holds it for the OLD account or app; once a
    # sign-in field (Google email, client id or secret) changes, that token has to go, or every
    # tool keeps answering as the previous account.
    if _merge_secret_maps(conn, patch):
        forget_cred_dir(conn)
    _save(store)
    return True


# workspace-mcp running in Docker (see resolved()). Port 8000 is the package's own default.
WORKSPACE_MCP_DOCKER_ENV = {
    'WORKSPACE_MCP_BASE_URI': 'http://0.0.0.0',
    'GOOGLE_OAUTH_REDIRECT_URI': 'http://localhost:8000/oauth2callback',
    'WORKSPACE_EXTERNAL_URL': 'http://localhost:8000',
}


def _cred_dir(conn, con=None):
    """{env, path}: the token folder of ONE connection, or None when its connector names none.

    Some connectors run their own OAuth flow and cache tokens on disk outside Naota's reach
    (workspace-mcp). A folder per connection keeps accounts from overwriting each other and gives
    Naota a way to force a new sign-in: remove the folder.
    """
    template = con or mcp_catalog.get(conn.get('connector_id'))
    declared = (template or {}).get('cred_dir') or {}
    if not declared.get('env'):
        return None
    owner = conn.get('slug') or conn.get('id') or ''
    folder = STATE_DIR / 'connector-cred' / f'{conn.get("connector_id")}-{owner}'
    return {'env': declared['env'], 'path': folder}


def forget_cred_dir(conn):
    """Delete a connection's own token folder, so the connector asks for a new sign-in next time.

    Accepts a connection dict or None. Errors are logged and swallowed: a failed cleanup must not
    block deleting the connection.
    """
    cred = _cred_dir(conn) if conn else None
    if not cred:
        return False
    try:
        if cred['path'].is_dir():
            shutil.rmtree(cred['path'])
            return True
    except OSError as exc:
        _warn(f'dọn cred dir: {exc}')
    return False


@_locked
def forget_cred_dir_by_id(cid):
    """For the 'sign in again' endpoint: keep the connection, drop only its token."""
    return forget_cred_dir(_find(_load(), cid))


@_locked
def delete_connection(cid):
    # Secret files written out for this connection (a service account JSON...) go first.
    with contextlib.suppress(Exception):
        for leftover in (STATE_DIR / 'connector-files').glob(f'{cid}-*'):
            leftover.unlink()
    store = _load()
    count_before = len(store['connections'])
    removed = _find(store, cid)
    # A token the connector keeps outside Naota goes with the connection.
    forget_cred_dir(removed)
    store['connections'] = [conn for conn in store['connections'] if conn.get('id') != cid]
    if removed and removed.get('is_default'):
        # Another account of the same connector becomes the default.
        heir = next(
            (
                conn
                for conn in store['connections']
                if conn.get('connector_id') == removed.get('connector_id')
            ),
            None,
        )
        if heir is not None:
            heir['is_default'] = True
    _save(store)
    return len(store['connections']) < count_before


@_locked
def toggle_connection(cid):
    store = _load()
    conn = _find(store, cid)
    if not conn:
        return None
    conn['enabled'] = not conn.get('enabled')
    _save(store)
    return conn['enabled']


@_locked
def set_default(cid):
    store = _load()
    chosen = _find(store, cid)
    if not chosen:
        return False
    for conn in store['connections']:
        if conn.get('connector_id') == chosen.get('connector_id'):
            conn['is_default'] = conn.get('id') == cid
    _save(store)
    return True


def _read_text(path):
    """The file's text, or None when it cannot be read."""
    try:
        return path.read_text(encoding='utf-8')
    except OSError:
        return None


NOTEBOOKLM_ENV = 'NOTEBOOKLM_AUTH_JSON'
NOTEBOOKLM_MARK = '.naota-paste.sha256'


def notebooklm_session_file(env: dict, home: str) -> bool:
    """Turn a pasted NotebookLM session into the session file the library keeps up to date.

    notebooklm-py reads `NOTEBOOKLM_AUTH_JSON` before any file and never writes to it, so the
    cookies Google rotates were lost and the connection signed out after a few hours. The paste is
    written to `<HOME>/.notebooklm/profiles/default/storage_state.json` (inside the connection's own
    HOME; file 0600, folders 0700) and the env value is dropped, so the library reads the file and
    stores rotated cookies in it. The file is rewritten only for a NEW paste (its hash differs from
    the one kept beside it), never over newer cookies the library saved. `NAOTA_NOTEBOOKLM_PASTE`
    carries a hash prefix, so a new paste changes the spawn spec and restarts the server. On an
    error the env value stays as it was. Returns True when the file is in use.
    """
    pasted = str((env or {}).get(NOTEBOOKLM_ENV) or '')
    if not (pasted.strip() and home):
        return False
    try:
        digest = hashlib.sha256(pasted.encode('utf-8')).hexdigest()
        base = Path(home) / '.notebooklm'
        profile = base / 'profiles' / 'default'
        profile.mkdir(parents=True, exist_ok=True)
        for folder in (base, profile.parent, profile):
            with contextlib.suppress(OSError):
                os.chmod(folder, 0o700)
        session = profile / 'storage_state.json'
        marker = profile / NOTEBOOKLM_MARK
        known_digest = (_read_text(marker) or '').strip()
        if known_digest != digest or not session.is_file():
            staging = profile / '.storage_state.json.naota-tmp'
            handle = os.open(str(staging), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(handle, 'w', encoding='utf-8') as out:
                out.write(pasted)
            os.replace(staging, session)
            marker.write_text(digest, encoding='utf-8')
        env.pop(NOTEBOOKLM_ENV, None)
        env['NAOTA_NOTEBOOKLM_PASTE'] = digest[:12]
        return True
    except OSError as exc:
        _warn(f'notebooklm session file: {_describe(exc)}')
        return False


# ---- Spawn specs for the hub (real secrets inside) ----
def _write_private_file(name: str, content: str) -> Path:
    """Write `content` to STATE_DIR/connector-files/<name> (0600) unless it is already there."""
    folder = STATE_DIR / 'connector-files'
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    if _read_text(target) != content:
        target.write_text(content, encoding='utf-8')
        with contextlib.suppress(Exception):
            os.chmod(target, 0o600)
    return target


def _launch_command(conn, template):
    """The command and arguments to run for a connection.

    A connection stores the command it was created with, so a catalog update (a new official
    package, an added fix flag) would never reach older connections. The catalog's `lenh_cu`
    lists the default commands it once shipped: a connection still running exactly one of them
    gets the current command, while a command the user edited matches none and is kept.
    """
    command = conn.get('command', '')
    args = list(conn.get('args') or [])
    for retired in (template or {}).get('lenh_cu') or []:
        same = retired.get('command') == command and list(retired.get('args') or []) == args
        if same and template.get('command'):
            return template['command'], list(template.get('args') or [])
    return command, args


def _add_playwright_env(env, args):
    # Playwright MCP must know where Naota downloaded the browser, and on a Linux server it has to
    # drive Chromium (a Debian container has no Google Chrome, and its error says nothing useful).
    try:
        import optional_tools

        for key, value in optional_tools.env_playwright().items():
            env.setdefault(key, value)
        # The MCP and Naota's download button use different Playwright versions that expect
        # different browser builds, so point at the executable file itself.
        for key, value in optional_tools.executable_env(env, args).items():
            env.setdefault(key, value)
    except Exception as exc:
        _warn(f'env playwright: {_describe(exc)}')


def _add_workspace_docker_env(env):
    # In Docker the OAuth callback of workspace-mcp would listen on the container's own loopback,
    # which the browser on the host never reaches. Listen on every address and keep the redirect
    # at http://localhost:8000 (a desktop OAuth client accepts any loopback port);
    # docker-compose.google.yml publishes that port on the host's loopback only.
    try:
        import deploy_info

        if deploy_info.deploy_mode() == 'docker':
            for key, value in WORKSPACE_MCP_DOCKER_ENV.items():
                env.setdefault(key, value)
    except Exception as exc:  # noqa: BLE001
        _warn(f'env workspace-mcp: {_describe(exc)}')


def _add_field_files(env, conn, template, secrets):
    # Fields marked as files (a Google service account JSON...) are pasted when connecting and
    # kept encrypted; the child process gets them as a private file named by an env variable.
    for field in ((template or {}).get('auth') or {}).get('fields') or []:
        if not (field.get('file') and field.get('env') and field.get('key')):
            continue
        content = secrets.get(field['key'], '')
        if not content:
            continue
        try:
            name = f'{conn["id"]}-{field["key"]}{field.get("file_ext", ".json")}'
            env[field['env']] = str(_write_private_file(name, content))
        except Exception as exc:
            _warn(f'field file {field["key"]}: {exc}')


def _add_oauth_file(env, conn, template):
    # A stdio connector signed in with OAuth (google-ads...): the token lives in oauth_mcp but the
    # process only reads credentials from a file named in an env variable. A file the user pasted
    # by hand (above) wins.
    spec = (template or {}).get('oauth_file') or {}
    if not (spec.get('env') and spec.get('format')) or env.get(spec['env']):
        return
    try:
        import oauth_mcp  # imported here: oauth_mcp imports this module at load time

        blob = oauth_mcp.credentials_file(conn['id'], spec['format'])
        if blob:
            name = f'{conn["id"]}-oauth{spec.get("ext", ".json")}'
            env[spec['env']] = str(_write_private_file(name, blob))
    except Exception as exc:
        _warn(f'oauth file {conn["id"]}: {exc}')


def _add_oauth_env(env, conn, template):
    # The same bridge for a stdio server that reads its sign-in from variables (Stape's Tag
    # Manager MCP: GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REFRESH_TOKEN). Values the
    # connection set by hand win.
    mapping = (template or {}).get('oauth_env') or {}
    if not mapping:
        return
    try:
        import oauth_mcp  # imported here: oauth_mcp imports this module at load time

        for key, value in oauth_mcp.credentials_env(conn['id'], mapping).items():
            env.setdefault(key, value)
    except Exception as exc:
        _warn(f'oauth env {conn["id"]}: {_describe(exc)}')


def _add_zalo_push_env(env, conn):
    # naota-zalo wakes Naota when a message arrives, so the read loop need not poll. Set here and
    # not where the loop builds its spec: a session is identified by its env, and every caller of
    # the connection (read loop, hub tools, health check) must pass the same one.
    try:
        import zalo_push

        for key, value in zalo_push.env_for(conn['id']).items():
            env.setdefault(key, value)
    except Exception as exc:  # noqa: BLE001 - without it the account is simply polled
        _warn(f'zalo push env {conn["id"]}: {_describe(exc)}')


def _spawn_env(conn, template, secrets, command, args):
    """Environment variables for the connection's server process, in order of precedence."""
    env = secrets_store.decrypt_map(conn.get('env') or {})
    if template:
        for key, value in mcp_catalog.build_env(template, secrets).items():
            env.setdefault(key, value)
    # Recognised by command rather than id, so a copy from a store pack or one added by hand is
    # treated the same way.
    launch = _command_text(command, args)
    if 'playwright' in launch:
        _add_playwright_env(env, args)
    if 'workspace-mcp' in launch:
        _add_workspace_docker_env(env)
    # Connectors that cache their OAuth token outside Naota (workspace-mcp keeps it under
    # ~/.google_workspace_mcp/credentials) get a folder per connection. With one shared folder,
    # deleting and re-adding a connection reused the same token, so a token missing a scope stayed
    # missing however often the user reconnected. Per connection, deleting the folder makes the
    # next tool call open Google's sign-in again with the current scopes.
    cred = _cred_dir(conn, template)
    if cred:
        try:
            cred['path'].mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            _warn(f'cred dir {cred["path"]}: {exc}')
        env.setdefault(cred['env'], str(cred['path']))
    if (template or {}).get('isolate_home'):
        # Tools like zalo-agent-cli keep the active account per home folder, so every connection
        # gets its own home and several accounts can run side by side.
        home = (conn.get('config') or {}).get('home_dir') or str(
            STATE_DIR / 'connector-home' / f'{conn["connector_id"]}-{conn.get("slug")}'
        )
        env.setdefault('HOME', home)
        env.setdefault('USERPROFILE', home)
        # NotebookLM keeps Google's rotated cookies only in a session file, so a session passed
        # in the env died a few hours after each start.
        if 'notebooklm-mcp' in launch:
            notebooklm_session_file(env, env.get('HOME') or home)
    _add_field_files(env, conn, template, secrets)
    _add_oauth_file(env, conn, template)
    _add_oauth_env(env, conn, template)
    if conn.get('connector_id') == 'zalo' and (conn.get('transport') or 'http') == 'stdio':
        _add_zalo_push_env(env, conn)
    return env


def resolved(enabled_only=True):
    """Every connection in FULL, real decrypted secrets included, for the hub and server clients.
    NEVER return this to the dashboard.

    Each item: {id, connector_id, label, slug, namespace, transport, url, command, args, headers,
    env, internal, inject_args, secrets, config, perm, deny_tools, is_default, auth, connector}.
    """
    chosen = [conn for conn in _load()['connections'] if conn.get('enabled') or not enabled_only]
    per_connector = collections.Counter(conn['connector_id'] for conn in chosen)
    namespaces = set()
    specs = []
    for conn in chosen:
        connector_id = conn['connector_id']
        template = mcp_catalog.get(connector_id)
        # Orphans: a connection whose connector no longer exists (the user removed it, or the app
        # was downgraded) gets no spec at all. Running it anyway would drop its headers, env and
        # injected args, and worse, mcp_hub._guard would call mcp_catalog.allowed(None, 'full'...),
        # which allows every write: removing a connector must mean silence, not freedom.
        # 'custom' is deliberate, not an orphan: a hand-made server is never in the catalog.
        if template is None and connector_id != _CUSTOM:
            continue
        secrets = secrets_store.decrypt_map(conn.get('secrets') or {})
        headers = dict(mcp_catalog.build_headers(template, secrets)) if template else {}
        headers.update(secrets_store.decrypt_map(conn.get('headers') or {}))
        if connector_id == _CUSTOM:
            namespace = conn.get('slug') or _slugify(conn.get('label'))
        elif per_connector[connector_id] > 1:
            namespace = f'{connector_id}-{conn.get("slug")}'
        else:
            namespace = connector_id
        # A custom server may pick a name a catalog connector already uses; neither may shadow
        # the other.
        namespace = _first_free(namespace, namespaces.__contains__)
        namespaces.add(namespace)
        command, args = _launch_command(conn, template)
        spec = template or {}
        # A url_template (a server on the user's own domain, such as a self-hosted n8n) is built
        # again on every resolve, so editing the address field takes effect at once, like headers.
        url = mcp_catalog.build_url(template, secrets) if spec.get('url_template') else ''
        specs.append(
            {
                'id': conn['id'],
                'connector_id': connector_id,
                'label': conn.get('label'),
                'slug': conn.get('slug'),
                'namespace': namespace,
                'transport': conn.get('transport') or 'http',
                'url': url or conn.get('url', ''),
                'command': command,
                'args': args,
                'headers': {name: value for name, value in headers.items() if value},
                'env': _spawn_env(conn, template, secrets, command, args),
                'internal': spec.get('internal') or '',
                # Technical arguments the connector adds to EVERY tool call (meta['ucp-agent'] for
                # Shopify/UCP), rebuilt here so an edited field applies right away.
                'inject_args': mcp_catalog.build_inject_args(template, secrets),
                'secrets': secrets if spec.get('internal') else {},
                'config': conn.get('config') or {},
                'perm': conn.get('perm') or 'full',
                'deny_tools': conn.get('deny_tools') or [],
                'is_default': bool(conn.get('is_default')),
                'auth': conn.get('auth'),
                'connector': template,
            }
        )
    return specs


def orphans():
    """Connections whose `connector_id` is neither in the catalog nor 'custom'.

    `resolved()` skips them, so they stop working; this lets the interface say so instead of
    leaving the user to guess why a connection went quiet. `co_trong_kho` tells the two causes
    apart: the connector was removed by the user (install it again) or this app version does not
    have it (upgrade, or delete the connection).
    """
    try:
        whole_catalog = mcp_catalog.tat_ca()
    except Exception:
        whole_catalog = {}
    lost = []
    for conn in _load()['connections']:
        connector_id = conn.get('connector_id') or ''
        if connector_id == _CUSTOM or mcp_catalog.get(connector_id):
            continue
        lost.append(
            {
                'id': conn.get('id'),
                'label': conn.get('label') or conn.get('id'),
                'connector_id': connector_id,
                'enabled': bool(conn.get('enabled')),
                'co_trong_kho': connector_id in whole_catalog,
            }
        )
    return lost


# ---- Legacy API (old /mcp/* endpoints and the no-hub fallback), v1 shapes ----
def list_servers():
    return list_connections()


def add_server(data):
    perm = data.get('perm')
    new_id, error = add_connection(
        _CUSTOM,
        {
            'label': (data.get('name') or '').strip(),
            'transport': data.get('transport') or 'http',
            'url': data.get('url'),
            'command': data.get('command'),
            'args': data.get('args'),
            'headers': data.get('headers'),
            'env': data.get('env'),
            'auth': data.get('auth') or 'header',
            'perm': perm if perm in mcp_catalog.PERM_RANK else 'full',
            'deny_tools': data.get('deny_tools'),
        },
    )
    if error:
        _warn(f'add_server: {error}')
    return new_id


def update_server(sid, data):
    return update_connection(sid, dict(data or {}))


def delete_server(sid):
    return delete_connection(sid)


def toggle_server(sid):
    return toggle_connection(sid)


def _fallback_entry(spec):
    """One mcpServers entry for the fallback config, or None when the spec cannot run."""
    transport = spec.get('transport') or 'http'
    if transport in ('http', 'sse'):
        if not spec.get('url'):
            return None
        entry = {'type': transport, 'url': spec['url']}
        if spec.get('headers'):
            entry['headers'] = spec['headers']
        return entry
    if not spec.get('command'):
        return None
    entry = {'type': 'stdio', 'command': spec['command'], 'args': spec.get('args') or []}
    if spec.get('env'):
        entry['env'] = spec['env']
    return entry


def rebuild_config():
    """No-hub FALLBACK: write .mcp_config.json with one entry per connection (OAuth ones left out).
    With the hub on, main.py uses mcp_hub.claude_config_path() instead."""
    servers = {}
    for spec in resolved(enabled_only=True):
        if spec.get('auth') == 'oauth' or not spec.get('namespace'):
            continue
        entry = _fallback_entry(spec)
        if entry is not None:
            servers[spec['namespace']] = entry
    try:
        if not servers:
            CONFIG.unlink()
            return None
        CONFIG.write_text(json.dumps({'mcpServers': servers}, ensure_ascii=False), encoding='utf-8')
        with contextlib.suppress(Exception):
            os.chmod(CONFIG, 0o600)  # real decrypted keys inside: owner only
        return str(CONFIG)
    except Exception:
        # server/ is read-only (Docker): the fallback cannot be written, the hub still works.
        return None


def config_path():
    return rebuild_config()


def servers_for_client():
    """Legacy, for the HTTP MCP client: enabled http/sse connections with their real headers."""
    servers = []
    for spec in resolved(enabled_only=True):
        transport = spec.get('transport') or 'http'
        if spec.get('auth') == 'oauth' or transport not in ('http', 'sse') or not spec.get('url'):
            continue
        servers.append(
            {
                'name': spec['namespace'],
                'url': spec['url'],
                'headers': spec.get('headers') or {},
                'transport': transport,
                'deny_tools': spec.get('deny_tools') or [],
            }
        )
    return servers


def disallowed_tools():
    """--disallowedTools patterns for the no-hub fallback (the hub blocks tools by itself)."""
    patterns = []
    for spec in resolved(enabled_only=True):
        for tool in spec.get('deny_tools') or []:
            tool = (tool or '').strip()
            if tool:
                patterns.append(f'mcp__{spec["namespace"]}__{tool}')
    return patterns
