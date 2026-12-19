"""Installing and removing extension packs: open the zip, inspect it, ask, and only then shelve it.

Why this is not part of `packs.py`
----------------------------------
`packs.py` sits on the hot path: `mcp_catalog.load()` reaches it on every chat turn, so it may import
only `config`, `secrets_store`, `fastyaml` and the standard library, which keeps it clear of import
cycles and of deadlocks with `plugins_host`. Installing is the opposite: it happens a handful of
times in the life of an install and has to touch `purge`, `mcp_hub` and `mcp_store`. Two different
rhythms, two modules.

Two steps, and the first one shelves NOTHING
--------------------------------------------
`soi()` opens the zip, applies every rule, extracts into `packs-staging/` and reports exactly what is
about to happen, together with the file's `sha256`. `cai()` goes ahead only when the caller hands
that same sha256 back. That ties **what was on the screen to what gets installed**: nothing can
change between the moment the owner reads the consent screen and the moment they press Install.

Staging lives OUTSIDE `packs/` on purpose: `packs._quet()` only scans `packs/`, so a pack waiting
for consent can never be half loaded.

Zip rules: refuse by default
----------------------------
A zip from a stranger is hostile data until shown otherwise. Each rule below closed a real hole
somewhere, none of them is hypothetical:

- **Traversal** (`../../x`) and **absolute paths** overwrite files outside the pack folder.
- **Symlinks**: a member called `plugin.py` that points at `.secret_key` would be served back whole
  by any endpoint that reads files. `zipfile` does not stop this; `external_attr` has to be checked.
- **Exec bits**: the mode stored in the archive is never trusted; files always get 0o644.
- **Compression ratio**: 42 KB growing into 4 GB is a way to fill the server's disk.
- **Sensitive names** (`.env`, `*.pem`, `id_rsa*`): nothing a pack needs to carry, and exactly what
  passes for a real file once it sits in the tree.
- **Zip only, never tar**: Python 3.12's tar extraction still defaults to `filter=None`, which
  follows symlinks and absolute paths. That door stays shut.
- **Manifest size cap** before `safe_load`: `SafeLoader` still expands anchors, and a few MB of
  aliases is an out-of-memory crash.

Removal is clean, and the pack's connections go WITH it
-------------------------------------------------------
There is no "keep the connection, just in case". An orphaned connection is a row that still holds
its command, url and secret. `mcp_store.resolved` refuses to build a dial spec for it now, but a
dead row carrying a credential is still a credential left behind. The dialog names every connection
and the owner confirms; nothing is removed silently.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import stat
import sys
import time
import zipfile
from pathlib import Path

import packs
import localefmt
from config import STATE_DIR

LEDGER = STATE_DIR / 'packs.json'
STAGING = STATE_DIR / 'packs-staging'

# Limits: generous next to a real pack (a manifest, some YAML, a few icons), tight enough that a
# hostile file cannot eat the disk.
MAX_ZIP = 25 * 1024 * 1024  # the uploaded archive
MAX_GIAI_NEN = 40 * 1024 * 1024  # everything once extracted
MAX_MOT_TEP = 5 * 1024 * 1024  # any single member
MAX_SO_TEP = 500
MAX_TI_LE = 100  # extracted / compressed, against zip bombs
MAX_MANIFEST = 256 * 1024
STAGING_TTL = 30 * 60  # an inspected pack nobody installed is cleared after 30 minutes

# Top-level folders a pack may carry. Anything else is skipped without a word (README, LICENSE,
# .github...), but a sensitive name rejects the whole pack.
_ALLOWED_TOP_FOLDERS = ('connectors', 'plugins', 'assets', 'pages', 'docs')
_FORBIDDEN_NAMES = ('.env', '.git', 'id_rsa', 'id_dsa', 'id_ecdsa', 'id_ed25519')
_FORBIDDEN_SUFFIXES = ('.pem', '.p12', '.pfx', '.key', '.ppk')

_PLUGIN_ENTRY_FILES = ('plugin.py', '__init__.py')


def _now() -> float:
    return time.time()


def _say(vi: str, en: str) -> str:
    return localefmt.chu(vi, en)


def _failure(stage: str, error: str, **extra) -> dict:
    """The error reply every step of install and removal hands back."""
    reply = {'ok': False, 'stage': stage, 'error': error}
    reply.update(extra)
    return reply


def _slash_path(name: str) -> str:
    return name.replace('\\', '/')


def _manifest_file(folder: Path):
    """The pack manifest inside `folder`, under whichever accepted name it uses; None when absent."""
    for name in packs.MANIFEST_TEN:
        candidate = folder / name
        if candidate.is_file():
            return candidate
    return None


def _plugin_folders(pack_dir: Path) -> list:
    """Names of the folders under `<pack>/plugins`, sorted; [] when the pack has none."""
    plugins_dir = pack_dir / 'plugins'
    if not plugins_dir.is_dir():
        return []
    return sorted(entry.name for entry in plugins_dir.iterdir() if entry.is_dir())


# ---------------------------------------------------------------- the install ledger


def doc_so() -> dict:
    """The install ledger: pack id -> what was installed, when, from where and whether it is on."""
    try:
        data = json.loads(LEDGER.read_text(encoding='utf-8'))
    except OSError:
        return {}
    except Exception as exc:
        print(f'[packs] sổ cài đặt hỏng: {exc}', file=sys.stderr)
        # A broken ledger falls back to the .bak copy. Losing the ledger means losing the CONSENT
        # record of packs that run code, and the consequence points the safe way: such a pack asks
        # again instead of starting on its own.
        try:
            return json.loads(LEDGER.with_suffix('.json.bak').read_text(encoding='utf-8'))
        except Exception:
            return {}
    return data if isinstance(data, dict) else {}


def companion_packs(catalog: dict, connector_ids) -> list:
    """Connected services whose extra tools ship in a store pack (catalog field `companion_pack`).

    The three Zalo plugins (send images, tag people, read group images) left the app for the store
    pack `naota.zalo`, so people who never use Zalo do not carry them. The Zalo connection itself
    stayed in the app, because a pack cannot declare the QR sign-in. NAOSO never installs a pack on
    its own, so a machine that already used Zalo would lose those tools without a word: this list
    lets the Connect page say so and open the pack's consent screen. `state` is installed |
    disabled | missing."""
    ledger = doc_so()
    in_use = set(connector_ids or ())
    found = []
    for connector_id, entry in (catalog or {}).items():
        entry = entry or {}
        pack_id = str(entry.get('companion_pack') or '').strip()
        if not pack_id or connector_id not in in_use:
            continue
        row = ledger.get(pack_id)
        if row:
            state = 'disabled' if row.get('enabled') is False else 'installed'
        elif (packs.PACKS_DIR / pack_id).is_dir():
            # Copied in by hand, so no ledger row: that counts as installed, the rule `packs.py` uses.
            state = 'installed'
        else:
            state = 'missing'
        found.append(
            {
                'connector_id': connector_id,
                'name': entry.get('name') or connector_id,
                'pack': pack_id,
                'state': state,
            }
        )
    return found


def _ghi_so(ledger: dict) -> None:
    """Write the ledger atomically, keeping the previous one as .bak, then drop the packs cache."""
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    if LEDGER.is_file():
        with contextlib.suppress(OSError):
            shutil.copy2(LEDGER, LEDGER.with_suffix('.json.bak'))
    pending = LEDGER.with_suffix('.json.tmp')
    pending.write_text(json.dumps(ledger, ensure_ascii=False, indent=1), encoding='utf-8')
    pending.replace(LEDGER)
    packs.invalidate()


# ---------------------------------------------------------------- zip rules


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    file_type = (info.external_attr >> 16) & 0o170000
    return stat.S_ISLNK(file_type)


def _member_problem(member_name: str) -> str:
    """Why a member is refused, or '' when it is fine."""
    path = _slash_path(member_name)
    if path.startswith('/') or (len(path) > 1 and path[1] == ':'):
        return _say('đường dẫn tuyệt đối', 'absolute path')
    parts = [part for part in path.split('/') if part]
    if '..' in parts:
        return _say('đường dẫn leo ra ngoài', 'path escapes the folder')
    for part in parts:
        lowered = part.lower()
        if lowered in _FORBIDDEN_NAMES or lowered.startswith('id_rsa'):
            return _say(f'tên tệp không cho phép: {part}', f'file name not allowed: {part}')
        if lowered.endswith(_FORBIDDEN_SUFFIXES):
            return _say(
                f'tệp khoá riêng không cho phép: {part}', f'private key file not allowed: {part}'
            )
    return ''


def _wrapper_folder(member_names) -> str:
    """The single folder every member sits in, when the zip was made with one around everything.

    A GitHub zipball and most hand-made zips put it all inside `<repo>-<sha>/`. Recognising that
    folder and peeling it off matters: otherwise the manifest is one level down and every such
    pack is reported as having none."""
    tops = set()
    for name in member_names:
        parts = [part for part in _slash_path(name).split('/') if part]
        if len(parts) < 2:
            return ''  # a file at the top level: there is no wrapper
        tops.add(parts[0])
    return tops.pop() if len(tops) == 1 else ''


def _zip_rule_broken(info: zipfile.ZipInfo) -> str:
    """The first rule a single member breaks, '' when it keeps them all (the running total aside)."""
    name = info.filename
    if _is_symlink(info):
        return _say(f'chứa liên kết tượng trưng: {name}', f'contains a symbolic link: {name}')
    problem = _member_problem(name)
    if problem:
        return f'{problem} ({name})'
    if info.file_size > MAX_MOT_TEP:
        return _say(f'tệp quá lớn: {name}', f'file too large: {name}')
    if info.compress_size and info.file_size / max(info.compress_size, 1) > MAX_TI_LE:
        return _say(f'tỉ lệ nén bất thường ở {name}', f'abnormal compression ratio in {name}')
    return ''


def _check_members(zf: zipfile.ZipFile) -> tuple[list, str, str]:
    """Walk every member through every rule: (members to keep, wrapper folder, refusal reason)."""
    members = [info for info in zf.infolist() if not info.is_dir()]
    if not members:
        return [], '', _say('tệp nén rỗng', 'the archive is empty')
    if len(members) > MAX_SO_TEP:
        count = len(members)
        return (
            [],
            '',
            _say(
                f'quá nhiều tệp ({count} > {MAX_SO_TEP})',
                f'too many files ({count} > {MAX_SO_TEP})',
            ),
        )
    unpacked_total = 0
    for info in members:
        reason = _zip_rule_broken(info)
        if reason:
            return [], '', reason
        unpacked_total += info.file_size
        if unpacked_total > MAX_GIAI_NEN:
            return (
                [],
                '',
                _say(
                    'tổng dung lượng sau giải nén vượt trần',
                    'total size after extraction exceeds the limit',
                ),
            )
    return members, _wrapper_folder([info.filename for info in members]), ''


def _extract_members(zf, members, wrapper: str, target: Path) -> None:
    """Extract by hand rather than with the library's bulk call, so the file mode is OURS."""
    target_root = target.resolve()
    prefix = wrapper + '/'
    for info in members:
        relative = _slash_path(info.filename)
        if wrapper and relative.startswith(prefix):
            relative = relative[len(prefix) :]
        if not relative:
            continue
        out_path = (target / relative).resolve()
        if target_root not in out_path.parents:
            raise ValueError(f'member thoát khỏi thư mục đích: {info.filename}')
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as source, open(out_path, 'wb') as sink:
            shutil.copyfileobj(source, sink, 64 * 1024)
        with contextlib.suppress(OSError):
            os.chmod(out_path, 0o644)


