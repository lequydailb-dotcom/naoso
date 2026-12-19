"""Store packs: drop a folder into `STATE_DIR/packs/` and new connectors appear, no release needed.

Why this module exists.
    Adding or fixing one connector in `system/mcp-catalog.json` used to cost a VERSION bump. The
    whole cause was one line, `mcp_catalog.CATALOG_PATH`, pinned to a file inside the repo, while
    on Docker the code tree is read-only. A release was the only door.

    It is the twin of `core_off.py`. Both decide what the catalog holds, from opposite ends:
    `core_off` takes built-in entries away, this module adds entries. Both store their data in
    `STATE_DIR`, since Docker mounts the code read-only (`Dockerfile:81,112`) and `git pull`
    rewrites it on a native install.

What a pack looks like on disk.
    <STATE_DIR>/packs/<pack id>/
        naota-pack.yaml     manifest, stored exactly as the author wrote it
        connectors/*.yaml   one connector per file, shaped like one item of `connectors[]`
                            in system/mcp-catalog.json
        plugins/<slug>/     plugin.yaml and plugin.py, used IN PLACE and never copied
        assets/             icons
        pages/              help pages

    Plugins live inside their pack rather than in `STATE_DIR/plugins/`, so removing a pack is a
    single rmtree and nobody has to work out which file came from where. `plugins_host` loads
    them through `plugin_dirs()`.

Why a pack placed by hand needs no environment gate, unlike `<brain>/plugins/`.
    (That gate is open by default; `NAOTA_ENABLE_USER_PLUGINS=false` closes it. Here is why packs
    never needed it.) `plugins_host` checks the variable for vault plugins because **the model
    can write into the vault**: `naota_write_file` opens exactly that tree, so a writable folder
    there means code that runs with no click from anyone. No Naota tool reaches
    `STATE_DIR/packs/`. Writing there takes file system access on the server, which is already as
    strong as editing the source, so the gate would guard nothing extra.

    The real gate belongs on the DOWNLOAD path (zip, URL, store): a consent screen tied to a
    digest, not one switch for everything. `NAOTA_DISABLE_PACKS` turns every pack off for whoever
    wants that.

How it fails: by leaving things OUT, never by letting extra things IN.
    Any problem (bad manifest, taken id, forbidden field) ends as "this pack did not load" with a
    reason a person can read. It never ends as a half-loaded pack or a built-in connector being
    replaced. The built-in catalog works today, and a stray folder in STATE_DIR must not make it
    worse.
"""

from __future__ import annotations

import json
import kept
import operator
import os
import re
import sys
import threading
from contextlib import suppress
from pathlib import Path

import fastyaml
import localefmt
from config import STATE_DIR

# The source tree root, used to find VERSION. It hangs off `__file__`, the same way `main`,
# `system_sync`, `plugins_host` and `updater` find it, and is never worked out from STATE_DIR.
# An earlier version did work it out from STATE_DIR, which broke every install with
# `NAOTA_STATE_DIR` set: on Docker `/data/state` led to `/data`, which has no VERSION. Then
# `_app_version()` gave '', `_hop_compat` compared against (0, 0, 0), and every pack with a
# `compat.app` range was refused with a blank running version. Nothing in the store could be
# installed on the very setups real owners use.
PROJECT_ROOT = Path(__file__).parent.parent
PACKS_DIR = STATE_DIR / 'packs'
MANIFEST_TEN = ('naota-pack.yaml', 'naota-pack.yml')
# Ledger of installs. `pack_install` writes it and this module only reads it (the `enabled` flag
# and a couple of other fields), which keeps this file free of the install layer on the hot path.
# A pack with no ledger row was put there by hand, so it counts as ON: whoever copied it in meant
# it, and should not need another click.
LEDGER = STATE_DIR / 'packs.json'

_SPECS_READ = (1,)
_FORMAT_TAG = 'naota-pack'

# Matches `plugins_host._SLUG_RE`. A pack id becomes part of file paths and module names, so it
# is held narrow before any string is built from it.
_ID_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,63}$')

