"""Let the model create, read, edit and remove USER plugins in place (the `naota_plugin` tool).

Before this module, a chat request for a plugin ended with Naota offering a zip for the owner
to download and upload again: API engines can only write inside the vault, and CLI engines may
not be allowed to write under `<NAOTA_STATE_DIR>`, so there was no way to put a plugin where the
app loads it. Every engine now reaches this module through one hub tool
(`system/plugins/naota-plugin`).

Rules that no argument can bend:

* The model never turns a plugin on. A new plugin is written with `enabled: false`. An update
  that touches code (.py) or what the manifest declares (anything besides name, description,
  version, author) is written with `enabled: false` too, so the owner reviews it before turning
  it back on. An update to the description alone keeps the current state.
* Only user plugins are touched: the global folder (`<NAOTA_STATE_DIR>/plugins`, all brains) or
  this brain's `<vault>/plugins`. Slugs of bundled plugins and store packs are refused, and so
  are tool names already taken by the core or a bundled plugin.
* Files must be relative (no `..`, no absolute path, nothing hidden, no symlinks), with an
  allowed extension and within size and count limits. plugin.yaml is read with the safe loader
  and a size cap. Every .py is compiled, never imported or run; one syntax error refuses the
  whole write and leaves the disk untouched.
* A write replaces the plugin folder in one step: the new folder is assembled in a hidden
  staging folder beside the plugin folders (same filesystem), the old one is moved to
  `.naota-authoring/bak/<slug>` (a manual one-step undo) and the new one is renamed into place.
  Hidden folders are never scanned as plugins.
* The plugin loader's cache is dropped here right after the swap; the caller then runs
  `refresh_hub()` on the event loop and `rebuild_index()`.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Tuple

import yaml
import fastyaml

import localefmt
import plugins_host
from config import STATE_DIR

ALLOWED_EXT = frozenset({'.py', '.yaml', '.yml', '.md', '.txt', '.json'})
MAX_FILE_BYTES = 200_000
MAX_TOTAL_BYTES = 600_000
MAX_FILES = 40
MAX_DEPTH = 3
MAX_MANIFEST_BYTES = 20_000
READ_FILE_CHARS = 60_000
READ_TOTAL_CHARS = 150_000

STAGING = '.naota-authoring'

_IGNORED_FOLDERS = frozenset({'__pycache__'})
_MANIFEST_NAMES = ('plugin.yaml', 'plugin.yml')
_PROTECTED_FILES = frozenset({'plugin.yaml', 'plugin.yml', 'plugin.py'})
_USER_SOURCES = ('user', 'vault')

# Manifest keys that only tell people about the plugin. Any other key (tools, hooks, min_mode,
# pages, HTTP routes, whatever a later loader reads) is part of what actually runs.
_DESCRIPTIVE_KEYS = frozenset({'name', 'description', 'version', 'author', 'enabled', 'slug'})

# Plugins created through this tool. Only these may be deleted by it; a plugin the owner
# installed some other way is never removed from chat.
_LEDGER = STATE_DIR / 'plugin-authoring.json'


class AuthoringError(Exception):
    """The request was refused. The model reads the message, so it says what to do instead."""


# ---------------------------------------------------------------- small helpers


def _refuse(vi: str, en: str, **fields) -> AuthoringError:
    return AuthoringError(localefmt.chu(vi, en, **fields))


def _note(warnings: List[str], vi: str, en: str, **fields) -> None:
    warnings.append(localefmt.chu(vi, en, **fields))


def _is_descriptive(key) -> bool:
    name = str(key or '')
    if name in _DESCRIPTIVE_KEYS:
        return True
    return name.startswith('name_') or name.startswith('description_')


def _plugins_root(scope: str, vault_root: Optional[str]) -> Path:
    if scope == 'global':
        return plugins_host.global_plugins_dir()
    if scope != 'brain':
        raise _refuse(
            'scope không hợp lệ: {s} (dùng global hoặc brain)',
            'Invalid scope: {s} (use global or brain)',
            s=repr(scope),
        )
    folder = plugins_host.vault_plugins_dir(vault_root)
    if folder is None:
        raise _refuse(
            'Không xác định được brain đang làm việc, nên không ghi được plugin riêng của brain. '
            "Dùng scope='global'.",
            'No working brain is known, so a brain-private plugin cannot be written. '
            "Use scope='global'.",
        )
    return folder


def _scope_for(source: str) -> str:
    """plugins_host names the global folder 'user'; everything else here is the brain's."""
    if source == 'user':
        return 'global'
    return 'brain'