# ---------------------------------------------------------------- inspect, then install


def zip_too_large(du_lieu: bytes) -> dict:
    """{} when the upload is within MAX_ZIP; otherwise the error dict both installers send back."""
    if len(du_lieu) <= MAX_ZIP:
        return {}
    size_mb = len(du_lieu) // 1024 // 1024
    cap_mb = MAX_ZIP // 1024 // 1024
    return _failure(
        'verify',
        _say(
            f'tệp quá lớn ({size_mb}MB, trần {cap_mb}MB)',
            f'file too large ({size_mb}MB, limit {cap_mb}MB)',
        ),
    )


def extract_checked(du_lieu: bytes, kho: Path, tam_zip: Path) -> dict:
    """Check the zip against every rule above, then unpack it into `kho`, choosing file modes ourselves.

    The pack installer and the plugin-zip installer (`plugin_install.py`) both use it, so there is
    exactly one zip extractor to keep safe. Returns {"ok": True, "root": <wrapper folder peeled
    off, or "">} or the error dict to hand straight back to the caller."""
    tam_zip.parent.mkdir(parents=True, exist_ok=True)
    tam_zip.write_bytes(du_lieu)
    try:
        with zipfile.ZipFile(tam_zip) as zf:
            members, wrapper, reason = _check_members(zf)
            if reason:
                return _failure('verify', reason)
            kho.mkdir(parents=True, exist_ok=True)
            _extract_members(zf, members, wrapper, kho)
    except zipfile.BadZipFile:
        return _failure('verify', _say('không phải tệp .zip hợp lệ', 'not a valid .zip file'))
    except Exception as exc:
        shutil.rmtree(kho, ignore_errors=True)
        return _failure('extract', f'{type(exc).__name__}: {exc}')
    finally:
        with contextlib.suppress(OSError):
            tam_zip.unlink()
    return {'ok': True, 'root': wrapper}