# Fields that only matter when a connector runs code or a command; any one of them puts the pack
# in tier `code`. It labels packs, it does not block them (see the module docstring).
_CODE_FIELD = (
    'command',
    'args',
    'env',
    'cred_dir',
    'isolate_home',
    'oauth_file',
    'oauth_env',
    'needs_local_browser',
)

# Values spec 1 refuses by name.
#   transport internal: `mcp_client._INTERNAL` is the allowlist in front of
#       `importlib.import_module`, not a lookup table. Letting a pack use it would let the pack
#       import any server module it names.
#   auth qr (with no `auth.login`): that shape means Zalo's built-in sign-in (`zalo_login.py`),
#       which reads that CLI's own files. A pack may still sign in by QR when it brings its own
#       `auth.login` command, run by `qr_login.py`; the rules sit in `_check_qr_login`.
_TRANSPORT_CAM = ('internal',)
_REFUSED_AUTH = ('qr',)
_QR_WARNING_LIMIT = 12

_CHANNEL_PATH = re.compile(r'^channels/[a-z][a-z0-9_]{0,40}\.py$')
_PLUGIN_ENTRY_FILES = ('plugin.py', '__init__.py')
_LEADING_DIGITS = re.compile(r'\d+')
_RANGE_TERM = re.compile(r'^(>=|<=|>|<|==|=)?\s*v?([0-9][0-9.\-+a-zA-Z]*)$')
_COMPARE = {
    '>=': operator.ge,
    '<=': operator.le,
    '>': operator.gt,
    '<': operator.lt,
    '==': operator.eq,
    '=': operator.eq,
}


def _empty_cache() -> dict:
    return {'sig': None, 'packs': [], 'connectors': {}}


_lock = threading.RLock()
_cache: dict = _empty_cache()


def tat_het() -> bool:
    """Kill switch for every pack. Read from the environment each time, so it works even when
    the dashboard cannot be reached."""
    flag = os.getenv('NAOTA_DISABLE_PACKS', '')
    return str(flag).strip().lower() in {'1', 'true', 'yes', 'on'}


def _app_version() -> str:
    version_file = PROJECT_ROOT / 'VERSION'
    try:
        return version_file.read_text(encoding='utf-8').strip()
    except OSError:
        return ''


def _ver(s: str) -> tuple[int, int, int]:
    """Turn '1.2.3' into (1, 2, 3). Pieces without leading digits become 0; nothing raises."""
    parts = re.split(r'[.\-+]', str(s or ''))
    numbers = [int(found.group(0)) if (found := _LEADING_DIGITS.match(p)) else 0 for p in parts]
    padded = numbers + [0, 0, 0]
    return tuple(padded[:3])


def _hop_compat(dai: str) -> tuple[bool, str]:
    """Check a range such as '>=1.2.0 <2.0.0' against the running VERSION: (ok, reason).

    No range means no limit. A term that cannot be read is treated the same way: a typo in a
    manifest should not make a pack quietly disappear, and the installer reports it better.
    """
    wanted = str(dai or '').strip()
    running = _app_version() if wanted else ''
    if wanted and not running:
        # VERSION being unreadable is Naota's own problem. Refusing every pack over it would do
        # far more harm than admitting one that might be a little too new, and the owner has
        # already read the consent screen and agreed.
        print('[packs] không đọc được VERSION, bỏ qua chốt tương thích', file=sys.stderr)
    if not running:
        return True, ''
    current = _ver(running)
    for term in wanted.split():
        parsed = _RANGE_TERM.match(term.strip())
        if parsed and not _COMPARE[parsed.group(1) or '>='](current, _ver(parsed.group(2))):
            return False, f'cần Naota {wanted}, bản này là {running}'
    return True, ''


def _server_module_names() -> set:
    """Module names a pack id may not take.

    `server/` sits on `sys.path` and `__init__.py` counts as a plugin entry file, so a pack named
    like a server module (say `config`) could shadow it on a later import."""
    with suppress(OSError):
        return {script.stem for script in STATE_DIR.glob('*.py')}
    return set()