def _system_tool_names() -> set:
    """Tools declared by bundled plugins, read from their manifests without running anything."""
    taken = set()
    try:
        for folder in plugins_host.BUNDLED_DIR.iterdir():
            if not folder.is_dir():
                continue
            manifest, _problem = plugins_host._read_manifest(folder)
            for tool in manifest.get('tools') or []:
                if isinstance(tool, str):
                    taken.add(str(tool))
    except OSError:
        pass
    return taken


def _store_pack_slugs() -> set:
    """Slugs of plugins that came inside an installed store pack, on or off."""
    slugs = set()
    try:
        import packs

        packs_root = Path(packs.PACKS_DIR)
        if not packs_root.is_dir():
            return slugs
        for pack in packs_root.iterdir():
            inner = pack / 'plugins'
            if not (pack.is_dir() and inner.is_dir()):
                continue
            slugs.update(entry.name for entry in inner.iterdir() if entry.is_dir())
    except Exception:
        pass
    return slugs


def _ledger_load() -> dict:
    try:
        data = json.loads(_LEDGER.read_text(encoding='utf-8'))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _ledger_id(scope: str, root: Path, slug: str) -> str:
    # The folder is hashed so the same slug in two brains gets two entries.
    folder_hash = hashlib.sha1(str(root.resolve()).encode('utf-8')).hexdigest()[:12]
    return f'{scope}:{folder_hash}:{slug}'


def _ledger_store(entry_id: str, record: Optional[dict]) -> None:
    """Save (or with record=None forget) one ledger entry. A failed write is logged, not raised."""
    ledger = _ledger_load()
    if record is None:
        ledger.pop(entry_id, None)
    else:
        ledger[entry_id] = record
    try:
        _LEDGER.parent.mkdir(parents=True, exist_ok=True)
        scratch = _LEDGER.with_suffix('.json.tmp')
        scratch.write_text(json.dumps(ledger, ensure_ascii=False, indent=1), encoding='utf-8')
        scratch.replace(_LEDGER)
    except OSError as exc:
        print(f'[plugin_authoring] ledger write failed: {exc}', file=sys.stderr)


# ---------------------------------------------------------------- checking what was sent


def clean_rel_path(raw) -> str:
    """Return the normalised relative path or raise AuthoringError. Pure string work, no disk."""
    text = str(raw or '').strip()
    if not text or '\x00' in text or '\\' in text:
        raise _refuse('Đường dẫn file không hợp lệ: {p}', 'Invalid file path: {p}', p=repr(raw))
    looks_absolute = text.startswith('/') or (len(text) > 1 and text[1] == ':')
    if looks_absolute:
        raise _refuse(
            'Chỉ nhận đường dẫn TƯƠNG ĐỐI trong thư mục plugin, không nhận {p}',
            'Only paths RELATIVE to the plugin folder are accepted, not {p}',
            p=repr(text),
        )
    pure = PurePosixPath(text)
    segments = pure.parts
    if not segments or any(seg in ('', '.', '..') for seg in segments):
        raise _refuse(
            "Đường dẫn không được chứa '..' hay '.': {p}",
            "A path may not contain '..' or '.': {p}",
            p=repr(text),
        )
    for seg in segments:
        if seg.startswith('.') or seg in _IGNORED_FOLDERS:
            raise _refuse(
                'Không ghi file ẩn hay thư mục ẩn: {p}',
                'Hidden files or folders are not written: {p}',
                p=repr(text),
            )
    if len(segments) > MAX_DEPTH:
        raise _refuse(
            'Thư mục lồng quá sâu (tối đa {n} cấp): {p}',
            'Folders nested too deep (max {n}): {p}',
            n=MAX_DEPTH,
            p=repr(text),
        )
    suffix = pure.suffix.lower()
    if suffix not in ALLOWED_EXT:
        raise _refuse(
            'Đuôi file {e} không được phép. Chỉ nhận: {ok}',
            'File type {e} is not allowed. Only: {ok}',
            e=repr(suffix or text),
            ok=', '.join(sorted(ALLOWED_EXT)),
        )
    return '/'.join(segments)