# A staging folder is named after the first 16 hex characters of the zip's sha256, not all 64.
# Windows limits a path to 260 characters unless long paths are on, and a pack with a deeply nested
# skill already reached about 262 under a 93-character data folder: the full hash alone took 48 of
# them and extraction died with FileNotFoundError. 64 bits still never collide in practice, and
# staging_id and sha256 remain the full hash, so the consent check in cai() and in
# plugin_install.install() is untouched.
STAGING_NAME_LEN = 16






# Staging folders are named by the first 16 hex characters of the zip's sha256, not all 64.
# Windows caps a path at 260 characters unless long paths are switched on, and a pack with a
# deeply nested skill already came to about 262 under a 93-character data folder: the full sha
# alone spent 48 of them and extraction failed with FileNotFoundError. 16 hex digits (64 bits)
# still never collide in practice; staging_id and sha256 stay the full hash, so the consent check
# in cai() and plugin_install.install() is unchanged.
STAGING_NAME_LEN = 16


def is_sha256(value: str) -> bool:
    """A full lowercase sha256 hex digest, the only staging_id cai() accepts."""
    return len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def staging_dir(root: Path, sha: str) -> Path:
    """The wrapper folder a staged zip with this sha256 lives in, under `root`."""
    return root / sha[:STAGING_NAME_LEN]