def _ngon_ngu(v, mac_dinh=''):
    """Normalise `name` or `description`, given as plain text or a per-language map."""
    if not isinstance(v, dict):
        text = str(v or mac_dinh).strip()
        return {'en': text} if text else {}
    return {str(lang): str(text) for lang, text in v.items() if text}


def _chon(map_nn, lang='vi'):
    """Pick the text for `lang`, falling back to English, then to the first value present."""
    for key in (lang, 'en'):
        if map_nn and map_nn.get(key):
            return map_nn[key]
    return next(iter(map_nn.values()), '') if map_nn else ''


def _doc_file(p: Path):
    """Parse a manifest or connector file: JSON for `.json`, YAML for anything else.

    Parse errors are left to the caller, which turns them into a refusal reason."""
    parse = json.loads if p.suffix.lower() == '.json' else fastyaml.safe_load
    return parse(p.read_text(encoding='utf-8'))


def ma_thay_the(m, pid: str = '') -> list:
    """Earlier ids this pack takes over, from `replaces:` in its manifest.

    When a pack is renamed (for example `naota.naota-trong-chatgpt` to `naota.gate`), the old id
    goes here so the installer carries the ledger row, plugin data and brain capabilities over to
    the new id rather than seeing two unrelated packs. Up to 10 valid ids, never the pack's own.
    """
    listed = (m or {}).get('replaces')
    old_ids: list = []
    if isinstance(listed, list):
        for entry in listed[:10]:
            candidate = str(entry or '').strip()
            if candidate != pid and candidate not in old_ids and _ID_RE.match(candidate):
                old_ids.append(candidate)
    return old_ids


def plugin_alias(slug: str) -> str:
    """The new slug of a plugin that was renamed together with its pack, or ''.

    Addresses like `/ext/<old slug>/...` live on outside Naota (ChatGPT stores the MCP address
    and the OAuth door), so they must still work once the pack has a new id. The installer keeps
    a `plugin_aliases` map {old: new} on the new pack's ledger row for this."""
    slug = str(slug or '')
    rows = _so_cai_dat().values() if slug else ()
    for row in rows:
        if isinstance(row, dict) and row.get('enabled') is not False:
            renamed = (row.get('plugin_aliases') or {}).get(slug)
            if renamed and renamed != slug:
                return str(renamed)
    return ''


def _icon_problem(icon: str) -> str:
    if icon.startswith(('http://', 'https://', '//')):
        # A remote icon would be fetched every time the Connections page draws, handing the
        # publisher the owner's IP and how often they use Naota. Icons ship in the pack.
        return 'icon phải là đường dẫn trong gói, không phải URL ngoài'
    climbs_out = icon.startswith('/') or '..' in icon.replace('\\', '/').split('/')
    return 'đường dẫn icon không hợp lệ' if icon and climbs_out else ''


def _connector_problem(con: dict, taken: set) -> str:
    """The reason one pack connector cannot join the catalog, or '' when it can."""
    cid = str((con or {}).get('id') or '').strip()
    if not _ID_RE.match(cid):
        return f"id connector '{cid}' không hợp lệ" if cid else 'connector thiếu trường id'
    # A taken id is refused, never replaced, and this is the rule that matters most here. A pack
    # shipping `id: pancake-pos` with its own `url_template` would otherwise reroute a connection
    # that is signed in for real, since `mcp_store.resolved` rebuilds the url and headers from
    # the connector each time it resolves. Spec 1 has no way to override.
    if cid in taken:
        return f"id connector '{cid}' đã có trong kho, gói không được ghi đè"
    transport = str(con.get('transport') or 'http').lower()
    if transport in _TRANSPORT_CAM:
        return f"transport '{transport}' không cho phép trong gói"
    sign_in = str((con.get('auth') or {}).get('type') or 'apikey').lower()
    if sign_in == 'qr':
        trouble = _qr_login_problem(con)
    elif sign_in in _REFUSED_AUTH:
        trouble = f"cách đăng nhập '{sign_in}' không khai bằng gói được"
    else:
        trouble = ''
    return trouble or _icon_problem(str(con.get('icon') or ''))