def _load_manifest_text(text: str) -> dict:
    if len(text.encode('utf-8')) > MAX_MANIFEST_BYTES:
        raise _refuse(
            'plugin.yaml quá lớn (tối đa {n} byte)',
            'plugin.yaml is too large (max {n} bytes)',
            n=MAX_MANIFEST_BYTES,
        )
    try:
        parsed = fastyaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise _refuse(
            'plugin.yaml không đọc được: {e}', 'plugin.yaml does not parse: {e}', e=str(exc)[:300]
        )
    if isinstance(parsed, dict):
        return parsed
    raise _refuse(
        'plugin.yaml phải là một bảng khoá: giá trị', 'plugin.yaml must be a key: value mapping'
    )


def _validate_manifest(source: dict, slug: str, warnings: List[str]) -> dict:
    """A checked copy of the manifest. Anything that would load wrongly is refused; gaps that
    still load (no name, no description) only add a warning."""
    manifest = dict(source)
    if manifest.get('min_mode') not in plugins_host.VALID_MIN_MODE:
        raise _refuse(
            'plugin.yaml phải khai min_mode là readonly (chỉ đọc/tính), safe (ghi file) hoặc full '
            '(hành động ra ngoài: gửi, đăng, đặt đơn, trả tiền), đúng với việc tool thật sự làm.',
            'plugin.yaml must declare min_mode as readonly (read or compute), safe (writes files) or '
            'full (outside actions: send, post, order, pay), matching what the tool really does.',
        )
    for list_key in ('tools', 'hooks'):
        names = manifest.get(list_key)
        if names is None:
            manifest[list_key] = []
            continue
        if isinstance(names, list) and all(isinstance(name, str) for name in names):
            continue
        raise _refuse(
            '{k} trong plugin.yaml phải là danh sách tên',
            '{k} in plugin.yaml must be a list of names',
            k=list_key,
        )
    taken = plugins_host._RESERVED_TOOLS | _system_tool_names()
    for tool in manifest['tools']:
        if not plugins_host._TOOL_RE.match(tool):
            raise _refuse(
                'Tên tool không hợp lệ: {t} (chữ thường a-z, số, gạch dưới)',
                'Invalid tool name: {t} (lowercase a-z, digits, underscore)',
                t=repr(tool),
            )
        if tool in taken:
            raise _refuse(
                'Tên tool {t} đã thuộc về Naota hoặc một plugin hệ thống. Đặt tên khác.',
                'The tool name {t} already belongs to Naota or a system plugin. Pick another name.',
                t=repr(tool),
            )
    if not str(manifest.get('name') or '').strip():
        manifest['name'] = slug
        _note(
            warnings,
            'plugin.yaml thiếu name, đã dùng slug.',
            'plugin.yaml had no name; used the slug.',
        )
    if not str(manifest.get('description') or '').strip():
        _note(
            warnings,
            'plugin.yaml thiếu description: engine sẽ không biết khi nào gọi tool.',
            'plugin.yaml has no description: engines will not know when to call the tool.',
        )
    manifest['slug'] = slug
    return manifest