def don_staging(ttl: int = STAGING_TTL, root: Path = None) -> int:
    """Clear what was inspected but never installed; returns how many entries went.

    `root` lets the plugin-zip installer (`plugin_install.py`) clean its own staging folder by the
    same rule; left out, it is the pack staging folder."""
    base = STAGING if root is None else root
    if not base.is_dir():
        return 0
    # ttl <= 0 means "keep nothing", so even an entry made this very instant has to go. A strict
    # comparison with now - 0 would spare a folder created within the same clock tick, which is
    # precisely the one a caller of don_staging(0) wants gone.
    cutoff = _now() + 1 if ttl <= 0 else _now() - ttl
    removed = 0
    for entry in list(base.iterdir()):
        try:
            if entry.stat().st_mtime >= cutoff:
                continue
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def _connectors_already_taken(pack_id: str, manifest: dict, ledger: dict) -> tuple[set, list]:
    """Connector ids other packs or the app already use, and the installed packs this one replaces.

    An upgrade of the same pack does not clash with its own old connectors, or every upgrade would
    report itself as a duplicate. The same goes for a pack it replaces under a new id (`replaces`):
    those connectors are its own too."""
    try:
        import mcp_catalog

        taken = set(mcp_catalog.tat_ca()) | set(packs.connector_layers())
    except Exception:
        taken = set()
    current = ledger.get(pack_id)
    if current:
        taken -= set(current.get('connectors') or [])
    replaced = [old for old in packs.ma_thay_the(manifest, pack_id) if old in ledger]
    for old in replaced:
        taken -= set((ledger.get(old) or {}).get('connectors') or [])
    return taken, replaced


def _bundled_name_clashes(plugin_slugs: list) -> list:
    """Plugins of the pack named like a plugin that ships with NAOSO"""
    try:
        import plugins_host

        return sorted(set(plugin_slugs) & plugins_host._slug_bundled())
    except Exception:
        return []


def soi(du_lieu: bytes, ten_tep: str = '') -> dict:
    """Open the zip, check every rule, extract into staging. Shelve NOTHING.

    Returns exactly what the consent screen shows, plus the `sha256` that `cai()` checks against."""
    don_staging()
    too_large = zip_too_large(du_lieu)
    if too_large:
        return too_large
    sha = hashlib.sha256(du_lieu).hexdigest()
    # Staging layout: STAGING/<sha16>/<pack id>/. <sha16> is only a WRAPPER; <pack id> is the pack
    # folder, because `packs._nap_mot` takes the FOLDER NAME as the id, so it must equal the id in
    # the manifest, exactly as once installed. Without the wrapper the folder would be named after
    # the hash and every pack would be told "folder name is not a valid id". The wrapper uses a
    # short hash prefix: see staging_dir().
    wrapper_dir = staging_dir(STAGING, sha)
    unpacked = wrapper_dir / '_giai-nen'
    STAGING.mkdir(parents=True, exist_ok=True)
    if wrapper_dir.is_dir():
        shutil.rmtree(wrapper_dir, ignore_errors=True)

    extracted = extract_checked(du_lieu, unpacked, STAGING / f'{wrapper_dir.name}.zip')
    if not extracted.get('ok'):
        return extracted

    def refuse(error: str) -> dict:
        shutil.rmtree(unpacked, ignore_errors=True)
        return _failure('validate', error)

    manifest_path = _manifest_file(unpacked)
    if manifest_path is None:
        return refuse(_say('trong gói không có naota-pack.yaml', 'the pack has no naota-pack.yaml'))
    if manifest_path.stat().st_size > MAX_MANIFEST:
        return refuse(_say('manifest quá lớn', 'manifest too large'))

    # The id is the FOLDER NAME, and a zip has no folder yet: read the id from the manifest and
    # rename the staging folder to match, so `packs._nap_mot` checks it just as it will installed.
    try:
        manifest = packs._doc_file(manifest_path)
        pack_id = str((manifest or {}).get('id') or '').strip()
    except Exception as exc:
        return refuse(_say(f'manifest lỗi: {exc}', f'manifest error: {exc}'))
    if not packs._ID_RE.match(pack_id):
        return refuse(_say(f'id gói không hợp lệ: {pack_id!r}', f'invalid pack id: {pack_id!r}'))

    pack_dir = wrapper_dir / pack_id
    if pack_dir.is_dir():
        shutil.rmtree(pack_dir, ignore_errors=True)
    unpacked.replace(pack_dir)

    ledger = doc_so()
    previous = ledger.get(pack_id)
    taken, replaced = _connectors_already_taken(pack_id, manifest, ledger)
    report = packs._nap_mot(pack_dir, taken)
    code_files = sorted(_slash_path(str(p.relative_to(pack_dir))) for p in pack_dir.rglob('*.py'))

    # The pack's plugins are listed for the consent screen, and a name that matches a plugin bundled
    # with the app is REFUSED. Here rather than at load time: a pack quietly replacing `naota_task`
    # or `naota_schedule` behind a screen that only says "this pack runs code" is exactly the kind
    # of surprise to avoid, and the owner has to see why BEFORE anything lands on disk.
    plugin_slugs = []
    plugins_dir = pack_dir / 'plugins'
    if plugins_dir.is_dir():
        for entry in sorted(plugins_dir.iterdir()):
            if entry.is_dir() and any((entry / f).is_file() for f in _PLUGIN_ENTRY_FILES):
                plugin_slugs.append(entry.name)
    clashes = _bundled_name_clashes(plugin_slugs)
    if clashes:
        shutil.rmtree(wrapper_dir, ignore_errors=True)
        names = ', '.join(clashes)
        return _failure(
            'validate',
            _say(
                f'gói mang plugin trùng tên plugin có sẵn của NAOSO: {names}. '
                'Đổi tên trong gói rồi thử lại.',
                f'the pack carries a plugin with the same name as a built-in NAOSO plugin: {names}. '
                'Rename it in the pack and try again.',
            ),
        )

    if previous:
        installed_before = {'version': previous.get('version')}
    elif replaced:
        installed_before = {
            'version': (ledger.get(replaced[0]) or {}).get('version'),
            'replaces': replaced,
        }
    else:
        installed_before = None
    valid = report['ok']
    return {
        'ok': bool(valid),
        'stage': '' if valid else 'validate',
        'error': '' if valid else report['error'],
        'warning': report['error'] if valid else '',
        'staging_id': sha,
        'sha256': sha,
        'filename': ten_tep,
        'id': pack_id,
        'name': report['name'],
        'description': report['description'],
        'version': report['version'],
        'author': report.get('author') or {},
        'tier': report['tier'],
        'connectors': report['connectors'],
        'plugins': plugin_slugs,
        # Inbox channels the pack adds (`provides.channels`). The consent screen spells out what a
        # channel may do: speak to customers in the shop's name and open a public webhook, which
        # "runs code" alone does not convey.
        'channels': list(report.get('channels') or []),
        # Agents, workflows and skills are written into the owner's BRAIN, not the pack folder, so
        # they show on the consent screen more plainly than connectors: they are the only part of a
        # pack that reaches where the owner writes their own things.
        'vault': _vault_contents(pack_dir),
        'py_files': code_files,
        'size': len(du_lieu),
        'da_cai': installed_before,
        # Installed packs this one replaces (new id); the consent screen says the old one is removed.
        'replaces': replaced,
    }