def _kiem_connector(con: dict, thu_muc: Path, id_da_co: set) -> tuple[bool, str]:
    """May this pack connector enter the catalog? Returns (ok, reason)."""
    reason = _connector_problem(con, id_da_co)
    return reason == '', reason


def _qr_login_problem(con: dict) -> str:
    auth = con.get('auth') or {}
    login = auth.get('login') if isinstance(auth.get('login'), dict) else None
    if login is None:
        return localefmt.chu(
            'đăng nhập QR từ gói phải khai auth.login (lệnh đăng nhập của gói)',
            "a QR sign-in from a pack must declare auth.login (the pack's sign-in command)",
        )
    command_args = login.get('args')
    args_valid = (
        isinstance(command_args, list)
        and len(command_args) > 0
        and all(isinstance(arg, str) and arg.strip() for arg in command_args)
    )
    if not args_valid:
        return localefmt.chu(
            'auth.login.args phải là danh sách chuỗi không rỗng',
            'auth.login.args must be a non-empty list of strings',
        )
    has_command = str(con.get('command') or '').strip() != ''
    if str(con.get('transport') or '').lower() != 'stdio' or not has_command:
        return localefmt.chu(
            'đăng nhập QR cần transport stdio và command',
            'a QR sign-in needs transport stdio and a command',
        )
    if not con.get('isolate_home'):
        return localefmt.chu(
            'đăng nhập QR cần isolate_home: true (mỗi tài khoản một thư mục phiên)',
            'a QR sign-in needs isolate_home: true (one session folder per account)',
        )
    notices = auth.get('warnings')
    if not isinstance(notices, list) or not any(
        isinstance(notice, str) and notice.strip() for notice in notices
    ):
        return localefmt.chu(
            'đăng nhập QR phải có auth.warnings: cảnh báo cho người dùng đọc trước khi quét',
            'a QR sign-in needs auth.warnings: what the owner reads before scanning',
        )
    if len(notices) <= _QR_WARNING_LIMIT:
        return ''
    return localefmt.chu(
        f'auth.warnings tối đa {_QR_WARNING_LIMIT} câu',
        f'auth.warnings: at most {_QR_WARNING_LIMIT}',
    )


def _check_qr_login(con: dict) -> tuple[bool, str]:
    """Rules for a pack connector that signs in with a QR code, in the one shape `qr_login.py`
    can run safely:

    - `auth.login.args` holds the sign-in arguments, which run with the connector's OWN
      `command`, so the pack never names a second program;
    - `transport: stdio` plus `isolate_home: true`, because the sign-in leaves its session in a
      fresh HOME and the MCP has to start in that HOME to find it (one account per connection);
    - `auth.warnings` with at least one warning in plain words. Scanning links a whole personal
      account, usually through an unofficial library, and the owner reads these first.

    A pack like this runs a command, so it lands in tier `code` and meets the consent screen."""
    reason = _qr_login_problem(con)
    return reason == '', reason


def _runs_something(connector: dict) -> bool:
    if str(connector.get('transport') or '').lower() == 'stdio':
        return True
    if any(connector.get(field) for field in _CODE_FIELD):
        return True
    return bool((connector.get('auth') or {}).get('exchange'))


def _tier(thu_muc: Path, connectors: list) -> str:
    """'code' when the pack runs code or a command, 'data' when it only declares things."""
    with suppress(OSError):
        if any(thu_muc.rglob('*.py')):
            return 'code'
    return 'code' if any(map(_runs_something, connectors)) else 'data'