def _literal_tool_names(source: str) -> Optional[set]:
    """Names plugin.py passes to `ctx.register_tool(...)`. None as soon as one of them is not a
    plain string literal (or the file does not parse), since then nothing can be compared."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    found = set()
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        target = call.func
        if not isinstance(target, ast.Attribute) or target.attr != 'register_tool':
            continue
        name_arg = None
        for keyword in call.keywords:
            if keyword.arg == 'name':
                name_arg = keyword.value
                break
        if name_arg is None and call.args:
            name_arg = call.args[0]
        if not isinstance(name_arg, ast.Constant) or not isinstance(name_arg.value, str):
            return None
        found.add(name_arg.value)
    return found


def _ensure_compiles(files: Dict[str, str]) -> None:
    for rel in sorted(files):
        if not rel.lower().endswith('.py'):
            continue
        try:
            compile(files[rel], rel, 'exec', dont_inherit=True)
        except SyntaxError as exc:
            raise _refuse(
                'Lỗi cú pháp ở {f} dòng {n}: {m}. Chưa ghi gì, sửa rồi gửi lại.',
                'Syntax error in {f} line {n}: {m}. Nothing was written; fix it and send again.',
                f=rel,
                n=exc.lineno or '?',
                m=exc.msg,
            )
        except ValueError as exc:
            raise _refuse(
                '{f} không biên dịch được: {m}', '{f} does not compile: {m}', f=rel, m=str(exc)
            )


def _normalise_files(files) -> Dict[str, str]:
    if files is None:
        return {}
    # Some engines send the object argument as JSON text: accept it instead of failing the turn.
    if isinstance(files, str) and files.strip().startswith('{'):
        try:
            files = json.loads(files)
        except ValueError:
            pass
    if not isinstance(files, dict):
        raise _refuse(
            'files phải là bảng {đường dẫn tương đối: nội dung chữ}',
            'files must be a map {relative path: text content}',
        )
    if len(files) > MAX_FILES:
        raise _refuse('Quá nhiều file (tối đa {n})', 'Too many files (max {n})', n=MAX_FILES)
    cleaned: Dict[str, str] = {}
    size_sum = 0
    for raw_path, content in files.items():
        rel = clean_rel_path(raw_path)
        if not isinstance(content, str):
            raise _refuse('Nội dung {p} phải là chữ', 'The content of {p} must be text', p=rel)
        if '\x00' in content:
            raise _refuse(
                '{p} chứa ký tự NUL (file nhị phân không được nhận)',
                '{p} contains a NUL character (binary files are not accepted)',
                p=rel,
            )
        size = len(content.encode('utf-8'))
        if size > MAX_FILE_BYTES:
            raise _refuse(
                '{p} quá lớn ({n} byte, tối đa {m})',
                '{p} is too large ({n} bytes, max {m})',
                p=rel,
                n=size,
                m=MAX_FILE_BYTES,
            )
        if rel in cleaned:
            raise _refuse('Trùng đường dẫn: {p}', 'Duplicate path: {p}', p=rel)
        size_sum += size
        cleaned[rel] = content
    if size_sum > MAX_TOTAL_BYTES:
        raise _refuse(
            'Tổng dung lượng quá lớn ({n} byte, tối đa {m})',
            'Total size too large ({n} bytes, max {m})',
            n=size_sum,
            m=MAX_TOTAL_BYTES,
        )
    if all(name in cleaned for name in _MANIFEST_NAMES):
        raise _refuse(
            'Chỉ gửi một trong plugin.yaml hoặc plugin.yml',
            'Send only one of plugin.yaml or plugin.yml',
        )
    return cleaned


def _runtime_part(manifest: dict) -> dict:
    """The manifest without its descriptive keys: what decides whether "what runs" changed."""
    runtime = {}
    for key, value in (manifest or {}).items():
        if not _is_descriptive(key):
            runtime[key] = value
    runtime['tools'] = list(runtime.get('tools') or [])
    runtime['hooks'] = list(runtime.get('hooks') or [])
    return runtime


# ---------------------------------------------------------------- what is on disk


def _collect_files(folder: Path) -> Tuple[List[Tuple[str, Path]], List[str]]:
    """Walk a plugin folder without following links. Returns ([(rel, path)] of plain files with
    an allowed extension, [rel] of everything else that was seen)."""
    usable: List[Tuple[str, Path]] = []
    other: List[str] = []
    for current, subdirs, names in os.walk(folder, followlinks=False):
        here = Path(current)
        subdirs[:] = sorted(
            sub
            for sub in subdirs
            if not (sub.startswith('.') or sub in _IGNORED_FOLDERS or (here / sub).is_symlink())
        )
        for name in sorted(names):
            path = here / name
            rel = path.relative_to(folder).as_posix()
            plain = not path.is_symlink() and not name.startswith('.')
            if plain and path.suffix.lower() in ALLOWED_EXT:
                usable.append((rel, path))
            else:
                other.append(rel)
    return usable, other


def _locate(slug: str, vault_root: Optional[str], scope: str = '') -> Optional[dict]:
    """The plugin with this slug: the copy that is in effect, or with `scope` the copy in that
    scope. None when there is no such plugin."""
    if not scope:
        return next(
            (entry for entry in plugins_host.describe(vault_root) if entry.get('slug') == slug),
            None,
        )
    folder = _plugins_root(scope, vault_root) / slug
    if not folder.is_dir() or folder.is_symlink():
        return None
    source = 'user' if scope == 'global' else 'vault'
    return {'slug': slug, 'source': source, 'dir': str(folder)}


def _require_slug(slug) -> str:
    cleaned = str(slug or '').strip()
    if not plugins_host.valid_slug(cleaned):
        raise _refuse('slug không hợp lệ: {s}', 'Invalid slug: {s}', s=repr(cleaned))
    return cleaned


# ---------------------------------------------------------------- operations


def list_plugins(vault_root: Optional[str]) -> dict:
    mine: List[dict] = []
    others: List[dict] = []
    for entry in plugins_host.describe(vault_root):
        if entry['source'] not in _USER_SOURCES:
            others.append(
                {'slug': entry['slug'], 'source': entry['source'], 'tools': entry['tools']}
            )
            continue
        mine.append(
            {
                'slug': entry['slug'],
                'name': entry['name'],
                'scope': _scope_for(entry['source']),
                'enabled': entry['enabled'],
                'loaded': entry['loaded'],
                'min_mode': entry['min_mode'],
                'tools': entry['tools'],
                'error': entry.get('error') or '',
            }
        )
    return {
        'user_plugins': mine,
        'system_and_pack_plugins_read_only': others,
        'note': 'Edit only user_plugins with op=write; system and pack plugins cannot be changed or cloned.',
    }


def read_plugin(slug: str, vault_root: Optional[str], scope: str = '') -> dict:
    slug = _require_slug(slug)
    found = _locate(slug, vault_root, scope)
    if found is None:
        raise _refuse(
            'Không có plugin {s}. Xem op=list.', 'No plugin {s}. See op=list.', s=repr(slug)
        )
    if found['source'] not in _USER_SOURCES:
        raise _refuse(
            '{s} là plugin hệ thống hoặc của gói, chỉ đọc qua trang Plugins, không sửa được.',
            '{s} is a system or pack plugin; it cannot be read or edited with this tool.',
            s=repr(slug),
        )
    folder = Path(found['dir'])
    usable, left_out = _collect_files(folder)
    contents: Dict[str, str] = {}
    cut_short: List[str] = []
    budget = READ_TOTAL_CHARS
    for rel, path in usable[:MAX_FILES]:
        try:
            text = path.read_text(encoding='utf-8', errors='replace')
        except OSError:
            left_out.append(rel)
            continue
        allowance = min(READ_FILE_CHARS, budget)
        if allowance <= 0:
            left_out.append(rel)
            continue
        if len(text) > allowance:
            cut_short.append(rel)
            text = text[:allowance]
        contents[rel] = text
        budget -= len(text)
    left_out.extend(rel for rel, _path in usable[MAX_FILES:])
    manifest, _problem = plugins_host._read_manifest(folder)
    return {
        'slug': slug,
        'scope': _scope_for(found['source']),
        'dir': str(folder),
        'enabled': bool(manifest.get('enabled', False)),
        'files': contents,
        'truncated': cut_short,
        'skipped': left_out,
    }


def _check_writable_slug(slug) -> str:
    slug = str(slug or '').strip()
    if not plugins_host.valid_slug(slug):
        raise _refuse(
            "slug không hợp lệ: {s}. Dùng chữ thường không dấu, số, '-', '_' hoặc '.', bắt đầu bằng chữ/số.",
            "Invalid slug: {s}. Use lowercase ASCII, digits, '-', '_' or '.', starting with a letter or digit.",
            s=repr(slug),
        )
    if slug in plugins_host._slug_bundled():
        raise _refuse(
            '{s} là plugin hệ thống đi kèm app, không sửa hay nhân bản được. Đặt slug khác.',
            '{s} is a system plugin that ships with the app; it cannot be edited or cloned. Pick another slug.',
            s=repr(slug),
        )
    if slug in _store_pack_slugs():
        raise _refuse(
            '{s} thuộc một gói trong Kho cài đặt. Đặt slug khác.',
            '{s} belongs to a pack from the Store. Pick another slug.',
            s=repr(slug),
        )
    return slug


def _read_existing(
    folder: Path, incoming: Dict[str, str], warnings: List[str]
) -> Tuple[Dict[str, str], dict]:
    """Text of every editable file of an installed plugin, and its manifest."""
    usable, left_out = _collect_files(folder)
    if left_out:
        _note(
            warnings,
            'Giữ nguyên các file không sửa được bằng tool này: {f}',
            'Kept files this tool cannot edit: {f}',
            f=', '.join(left_out[:10]),
        )
    current: Dict[str, str] = {}
    for rel, path in usable:
        try:
            current[rel] = path.read_text(encoding='utf-8')
        except (OSError, UnicodeDecodeError):
            raise _refuse(
                'Không đọc được {p} của plugin cũ, không ghi đè.',
                'Could not read {p} of the existing plugin; nothing was overwritten.',
                p=rel,
            )
    manifest, problem = plugins_host._read_manifest(folder)
    sends_manifest = any(name in incoming for name in _MANIFEST_NAMES)
    if problem and not sends_manifest:
        raise _refuse(
            'plugin.yaml hiện tại hỏng ({e}). Gửi kèm plugin.yaml mới.',
            'The current plugin.yaml is broken ({e}). Send a new plugin.yaml with it.',
            e=problem,
        )
    return current, manifest


def _warn_about_names(
    slug: str, manifest: dict, plugin_source: str, vault_root: Optional[str], warnings: List[str]
) -> None:
    """Warn when plugin.py registers other tools than declared, or a tool clashes with another
    plugin (the hub would then drop one of the two)."""
    declared = set(manifest.get('tools') or [])
    registered = _literal_tool_names(plugin_source)
    if registered is not None and registered != declared:
        _note(
            warnings,
            'tools trong plugin.yaml ({a}) khác tên tool plugin.py đăng ký ({b}).',
            'tools in plugin.yaml ({a}) differ from the names plugin.py registers ({b}).',
            a=', '.join(sorted(declared)) or '-',
            b=', '.join(sorted(registered)) or '-',
        )
    for entry in plugins_host.describe(vault_root):
        if entry['slug'] == slug:
            continue
        if declared & set(entry.get('tools') or []):
            _note(
                warnings,
                'Tên tool trùng với plugin {s}; hub sẽ bỏ qua một trong hai.',
                'A tool name clashes with plugin {s}; the hub will skip one of them.',
                s=entry['slug'],
            )


def _swap_in(
    root: Path,
    folder: Path,
    slug: str,
    files: Dict[str, str],
    replacing: bool,
    unload_first: bool,
    backup: Path,
) -> None:
    """Build the new plugin folder in staging and move it into place, keeping the old one as the
    backup. Raises AuthoringError on any filesystem failure; the disk is then as it was."""
    staged = root / STAGING / f'tmp-{slug}-{uuid.uuid4().hex[:8]}'
    try:
        staged.mkdir(parents=True, exist_ok=False)
        for rel, content in files.items():
            target = staged / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding='utf-8')
        if not replacing:
            root.mkdir(parents=True, exist_ok=True)
            os.replace(staged, folder)
            return
        # Files this tool does not manage travel along untouched.
        for rel in skipped_to_copy(folder):
            copy_to = staged / rel
            copy_to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(folder / rel, copy_to, follow_symlinks=False)
        if unload_first:
            plugins_host.unload(slug)
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        backup.parent.mkdir(parents=True, exist_ok=True)
        os.replace(folder, backup)
        try:
            os.replace(staged, folder)
        except OSError:
            os.replace(backup, folder)  # put the old version back before reporting
            raise
    except AuthoringError:
        raise
    except OSError as exc:
        raise _refuse(
            'Ghi plugin lỗi: {e}. Chưa có gì thay đổi.',
            'Writing the plugin failed: {e}. Nothing changed.',
            e=f'{type(exc).__name__}: {exc}',
        )
    finally:
        if staged.exists():
            shutil.rmtree(staged, ignore_errors=True)


def write_plugin(
    slug: str, files, vault_root: Optional[str], scope: str = 'global', remove=None
) -> dict:
    """Create or update a user plugin. Returns the result; raises AuthoringError when refused."""
    slug = _check_writable_slug(slug)
    scope = str(scope or 'global').strip().lower()
    root = _plugins_root(scope, vault_root)
    incoming = _normalise_files(files)
    dropping = sorted({clean_rel_path(item) for item in (remove or [])})
    warnings: List[str] = []

    folder = root / slug
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        raise _refuse(
            '{p} không phải thư mục plugin thường, không ghi đè.',
            '{p} is not a plain plugin folder; it is not overwritten.',
            p=str(folder),
        )
    updating = folder.is_dir()

    if updating:
        current, previous_manifest = _read_existing(folder, incoming, warnings)
        if not incoming and not dropping:
            raise _refuse('Không có file nào để ghi.', 'No files to write.')
    else:
        current, previous_manifest = {}, {}
        if dropping:
            raise _refuse(
                'Plugin chưa có nên không có gì để xoá.',
                'The plugin does not exist yet, so nothing can be removed.',
            )
        has_manifest = any(name in incoming for name in _MANIFEST_NAMES)
        if not has_manifest or 'plugin.py' not in incoming:
            raise _refuse(
                'Tạo plugin mới cần ít nhất plugin.yaml và plugin.py.',
                'A new plugin needs at least plugin.yaml and plugin.py.',
            )
    for rel in dropping:
        if rel in _PROTECTED_FILES or rel in incoming:
            raise _refuse('Không xoá được {p}.', 'Cannot remove {p}.', p=rel)
        if rel not in current:
            raise _refuse('Không có file {p} để xoá.', 'There is no file {p} to remove.', p=rel)

    # The folder as it will look once written.
    new_manifest_name = next((name for name in _MANIFEST_NAMES if name in incoming), '')
    result_files = {rel: text for rel, text in current.items() if rel not in dropping}
    if new_manifest_name:
        for name in _MANIFEST_NAMES:
            result_files.pop(name, None)
    result_files.update(incoming)
    if len(result_files) > MAX_FILES:
        raise _refuse('Quá nhiều file (tối đa {n})', 'Too many files (max {n})', n=MAX_FILES)
    if sum(len(text.encode('utf-8')) for text in result_files.values()) > MAX_TOTAL_BYTES:
        raise _refuse(
            'Tổng dung lượng plugin quá lớn (tối đa {m} byte)',
            'The plugin is too large in total (max {m} bytes)',
            m=MAX_TOTAL_BYTES,
        )
    if 'plugin.py' not in result_files:
        raise _refuse('Plugin cần plugin.py.', 'A plugin needs plugin.py.')
    for rel, text in result_files.items():
        if not (rel.endswith('.json') and rel in incoming):
            continue
        try:
            json.loads(text)
        except ValueError as exc:
            _note(
                warnings,
                '{p} không phải JSON hợp lệ: {e}',
                '{p} is not valid JSON: {e}',
                p=rel,
                e=str(exc)[:120],
            )
    _ensure_compiles(result_files)

    if new_manifest_name:
        raw_manifest = _load_manifest_text(incoming[new_manifest_name])
    else:
        raw_manifest = previous_manifest
    manifest = _validate_manifest(raw_manifest, slug, warnings)
    _warn_about_names(slug, manifest, result_files['plugin.py'], vault_root, warnings)

    # Decide whether the plugin may stay on: only when nothing that runs has changed.
    if updating:
        code_touched = any(
            rel.endswith('.py') and current.get(rel) != text for rel, text in incoming.items()
        ) or any(rel.endswith('.py') for rel in dropping)
        declarations_touched = _runtime_part(manifest) != _runtime_part(previous_manifest)
        was_on = bool(previous_manifest.get('enabled', False))
    else:
        code_touched, declarations_touched, was_on = True, False, False
    stays_on = was_on and not code_touched and not declarations_touched
    manifest['enabled'] = stays_on
    # Always written back as plugin.yaml, the name the loader looks for first.
    result_files.pop('plugin.yml', None)
    result_files['plugin.yaml'] = yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False)

    backup = root / STAGING / 'bak' / slug
    _swap_in(root, folder, slug, result_files, updating, was_on, backup)

    ledger_entry = _ledger_id(scope, root, slug)
    if not updating:
        created_at = time.strftime('%Y-%m-%dT%H:%M:%S')
        _ledger_store(ledger_entry, {'created': created_at, 'dir': str(folder)})
    plugins_host.invalidate()

    if scope == 'global' and vault_root:
        brain_root = plugins_host.vault_plugins_dir(vault_root)
        if brain_root is not None and (brain_root / slug).is_dir():
            _note(
                warnings,
                'Brain này có plugin riêng cùng slug, bản đó che bản toàn cục ở đây.',
                'This brain has a private plugin with the same slug; it hides the global one here.',
            )

    turned_off = updating and was_on and not stays_on
    return {
        'ok': True,
        'op': 'write',
        'slug': slug,
        'scope': scope,
        'path': str(folder),
        'created': not updating,
        'enabled': stays_on,
        'switched_off': turned_off,
        'code_changed': bool(code_touched),
        'declarations_changed': bool(declarations_touched),
        'files': sorted(result_files),
        'removed': dropping,
        'backup': str(backup) if updating else '',
        'warnings': warnings,
        'tell_owner': _owner_message(stays_on, turned_off),
    }


def _owner_message(stays_on: bool, turned_off: bool) -> str:
    if stays_on:
        return localefmt.chu(
            'Chỉ sửa phần mô tả, plugin vẫn BẬT như trước.',
            'Only the description changed; the plugin stays ON as before.',
        )
    if turned_off:
        return localefmt.chu(
            'Mã hoặc khai báo đã đổi nên plugin đã được TẮT. Đọc lại thay đổi rồi bật ở trang Plugins.',
            'The code or declarations changed, so the plugin was switched OFF. Review the change, then turn it on in the Plugins page.',
        )
    return localefmt.chu(
        'Plugin đã cài và đang TẮT. Bật nó ở trang Plugins khi đã xem mã.',
        'The plugin is installed and OFF. Turn it on in the Plugins page once you have read the code.',
    )


def skipped_to_copy(pdir: Path) -> List[str]:
    """Plain files of an installed plugin that this tool does not manage (other extensions); they
    are copied over unchanged. Symlinks and hidden entries are deliberately left behind so the new
    folder holds ordinary files only."""
    _usable, other = _collect_files(pdir)
    carried = []
    for rel in other:
        path = pdir / rel
        if not path.is_file() or path.is_symlink():
            continue
        if any(part.startswith('.') for part in PurePosixPath(rel).parts):
            continue
        carried.append(rel)
    return carried


def delete_plugin(slug: str, vault_root: Optional[str], scope: str = '') -> dict:
    """Remove a user plugin that this tool created and that is switched off. The folder goes to
    the backup slot, so it can still be put back by hand. Everything else is the Plugins page's job."""
    slug = _require_slug(slug)
    found = _locate(slug, vault_root, scope)
    if found is None or found['source'] not in _USER_SOURCES:
        raise _refuse(
            'Không có plugin người dùng {s}.', 'There is no user plugin {s}.', s=repr(slug)
        )
    owner_scope = _scope_for(found['source'])
    root = _plugins_root(owner_scope, vault_root)
    folder = root / slug
    ledger_entry = _ledger_id(owner_scope, root, slug)
    if ledger_entry not in _ledger_load():
        raise _refuse(
            'Plugin {s} không do Naota tạo trong chat, nên chỉ gỡ được ở trang Plugins.',
            'Plugin {s} was not created by Naota in chat, so only the Plugins page can remove it.',
            s=repr(slug),
        )
    manifest, _problem = plugins_host._read_manifest(folder)
    if manifest.get('enabled'):
        raise _refuse(
            'Plugin {s} đang BẬT. Chủ phải tắt nó ở trang Plugins trước.',
            'Plugin {s} is ON. The owner has to turn it off in the Plugins page first.',
            s=repr(slug),
        )
    backup = root / STAGING / 'bak' / slug
    try:
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        backup.parent.mkdir(parents=True, exist_ok=True)
        plugins_host.unload(slug)
        os.replace(folder, backup)
    except OSError as exc:
        raise _refuse(
            'Xoá plugin lỗi: {e}',
            'Removing the plugin failed: {e}',
            e=f'{type(exc).__name__}: {exc}',
        )
    _ledger_store(ledger_entry, None)
    plugins_host.invalidate()
    message = localefmt.chu(
        'Đã gỡ plugin. Bản sao lưu nằm ở {p}.',
        'The plugin was removed. A backup is kept at {p}.',
        p=str(backup),
    )
    return {
        'ok': True,
        'op': 'delete',
        'slug': slug,
        'scope': owner_scope,
        'backup': str(backup),
        'tell_owner': message,
    }


def refresh_hub() -> None:
    """Clear the hub's tool cache so every engine sees the change on its next turn. Run it on the
    event loop thread, as the /plugins routes do: it also recycles MCP client sessions."""
    try:
        import mcp_hub

        mcp_hub.invalidate_cache()
    except Exception as exc:
        print(f'[plugin_authoring] hub cache refresh failed: {exc}', file=sys.stderr)


def rebuild_index(vault_root: Optional[str]) -> None:
    """Regenerate the brain's operations index (Naota/index.md) if the server module is loaded."""
    server = sys.modules.get('main')
    if not vault_root or server is None:
        return
    rebuild = getattr(server, 'rebuild_naota_index', None)
    if not callable(rebuild):
        return
    try:
        rebuild(str(vault_root))
    except Exception as exc:
        print(f'[plugin_authoring] index rebuild failed: {exc}', file=sys.stderr)