def _vault_contents(folder):
    """What the pack would write into a brain; {} when that module fails, which never blocks install."""
    try:
        import pack_vault

        return pack_vault.liet_ke(folder)
    except Exception as exc:
        print(f'[packs] không đọc được năng lực brain của gói: {exc}', file=sys.stderr)
        return {}


def _write_to_brain(pack_id: str, pack_dir: Path, brain_root: str) -> dict:
    """Copy the pack's agents, workflows and skills into the brain; failures come back under 'loi'."""
    try:
        import pack_vault

        return pack_vault.cai_moi_brain(pack_id, pack_dir, brain_root)
    except Exception as exc:
        print(f'[packs] ghi năng lực vào brain: {exc}', file=sys.stderr)
        return {'loi': [str(exc)]}


def _swap_in(staged: Path, destination: Path, trash: Path, keep_old=None) -> str:
    """Move the staged pack to its final folder, parking any old copy in `trash` first.

    os.replace onto a folder that is NOT empty fails on Windows and POSIX alike, so the old copy has
    to move aside before the new one moves in. Returns '' or the error text; on failure the old
    copy is put back when it can be. Once the new one is in place the old copy is handed to
    `keep_old(trash)` (an update keeps it for pack_rollback) and deleted when that declines."""
    parked = False
    try:
        if destination.exists():
            destination.replace(trash)
            parked = True
        shutil.move(str(staged), str(destination))
    except Exception as exc:
        if parked and not destination.exists():
            with contextlib.suppress(OSError):
                trash.replace(destination)
        return f'{type(exc).__name__}: {exc}'
    finally:
        if parked and trash.exists() and destination.exists():
            if not (keep_old and keep_old(trash)):
                shutil.rmtree(trash, ignore_errors=True)
    return ''