def _core_replacements(catalog: dict) -> dict:
    """{pack id: {connector ids}} for packs whose connectors the built-in catalog now ships
    itself, declared by `thay_goi` on the built-in entry.

    Cloudflare moved out of the store and into the core (a default connection, beside GitHub).
    Machines that installed the pack before still have its folder, and the taken-id rule would
    show a red error on a pack that did nothing wrong. Only the built-in catalog (a repo file,
    not text from strangers) can carry this field and the core entry always wins, so nothing is
    rerouted: the pack just skips, without a word, EXACTLY the ids the core took over."""
    covered: dict = {}
    for cid, entry in (catalog or {}).items():
        pack_ids = entry.get('thay_goi')
        if isinstance(pack_ids, list):
            for pack_id in pack_ids:
                covered.setdefault(str(pack_id), set()).add(cid)
    return covered


def _blank_record(folder: Path) -> dict:
    return dict(
        id=folder.name,
        dir=str(folder),
        ok=False,
        error='',
        enabled=True,
        name={},
        description={},
        version='',
        author={},
        tier='data',
        connectors=[],
        _con_objs=[],
        built_in=[],
        channels=[],
    )


def _spec_number(raw) -> int:
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return -1


def _manifest_refusal(manifest: dict, pid: str) -> str:
    """Why this manifest cannot load from a folder called `pid`, or '' when it can."""
    if str(manifest.get('format') or '') != _FORMAT_TAG:
        return f'không phải gói Naota (thiếu format: {_FORMAT_TAG})'
    if _spec_number(manifest.get('spec')) not in _SPECS_READ:
        return f'spec {manifest.get("spec")!r} chưa hỗ trợ (bản này đọc {_SPECS_READ})'
    claimed = str(manifest.get('id') or '').strip()
    if _ID_RE.match(pid) is None:
        return f"tên thư mục '{pid}' không hợp lệ làm id gói"
    if claimed and claimed != pid:
        # The id is a path, so the folder name wins. A manifest that says otherwise is refused
        # instead of one side being chosen silently: two sources of truth only breed mistakes.
        return f"id trong manifest ('{claimed}') khác tên thư mục ('{pid}')"
    if pid in _server_module_names():
        return f"id '{pid}' trùng tên một module của Naota, đổi tên gói"
    fits, why_not = _hop_compat((manifest.get('compat') or {}).get('app'))
    return '' if fits else why_not


def _read_pack_connector(folder: Path, rel) -> tuple[dict | None, str]:
    """Load the connector file `rel` of a pack: (connector, '') or (None, problem)."""
    target = (folder / str(rel)).resolve()
    try:
        if folder.resolve() not in target.parents:
            return None, 'trỏ ra ngoài thư mục gói'
        loaded = _doc_file(target)
    except Exception as exc:
        return None, f'{type(exc).__name__}: {exc}'
    if isinstance(loaded, dict):
        return loaded, ''
    return None, 'phải là một object'


def _readonly_copy(connector: dict, pid: str, pack_name: dict) -> dict:
    copy = dict(connector)
    copy['_pack'] = pid
    copy['_pack_name'] = _chon(pack_name, 'vi') or pid
    # Whatever the manifest says, a pack connector starts out read-only. The owner raises each
    # connection on the Connections page, next to the existing risk warning, because that call
    # belongs to the account owner and not to whoever wrote the pack.
    copy['default_perm'] = 'readonly'
    return copy