def cai(
    staging_id: str,
    consent_sha256: str,
    *,
    enable: bool = False,
    nguon: dict = None,
    brain_root: str = '',
) -> dict:
    """Shelve an inspected pack. All or nothing: whichever step fails, things stay as they were."""
    sha = str(staging_id or '').strip()
    wrapper_dir = staging_dir(STAGING, sha)
    known = (
        is_sha256(sha)
        and wrapper_dir.is_dir()
        and STAGING.resolve() in wrapper_dir.resolve().parents
    )
    if not known:
        return _failure(
            'commit',
            _say(
                'bản soi đã hết hạn, hãy chọn lại tệp',
                'the preview has expired, please choose the file again',
            ),
        )
    if not consent_sha256 or consent_sha256 != sha:
        # The heart of the two-step flow: what was shown is what gets installed.
        return _failure(
            'commit',
            _say(
                'nội dung gói đã đổi so với lúc xem, hãy xem lại',
                'the pack changed since you previewed it, please review it again',
            ),
        )
    staged = [entry for entry in wrapper_dir.iterdir() if entry.is_dir()]
    if len(staged) != 1:
        return _failure(
            'commit',
            _say(
                'bản soi hỏng, hãy chọn lại tệp',
                'the preview is broken, please choose the file again',
            ),
        )
    staged_dir = staged[0]
    pack_id = staged_dir.name
    if not packs._ID_RE.match(pack_id):
        return _failure('commit', _say('id gói không hợp lệ', 'invalid pack id'))
    # Refuse to install what the inspection reported broken. Without this a pack with a bad
    # manifest would still get in just because the owner clicked through the warning.
    recheck = packs._nap_mot(staged_dir, set())
    if not recheck['ok']:
        return _failure('validate', recheck['error'])

    packs.PACKS_DIR.mkdir(parents=True, exist_ok=True)
    pack_dir = packs.PACKS_DIR / pack_id
    trash = packs.PACKS_DIR / f'.trash-{pack_id}-{int(_now())}'
    # The row of the version this install replaces: an update keeps that version aside so the
    # owner can go back to it from the Store (pack_rollback).
    old_row = doc_so().get(pack_id)
    kept = []

    def keep_old(parked: Path) -> bool:
        import pack_rollback

        kept.append(bool(pack_rollback.keep(pack_id, parked, old_row, sha)))
        return kept[-1]

    error = _swap_in(staged_dir, pack_dir, trash, keep_old)
    if error:
        return _failure('commit', error)
    shutil.rmtree(wrapper_dir, ignore_errors=True)

    # A pack that REPLACES older ones (new id): move what they left behind to the new id and remove
    # them. This comes BEFORE the pack list is reread (an old pack's connector still on disk would
    # make the new pack's connector of the same name a duplicate) and before writing into the brain
    # (the old pack's capability record must carry the new name first, or every skill it placed
    # would look like someone else's).
    takeover = _thay_the(packs.ma_thay_the(_manifest(pack_dir), pack_id), pack_id, pack_dir)

    packs.invalidate()
    installed = next((p for p in packs.installed() if p['id'] == pack_id), None) or {}
    if any(kept) and not installed.get('ok'):
        # The new version does not load here: the version that ran before goes back in place,
        # rather than leaving the owner with a pack that does nothing.
        import pack_rollback

        why = installed.get('error') or ''
        if pack_rollback.undo_failed_update(pack_id):
            return {
                'ok': False,
                'stage': 'validate',
                'code': 'update_rolled_back',
                'error': _say(
                    f'Bản mới không chạy được ({why}). NAOSO giữ bản đang dùng.',
                    f'The new version does not run ({why}). NAOSO kept the version in use.',
                ),
            }

    # Agents, workflows and skills go into the brain AFTER the pack folder is settled, so if this
    # part fails the pack is still properly installed rather than half done.
    vault_report = _write_to_brain(pack_id, pack_dir, brain_root) if brain_root else {}

    # When an enabled pack is replaced the new one is enabled too, since an update must not quietly
    # switch off something that runs. BUT only for the official store's release (security fix):
    # `replaces` is declared by the pack itself, so a stranger's pack claiming
    # `replaces: ["naota.zalo"]` used to come up enabled though the owner left it off, and ran its
    # plugin.py inside the server with the old pack's Zalo data.
    enabled = _bat_sau_cai(enable, takeover, pack_id, sha)
    ledger = doc_so()
    for old in takeover['ids']:
        ledger.pop(old, None)
    row = {
        'version': installed.get('version', ''),
        'enabled': enabled,
        'tier': installed.get('tier', 'data'),
        'installed_at': _now(),
        'sha256': sha,
        'source': nguon or {'kind': 'zip'},
        # Fingerprint of the code: a later stage checks it again at LOAD time, not only at install.
        # Whoever can write plugin.py can write this ledger too, so the gate belongs at loading.
        'code_digest': _digest_ma(pack_dir),
        'connectors': installed.get('connectors') or [],
        'plugins': _plugin_folders(pack_dir),
    }
    if takeover['aliases']:
        row['plugin_aliases'] = takeover['aliases']
    if takeover['ids']:
        row['replaced'] = takeover['ids']
    ledger[pack_id] = row
    _ghi_so(ledger)
    return {
        'ok': True,
        'id': pack_id,
        'enabled': enabled,
        'replaced': takeover['ids'],
        'tier': installed.get('tier', 'data'),
        'connectors': installed.get('connectors') or [],
        'vault': vault_report,
        'warning': installed.get('error') or '',
    }


def _manifest(thu_muc: Path) -> dict:
    """The pack manifest of an installed folder as a dict; {} when missing or unreadable."""
    path = _manifest_file(thu_muc)
    try:
        data = packs._doc_file(path) if path else {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _ban_kho_chinh_thuc(pid: str, sha: str) -> bool:
    """True when the OFFICIAL store index lists exactly this sha256 as the zip of this pack id.

    The index comes over HTTPS from the default store URL (a custom `store_url` does not count), so
    a pack id and hash found there were published by the NAOSO store, not picked by whoever built
    the zip."""
    try:
        import packs_store

        if packs_store.url_kho() != packs_store.STORE_MAC_DINH:
            return False
        for listing in packs_store._doc_cache().get('packs') or []:
            if not isinstance(listing, dict) or listing.get('id') != pid:
                continue
            listed_sha = str((listing.get('download') or {}).get('sha256') or '')
            return bool(sha) and listed_sha.lower() == sha.lower()
    except Exception:  # noqa: BLE001
        return False
    return False


def _bat_sau_cai(enable, thay: dict, pid: str, sha: str) -> bool:
    """On/off for a freshly installed pack: what the owner chose, or the replaced pack's state when
    (and only when) this zip is the official store's release of that pack id."""
    if enable:
        return True
    return bool(thay.get('enabled')) and _ban_kho_chinh_thuc(pid, sha)


def _plugin_pairs(old_plugins: list, new_plugins: list) -> dict:
    """Old plugin slug -> new one: same name means the same plugin, and one on each side pair up."""
    pairs = {slug: slug for slug in old_plugins if slug in new_plugins}
    if not pairs and len(old_plugins) == 1 and len(new_plugins) == 1:
        pairs = {old_plugins[0]: new_plugins[0]}
    return pairs


def _thay_the(ma_cu: list, pid: str, dich: Path) -> dict:
    """Pack `pid` replaces the packs `ma_cu` (new id): carry over what they left, then remove them.

    Carried over: each plugin's private data (`plugin-data/<slug>`: tokens, settings), the brain
    capability record (`packs-state/<id>.json`), and `plugin_aliases` so an `/ext/<old slug>/`
    address already pasted somewhere still reaches the new plugin. The old pack's connections and
    brain capabilities are NOT deleted: they belong to the new pack now. A step that fails is logged
    and skipped; the new pack is already in place, and a missing piece of old data is no reason to
    fail the whole install."""
    ledger = doc_so()
    result = {'ids': [], 'enabled': False, 'aliases': {}, 'errors': []}
    errors = result['errors']
    new_plugins = _plugin_folders(dich)
    plugin_data = STATE_DIR / 'plugin-data'
    for old_id in ma_cu:
        old_row = ledger.get(old_id)
        if old_id == pid or not isinstance(old_row, dict):
            continue
        result['ids'].append(old_id)
        result['enabled'] = result['enabled'] or bool(old_row.get('enabled', True))
        old_plugins = [str(slug) for slug in (old_row.get('plugins') or [])]
        pairs = _plugin_pairs(old_plugins, new_plugins)
        # Aliases from an even older rename keep pointing on to the new name.
        for alias, target in (old_row.get('plugin_aliases') or {}).items():
            if target in pairs:
                result['aliases'][str(alias)] = pairs[target]
        for old_slug, new_slug in pairs.items():
            if old_slug == new_slug:
                continue
            result['aliases'][old_slug] = new_slug
            source, destination = plugin_data / old_slug, plugin_data / new_slug
            try:
                if source.is_dir() and not destination.exists():
                    source.replace(destination)
            except OSError as exc:
                errors.append(f'plugin-data {old_slug}: {exc}')
        try:
            import plugins_host

            for slug in old_plugins:
                plugins_host.unload(slug)
        except Exception as exc:
            errors.append(f'unload {old_id}: {exc}')
        try:
            import pack_vault

            old_record, new_record = pack_vault._so_path(old_id), pack_vault._so_path(pid)
            if old_record.is_file() and not new_record.exists():
                old_record.replace(new_record)
        except OSError as exc:
            errors.append(f'packs-state {old_id}: {exc}')
        old_dir = packs.PACKS_DIR / old_id
        if old_dir.is_dir() and packs.PACKS_DIR.resolve() in old_dir.resolve().parents:
            trash = packs.PACKS_DIR / f'.trash-{old_id}-{int(_now())}'
            try:
                old_dir.replace(trash)
                shutil.rmtree(trash, ignore_errors=True)
            except OSError as exc:
                errors.append(f'{old_id}: {exc}')
    for message in errors:
        print(f'[packs] thay gói cũ bằng {pid}: {message}', file=sys.stderr)
    if result['ids']:
        try:
            import plugins_host

            plugins_host.invalidate()
        except Exception:
            pass
        packs.invalidate()
    return result


def _digest_ma(thu_muc: Path) -> str:
    """SHA256 over every .py file of the pack, in path order; '' when the pack has no code.

    plugins_host computes the same value at load time and compares, so both must agree bit for bit:
    for each file, its slash-separated relative path (UTF-8) and then its bytes."""
    digest = hashlib.sha256()
    hashed_any = False
    for path in sorted(thu_muc.rglob('*.py')):
        try:
            relative = _slash_path(str(path.relative_to(thu_muc)))
            digest.update(relative.encode('utf-8'))
            digest.update(path.read_bytes())
        except OSError:
            continue
        hashed_any = True
    return digest.hexdigest() if hashed_any else ''


def dat_bat_tat(pid: str, bat: bool) -> dict:
    """Switch an installed pack on or off in the ledger."""
    ledger = doc_so()
    if pid not in ledger:
        return {
            'ok': False,
            'error': _say(
                'gói này không có trong sổ cài đặt', 'this pack is not in the install ledger'
            ),
        }
    ledger[pid]['enabled'] = bool(bat)
    _ghi_so(ledger)
    return {'ok': True, 'enabled': bool(bat)}


# ---------------------------------------------------------------- removal


def quet_tuong_thich() -> list:
    """At startup, switch OFF every pack whose `compat.app` range no longer fits this NAOSO version.

    Needed although the installer checked: `update.sh` runs `git pull` and `updater.py` runs
    `git reset --hard`, and neither runs the installer again. Without this pass the `compat` range
    would act once, at the first install, and be decoration after that.

    OFF rather than deleted, with the reason recorded: downgrade NAOSO and upgrade again, and the
    pack simply runs again."""
    disabled = []
    ledger = doc_so()
    changed = False
    for installed in packs.installed():
        pack_id = installed['id']
        row = ledger.get(pack_id)
        if not row or not row.get('enabled', True):
            continue
        manifest_path = _manifest_file(Path(installed['dir']))
        if manifest_path is None:
            continue
        try:
            app_range = ((packs._doc_file(manifest_path) or {}).get('compat') or {}).get('app')
        except Exception:
            continue
        fits, why = packs._hop_compat(app_range)
        if fits:
            continue
        row['enabled'] = False
        row['disabled_reason'] = why
        changed = True
        disabled.append({'id': pack_id, 'reason': why})
        print(f"[packs] tắt '{pack_id}': {why}", file=sys.stderr)
    if changed:
        _ghi_so(ledger)
    return disabled


def _folder_bytes(folder: Path) -> int:
    try:
        return sum(f.stat().st_size for f in folder.rglob('*') if f.is_file())
    except OSError:
        return 0


def ke_hoach_go(pid: str) -> dict:
    """What removing this pack takes away. The removal dialog is drawn from exactly this."""
    installed = next((p for p in packs.installed() if p['id'] == pid), None)
    if installed is None:
        return {'ok': False, 'error': _say('không tìm thấy gói', 'pack not found')}
    pack_connectors = set(installed['connectors'])
    try:
        import mcp_store

        connections = [
            {'id': c['id'], 'label': c.get('label') or c['id']}
            for c in mcp_store.list_connections()
            if c.get('connector_id') in pack_connectors
        ]
    except Exception:
        connections = []
    pack_dir = Path(installed['dir'])
    data_root = STATE_DIR / 'plugin-data'
    plugin_data = []
    if data_root.is_dir():
        plugin_data = [
            entry.name
            for entry in data_root.iterdir()
            if entry.is_dir() and (pack_dir / 'plugins' / entry.name).is_dir()
        ]
    try:
        import pack_vault

        vault = pack_vault.ke_hoach_go(pid)
    except Exception:
        vault = {'xoa': [], 'giu': []}
    return {
        'ok': True,
        'id': pid,
        'name': installed['name'],
        'tier': installed['tier'],
        'connectors': installed['connectors'],
        'connections': connections,
        'bytes': _folder_bytes(pack_dir),
        'plugin_data': plugin_data,
        'vault': vault,
    }


async def go(pid: str, *, purge_data: bool = False, purge_audit: bool = False) -> dict:
    """Remove the pack and what hangs off it. Connections made from its connectors go WITH it.

    Why keeping them is not offered: an orphaned connection is still a row with its command, url
    and secret. `mcp_store.resolved` now refuses to build a dial spec for it, so it cannot run, but
    a dead row carrying a credential is still a credential left lying around. The dialog names each
    one and the owner confirms first; that is where the decision is made, not in a hidden checkbox."""
    plan = ke_hoach_go(pid)
    if not plan.get('ok'):
        return plan
    report = {'ok': True, 'id': pid, 'connections_purged': [], 'errors': []}
    errors = report['errors']

    import purge

    for connection in plan['connections']:
        label = connection['label']
        try:
            outcome = await purge.purge_connection(
                connection['id'], mode='trash', purge_audit=purge_audit
            )
            if outcome.get('busy'):
                return {
                    'ok': False,
                    'busy': True,
                    'error': _say(
                        f"Kết nối '{label}' đang chạy dở một việc. Chờ nó xong rồi gỡ.",
                        f"Connection '{label}' is in the middle of a job. "
                        'Wait for it to finish, then uninstall.',
                    ),
                }
            report['connections_purged'].append(label)
        except Exception as exc:
            errors.append(f'{label}: {exc}')

    # STOP the pack's plugins before touching the folder: `unload` runs on_unload and drops the
    # module from sys.modules. Skip it and the pack is gone while its code still lives in the
    # process, along with any thread or socket it opened.
    try:
        import plugins_host

        for slug in (doc_so().get(pid) or {}).get('plugins') or []:
            plugins_host.unload(slug)
        plugins_host.invalidate()
    except Exception as exc:
        errors.append(_say(f'dừng plugin của gói: {exc}', f'stopping the pack plugins: {exc}'))

    pack_dir = packs.PACKS_DIR / pid
    if pack_dir.is_dir() and packs.PACKS_DIR.resolve() in pack_dir.resolve().parents:
        trash = packs.PACKS_DIR / f'.trash-{pid}-{int(_now())}'
        try:
            pack_dir.replace(trash)
            shutil.rmtree(trash, ignore_errors=True)
        except OSError as exc:
            errors.append(_say(f'xoá thư mục gói: {exc}', f'deleting the pack folder: {exc}'))

    if purge_data:
        data_root = STATE_DIR / 'plugin-data'
        for slug in plan.get('plugin_data') or []:
            data_dir = data_root / slug
            if data_dir.is_dir() and data_root.resolve() in data_dir.resolve().parents:
                shutil.rmtree(data_dir, ignore_errors=True)

    # Remove the brain capabilities, and ONLY those still untouched. Whatever the owner edited is
    # kept and reported: the pack reinstalls in three seconds, what they wrote does not.
    try:
        import pack_vault

        report['vault'] = pack_vault.go(pid)
    except Exception as exc:
        errors.append(
            _say(f'dọn năng lực trong brain: {exc}', f'cleaning capabilities in the brain: {exc}')
        )

    ledger = doc_so()
    ledger.pop(pid, None)
    _ghi_so(ledger)
    try:
        import pack_rollback

        pack_rollback.forget(pid)
    except Exception as exc:
        errors.append(f'packs-previous: {exc}')

    try:
        import mcp_hub

        mcp_hub.invalidate_cache()
    except Exception as exc:
        errors.append(_say(f'làm mới cache: {exc}', f'refreshing the cache: {exc}'))
    return report