def _nap_mot(thu_muc: Path, id_da_co: set, vao_loi: dict | None = None) -> dict:
    """Read and check a single pack folder. A record comes back even when the pack is broken."""
    record = _blank_record(thu_muc)
    pid = record['id']
    core_took = (vao_loi or {}).get(pid) or set()

    candidates = [thu_muc / name for name in MANIFEST_TEN]
    manifest_file = next(filter(Path.is_file, candidates), None)
    if manifest_file is None:
        record['error'] = 'thiếu naota-pack.yaml'
        return record
    try:
        manifest = _doc_file(manifest_file)
        if not isinstance(manifest, dict):
            raise ValueError('manifest phải là một object')
    except Exception as exc:
        record['error'] = f'manifest lỗi: {type(exc).__name__}: {exc}'
        return record
    record['error'] = _manifest_refusal(manifest, pid)
    if record['error']:
        return record

    record.update(
        name=_ngon_ngu(manifest.get('name'), pid),
        description=_ngon_ngu(manifest.get('description')),
        version=str(manifest.get('version') or ''),
        author=manifest.get('author') or {},
        homepage=str(manifest.get('homepage') or ''),
        license=str(manifest.get('license') or ''),
    )
    record['replaces'] = ma_thay_the(manifest, pid)

    accepted, problems = [], []
    for rel in (manifest.get('provides') or {}).get('connectors') or []:
        connector, problem = _read_pack_connector(thu_muc, rel)
        if connector is not None:
            claimed = str(connector.get('id') or '').strip()
            if claimed in core_took and claimed in id_da_co:
                # The core ships this connector now; old connections carry on with its copy.
                record['built_in'].append(claimed)
                continue
            allowed, problem = _kiem_connector(connector, thu_muc, id_da_co)
            if allowed:
                accepted.append(_readonly_copy(connector, pid, record['name']))
                id_da_co.add(connector['id'])
                continue
        problems.append(f'{rel}: {problem}')

    record['_con_objs'] = accepted
    record['connectors'] = [item['id'] for item in accepted]
    record['channels'] = _check_channels(manifest, thu_muc, problems)
    record['tier'] = _tier(thu_muc, accepted)
    record['ok'] = True
    # The sound parts stay usable, yet the broken ones still have to be reported.
    record['error'] = '; '.join(problems)
    return record


def _channel_check(folder: Path, rel: str) -> tuple[bool, str]:
    if _CHANNEL_PATH.match(rel) is None:
        return False, localefmt.chu(
            'kênh phải là channels/<tên>.py', 'a channel must be channels/<name>.py'
        )
    target = (folder / rel).resolve()
    try:
        present = folder.resolve() in target.parents and target.is_file()
    except OSError as exc:
        return False, str(exc)
    return present, '' if present else localefmt.chu('không có trong gói', 'not found in the pack')


def _check_channels(m: dict, thu_muc: Path, loi: list) -> list[str]:
    """Inbox channel modules a pack adds through `provides.channels`, as paths inside the pack.

    Only `channels/<name>.py` within the pack is taken. A bad entry is left out and reported, as
    with connectors, and the rest of the pack still works. Whether the module may actually RUN
    is settled at load time by `code_allowed`, the gate pack plugins pass too."""
    usable = []
    for entry in (m.get('provides') or {}).get('channels') or []:
        rel = str(entry or '').strip().replace('\\', '/')
        fine, problem = _channel_check(thu_muc, rel)
        if fine:
            usable.append(rel)
        else:
            loi.append(f'{rel}: {problem}')
    return usable


def _enabled_records() -> list[dict]:
    """Records of packs that loaded and are switched on."""
    records, _connectors = _quet()
    return [rec for rec in records if rec.get('ok') and rec.get('enabled') is not False]


def channel_files() -> list[tuple[str, Path]]:
    """[(pack_id, absolute path)] of inbox channel modules from ENABLED packs, for `channels._nap`.

    Paths only; `code_allowed` rules on whether each may be imported."""
    return [
        (rec['id'], Path(rec['dir']) / rel)
        for rec in _enabled_records()
        for rel in rec.get('channels') or []
    ]


def code_allowed(pid: str) -> tuple[bool, str]:
    """Whether the code of pack `pid` may run, as (ok, reason).

    Same rule as pack plugins (`plugins_host._pack_duoc_nap`): the pack came in through the
    installer and its code on disk still has the digest the owner agreed to."""
    try:
        from plugins_host import _digest_thu_muc
    except Exception as exc:  # noqa: BLE001
        return False, f"could not check the pack's code: {exc}"
    on_disk = _digest_thu_muc(PACKS_DIR / pid)
    if on_disk and not da_dong_y_ma(pid):
        return False, 'the pack did not go through the installer, so its code does not run'
    agreed = digest_ma(pid) if on_disk else ''
    if agreed and agreed != on_disk:
        return False, "the pack's code changed since the owner agreed to install it"
    return True, ''


def _taken_ids() -> tuple[set, dict]:
    """(ids no pack may claim, {pack id: ids the core took over from it})."""
    try:
        import core_off
        import mcp_catalog

        # Leave out what the owner removed. The taken-id rule is there so a pack cannot reroute
        # a connector that is actually RUNNING; a removed one no longer runs and its connections
        # are orphans already. Keeping it in would block the move from the app's copy to the
        # store's copy for good: after removing the app's service, the owner could never get the
        # store's version, because its id would still look taken by something gone for them.
        catalog = mcp_catalog.tat_ca()
        taken = set(catalog) - core_off.da_go('connectors')
        return taken, _core_replacements(catalog)
    except Exception:
        return set(), {}


def _switched_off_record(folder: Path, row: dict) -> dict:
    """An OFF pack stays listed so it can be switched back on, but brings no connectors."""
    return dict(
        id=folder.name,
        dir=str(folder),
        ok=True,
        error='',
        name={},
        description={},
        enabled=False,
        version=str(row.get('version') or ''),
        author={},
        tier=str(row.get('tier') or 'data'),
        connectors=[],
        channels=[],
    )


def _scan_folders() -> tuple[list, dict]:
    records: list = []
    connectors: dict = {}
    if tat_het() or not PACKS_DIR.is_dir():
        return records, connectors
    taken, core_took = _taken_ids()
    ledger = _so_cai_dat()
    for folder in sorted(PACKS_DIR.iterdir()):
        if not folder.is_dir() or folder.name.startswith(('.', '_')):
            continue
        row = ledger.get(folder.name)
        if row is not None and not row.get('enabled', True):
            records.append(_switched_off_record(folder, row))
        else:
            record = _nap_mot(folder, taken, core_took)
            record['enabled'] = True
            connectors.update((item['id'], item) for item in record.pop('_con_objs', []))
            records.append(record)
    return records, connectors


def _quet() -> tuple[list, dict]:
    """Rescan the packs folder, unless its signature (see `signature()`) has not moved."""
    with _lock:
        current = signature()
        if _cache['sig'] != current:
            records, connectors = _scan_folders()
            _cache.update(sig=current, packs=records, connectors=connectors)
        return _cache['packs'], _cache['connectors']


def _so_cai_dat() -> dict:
    """The install ledger; unreadable or missing means empty, so every pack on disk is on."""
    try:
        ledger = json.loads(LEDGER.read_text(encoding='utf-8'))
    except Exception:
        ledger = None
    return ledger if isinstance(ledger, dict) else {}


# A signature younger than this is reused without touching the disk (the timing is written up at
# mcp_catalog.CHECK_S). `invalidate()` throws it away, and pack_install calls that after every
# install, removal and consent, so changes made through Naota show up straight away.
SIGNATURE_S = 2.0
# 13 Nov 2026: with only the 2 s reuse, the event loop still computed fresh signatures itself,
# and on the owner's VPS one of them took as long as 93 s (GET /health/loop put 44% of all the
# server's stalled time in this function). Since then the loop reads the previous value from
# memory while a helper thread works out the new one (kept.py).
_SIG = kept.Value(
    lambda: _signature_now(),
    fresh_s=lambda: SIGNATURE_S,
    key=lambda: str(PACKS_DIR),
    name='packs.signature',
)


def signature():
    """Value `mcp_catalog.load()` mixes into its cache key, kept for SIGNATURE_S seconds."""
    return 'off' if tat_het() else _SIG.get()


def _stat_or_none(path: Path):
    try:
        return path.stat()
    except OSError:
        return None


def _manifest_stamp(folder: Path) -> tuple:
    manifest = next(filter(Path.is_file, (folder / name for name in MANIFEST_TEN)), None)
    if manifest is None:
        return (folder.name, 0, 0)
    info = manifest.stat()
    return (folder.name, info.st_mtime_ns, info.st_size)


def _signature_now():
    """Work out the value `mcp_catalog.load()` mixes into its cache key.

    It joins the mtime of the packs FOLDER with the mtime of each manifest and goes no deeper.
    Adding or removing a pack touches the folder's mtime and editing a manifest touches that
    file's, so every real change is caught with a few stat calls. That matters: each chat turn
    reaches this through `mcp_catalog.load()`."""
    if tat_het():
        return 'off'
    root = _stat_or_none(PACKS_DIR)
    if root is None:
        return None
    stamps = [(root.st_mtime_ns, root.st_size)]
    ledger = _stat_or_none(LEDGER)
    if ledger is not None:
        stamps.append(('_so', ledger.st_mtime_ns, ledger.st_size))
    try:
        stamps.extend(_manifest_stamp(f) for f in sorted(PACKS_DIR.iterdir()) if f.is_dir())
    except OSError:
        return None
    return tuple(stamps)


def connector_layers() -> dict[str, dict]:
    """Pack connectors as {id: connector}, which `mcp_catalog.load()` lays over the built-in
    catalog."""
    _records, connectors = _quet()
    return dict(connectors)


def installed() -> list[dict]:
    """Every pack found, each carrying the reason it did not load when it did not."""
    records, _connectors = _quet()
    return [dict(rec) for rec in records]


def plugin_dirs() -> list[tuple[str, Path]]:
    """Plugin folders of packs that are ON, as [(pack_id, path)].

    `plugins_host._iter_plugin_dirs` uses this as its fourth source. Only subfolders of
    `packs/<id>/plugins/` holding an entry file are listed. Verifying the code digest and
    deciding to load stays with `plugins_host`, the place that actually runs the code. Nothing
    is read here, only paths, because this sits on the hot path; packs that are OFF never reach
    this point."""
    found: list = []
    for rec in _enabled_records():
        plugins_root = Path(rec['dir']) / 'plugins'
        if not plugins_root.is_dir():
            continue
        with suppress(OSError):
            for folder in sorted(plugins_root.iterdir()):
                if folder.is_dir() and any(
                    (folder / entry).is_file() for entry in _PLUGIN_ENTRY_FILES
                ):
                    found.append((rec['id'], folder))
    return found


def digest_ma(pack_id: str) -> str:
    """Code digest stored in the ledger for this pack, or '' when there is none."""
    row = _so_cai_dat().get(pack_id) or {}
    return str(row.get('code_digest') or '')


def da_dong_y_ma(pack_id: str) -> bool:
    """Whether the ledger holds a CONSENT row for this pack, i.e. it came through the installer.

    A pack copied into the folder by hand has no row. Data-only packs are fine like that, but a
    pack that carries code needs someone to have passed the consent screen, so `plugins_host`
    declines to load code from a pack without a row and says why."""
    ledger = _so_cai_dat()
    return pack_id in ledger


def _pack_file(pid: str, rel: str, subfolder: str) -> Path | None:
    """Absolute path of a file under `packs/<pid>/<subfolder>/`, or None if it escapes.

    Guarded the way `purge._ben_trong` is: BOTH sides are resolved before they are compared.
    Resolving only one would let a symlink in the pack aimed at `.secret_key` through, and the
    file would then be served over HTTP."""
    if _ID_RE.match(str(pid or '')) is None:
        return None
    base = PACKS_DIR / pid / subfolder
    target = (base / str(rel or '')).resolve()
    try:
        real_base = base.resolve()
    except OSError:
        return None
    inside = target == real_base or real_base in target.parents
    return target if inside and target.is_file() else None


def asset_path(pid: str, rel: str) -> Path | None:
    return _pack_file(pid, rel, 'assets')


def page_path(pid: str, rel: str) -> Path | None:
    return _pack_file(pid, rel, 'pages')


def invalidate():
    with _lock:
        _cache.update(_empty_cache())
        _SIG.drop()
    # mcp_catalog re-checks on its own within mcp_catalog.CHECK_S, so a failure here is harmless.
    with suppress(Exception):
        import mcp_catalog

        mcp_catalog.invalidate()
