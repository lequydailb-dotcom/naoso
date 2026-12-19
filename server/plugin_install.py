"""Install a single plugin from a .zip (the "Install from .zip" button on the Plugins page).

This module does not unpack zips itself. All archive rules (path traversal, absolute paths,
symlinks hidden in `external_attr`, ignored archive modes, size and compression-ratio limits,
sensitive names, zip format only) are enforced by `pack_install.extract_checked`, which is
called here as is. Tightening a rule there therefore protects both installers.

Two steps, as with packs:
  inspect()  unpacks into `STATE_DIR/plugins-staging/<sha16>/<slug>/`, a folder outside the
             plugins directory so a half-checked plugin can never load, and returns exactly what
             the confirmation screen shows, including the zip's sha256.
  install()  only continues when the caller passes that same sha256 back, so the person
             installs precisely what they reviewed.

Plugin rules on top of the archive rules:
  * One plugin per zip: `plugin.yaml` plus `plugin.py` (or `__init__.py`), either at the top or
    inside a single wrapper folder. A complete store pack (has `naota-pack.yaml`) comes back as
    `kind: pack` and the route hands it to the pack installer, which is the stricter path.
  * No compiled or native code (`.pyc`, `.so`, ...). The screen lists readable sources, and a
    `.pyc` whose hash nobody checks could run something other than those sources.
  * The slug must satisfy `plugins_host.valid_slug` and must not reuse the name of a bundled
    plugin or of a plugin shipped in a store pack. Overwriting an existing GLOBAL user plugin
    requires `replace=True`, which the dashboard sends only after the person turns on
    "Replace the installed version".
  * Whatever the zip says, the installed manifest is written with `enabled: false`: user
    plugins start switched off and the owner turns them on in the app (see CLAUDE.md).
"""

from __future__ import annotations

import ast
import hashlib
import shutil
import sys
import time
from contextlib import suppress
from pathlib import Path

import yaml

import fastyaml
import localefmt
import pack_install
import packs
import plugins_host
from config import STATE_DIR

STAGING = STATE_DIR / 'plugins-staging'
MANIFEST_NAMES = ('plugin.yaml', 'plugin.yml')
# Refused outright: the confirmation screen can only show readable source files.
BINARY_CODE = ('.pyc', '.pyo', '.so', '.pyd', '.dll', '.dylib')
# How many file rows the confirmation screen receives.
FILES_SHOWN = 200

_DEFAULT_MIN_MODE = 'readonly'
# Positional index of min_mode in register_tool(name, ..., min_mode).
_MIN_MODE_ARG_INDEX = 5


def _failure(stage: str, vi: str, en: str, **extra) -> dict:
    result = {'ok': False, 'stage': stage, 'error': localefmt.chu(vi, en)}
    result.update(extra)
    return result


def _first_file(folder: Path, names):
    for name in names:
        candidate = folder / name
        if candidate.is_file():
            return candidate
    return None


def _manifest_file(folder: Path):
    return _first_file(folder, MANIFEST_NAMES)


def _entry(folder: Path):
    return _first_file(folder, plugins_host._ENTRY_FILES)


def _posix_relative(path: Path, base: Path) -> str:
    return str(path.relative_to(base)).replace('\\', '/')


def _read_manifest(path: Path):
    """Return (manifest, None) or (None, error), with the size cap and loader used for packs."""
    if path.stat().st_size > pack_install.MAX_MANIFEST:
        return None, _failure('validate', 'plugin.yaml quá lớn', 'plugin.yaml is too large')
    try:
        manifest = fastyaml.safe_load(path.read_text(encoding='utf-8'))
    except Exception as exc:  # noqa: BLE001
        return None, _failure('validate', f'plugin.yaml lỗi: {exc}', f'plugin.yaml error: {exc}')
    if isinstance(manifest, dict):
        return manifest, None
    return None, _failure(
        'validate',
        'plugin.yaml phải là một bảng khoá: giá trị',
        'plugin.yaml must be a key: value mapping',
    )


def _pack_slugs() -> set[str]:
    """Slugs of plugins shipped inside any store pack, enabled or not."""
    slugs = set()
    try:
        slugs.update(folder.name for _pack_id, folder in packs.plugin_dirs())
    except Exception as exc:  # noqa: BLE001
        print(f'[plugin-zip] pack plugins: {exc}', file=sys.stderr)
    for entry in (pack_install.doc_so() or {}).values():
        slugs.update((entry or {}).get('plugins') or [])
    return slugs


def _name_taken(slug: str, owner_vi: str, owner_en: str, code: str) -> dict:
    return _failure(
        'validate',
        f"'{slug}' trùng tên {owner_vi}. Đổi slug trong plugin.yaml rồi thử lại.",
        f"'{slug}' is the name of {owner_en}. Change the slug in plugin.yaml and try again.",
        code=code,
    )


def _reserved_slug_error(slug: str) -> dict:
    """An error when this slug is reserved and can never come from a zip; {} otherwise."""
    bundled = plugins_host._slug_bundled()
    if slug in bundled:
        return _name_taken(
            slug, 'một plugin có sẵn của Naota', 'a built-in Naota plugin', 'bundled'
        )
    if slug in _pack_slugs():
        return _name_taken(
            slug,
            'một plugin đến từ gói trong Naota Store',
            'a plugin from a Naota Store pack',
            'pack',
        )
    return {}


def _string_constant(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_register_tool(node) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return isinstance(func, ast.Attribute) and func.attr == 'register_tool'


def _register_tool_calls(source_text: str):
    """(name, min_mode) of each `<x>.register_tool(...)` call in the source; it is never run."""
    try:
        module = ast.parse(source_text)
    except (SyntaxError, ValueError):
        return
    calls = [node for node in ast.walk(module) if _is_register_tool(node)]
    for node in calls:
        keywords = {item.arg: item.value for item in node.keywords if item.arg}
        positional = node.args
        name = _string_constant(keywords.get('name'))
        if not name and positional:
            name = _string_constant(positional[0])
        mode = _string_constant(keywords.get('min_mode'))
        if not mode and len(positional) > _MIN_MODE_ARG_INDEX:
            mode = _string_constant(positional[_MIN_MODE_ARG_INDEX])
        yield name, mode


def declared_tools(manifest: dict, sources: dict) -> list[dict]:
    """Tools as [{name, min_mode}], from the manifest `tools` list and from `register_tool(...)`
    calls found by parsing (never running) the sources. For display only: the code decides."""
    valid_modes = plugins_host.VALID_MIN_MODE
    fallback = str(manifest.get('min_mode') or _DEFAULT_MIN_MODE)
    if fallback not in valid_modes:
        fallback = _DEFAULT_MIN_MODE
    # Insertion order is the display order; the value is the declared mode or None.
    modes: dict = {}

    def note(raw_name, mode):
        if not isinstance(raw_name, str):
            return
        tool_name = raw_name.strip()
        if not tool_name:
            return
        modes.setdefault(tool_name, None)
        if mode in valid_modes:
            modes[tool_name] = mode

    for item in manifest.get('tools') or []:
        if isinstance(item, dict):
            note(item.get('name'), item.get('min_mode'))
        elif isinstance(item, str):
            note(item, None)
    for source_text in sources.values():
        for tool_name, mode in _register_tool_calls(source_text):
            note(tool_name, mode)
    return [{'name': tool_name, 'min_mode': mode or fallback} for tool_name, mode in modes.items()]


def _check_tree(folder: Path) -> dict:
    """Shape rules for an unpacked plugin tree; {} when nothing is wrong."""
    for path in folder.rglob('*'):
        if not path.is_file():
            continue
        compiled = path.suffix.lower() in BINARY_CODE or '__pycache__' in path.parts
        if compiled:
            where = _posix_relative(path, folder)
            return _failure(
                'validate',
                f'không nhận mã đã biên dịch: {where}',
                f'compiled code is not accepted: {where}',
            )
    return {}


def _validate_staged(raw: Path, root_name: str):
    """Return (manifest, slug, None) for a valid plugin tree, else (None, None, error)."""
    problem = _check_tree(raw)
    if problem:
        return None, None, problem
    manifest_path = _manifest_file(raw)
    if manifest_path is None:
        return (
            None,
            None,
            _failure(
                'validate',
                'không thấy plugin.yaml ở gốc tệp nén (hoặc trong một thư mục duy nhất)',
                'no plugin.yaml at the top of the archive (or inside its one folder)',
            ),
        )
    manifest, problem = _read_manifest(manifest_path)
    if problem:
        return None, None, problem
    entry_file = _entry(raw)
    if entry_file is None:
        return (
            None,
            None,
            _failure(
                'validate',
                'thiếu plugin.py cạnh plugin.yaml',
                'plugin.py is missing next to plugin.yaml',
            ),
        )
    slug = str(manifest.get('slug') or root_name or '').strip()
    if not plugins_host.valid_slug(slug):
        return (
            None,
            None,
            _failure(
                'validate',
                f'slug không hợp lệ: {slug!r} (chữ thường không dấu, số, . _ -)',
                f'invalid slug: {slug!r} (lowercase ASCII, digits, . _ -)',
            ),
        )
    problem = _reserved_slug_error(slug)
    if problem:
        return None, None, problem
    return manifest, slug, None


def _list_files(folder: Path):
    """Every file as {path, size} in sorted order, total bytes, and the text of each .py file."""
    rows, sources = [], {}
    for path in sorted(folder.rglob('*')):
        if not path.is_file():
            continue
        where = _posix_relative(path, folder)
        rows.append({'path': where, 'size': path.stat().st_size})
        if path.suffix == '.py':
            with suppress(OSError):
                sources[where] = path.read_text(encoding='utf-8', errors='replace')
    return rows, sum(row['size'] for row in rows), sources


def _installed_copy(slug: str):
    installed = plugins_host.GLOBAL_DIR / slug
    if not installed.is_dir():
        return None
    old_manifest = plugins_host._read_manifest(installed)[0] or {}
    return {
        'version': str(old_manifest.get('version') or ''),
        'enabled': bool(old_manifest.get('enabled')),
    }


def _shadowed_by_vault(vault_root: str, slug: str) -> bool:
    if not vault_root:
        return False
    vault_dir = plugins_host.vault_plugins_dir(vault_root)
    return bool(vault_dir and (vault_dir / slug).is_dir())


def inspect(data: bytes, filename: str = '', vault_root: str = '') -> dict:
    """Unpack, check and stage the zip. Nothing is written to the plugins folder."""
    pack_install.don_staging(root=STAGING)
    too_large = pack_install.zip_too_large(data)
    if too_large:
        return too_large
    digest = hashlib.sha256(data).hexdigest()
    # A short wrapper folder keeps deep zips under the 260-character Windows path limit.
    wrapper = pack_install.staging_dir(STAGING, digest)
    raw = wrapper / '_extract'
    if wrapper.is_dir():
        shutil.rmtree(wrapper, ignore_errors=True)
    extracted = pack_install.extract_checked(data, raw, STAGING / f'{wrapper.name}.zip')
    if not extracted.get('ok'):
        return extracted
    is_store_pack = any((raw / name).is_file() for name in packs.MANIFEST_TEN)
    if is_store_pack:
        # The route sends it on to the pack installer: same screen, same rules.
        shutil.rmtree(wrapper, ignore_errors=True)
        return {'ok': True, 'kind': 'pack'}
    manifest, slug, problem = _validate_staged(raw, extracted.get('root'))
    if problem:
        shutil.rmtree(wrapper, ignore_errors=True)
        return problem

    staged = wrapper / slug
    raw.replace(staged)
    files, unpacked_size, sources = _list_files(staged)

    def localized(field: str, default: str) -> str:
        return plugins_host._theo_ngon_ngu(manifest, field, default)

    hooks = manifest.get('hooks') or []
    return {
        'ok': True,
        'kind': 'plugin',
        'staging_id': digest,
        'sha256': digest,
        'filename': filename,
        'size': len(data),
        'unpacked': unpacked_size,
        'slug': slug,
        'name': localized('name', str(manifest.get('name') or slug)),
        'description': localized('description', str(manifest.get('description') or '')),
        'version': str(manifest.get('version') or ''),
        'author': str(manifest.get('author') or ''),
        'tools': declared_tools(manifest, sources),
        'hooks': [str(hook) for hook in hooks if isinstance(hook, str)],
        'files': files[:FILES_SHOWN],
        'file_count': len(files),
        'py_files': sorted(sources),
        'enabled_in_zip': bool(manifest.get('enabled')),
        'existing': _installed_copy(slug),
        'vault_shadow': _shadowed_by_vault(vault_root, slug),
        'user_gate': plugins_host._env_user_enabled(),
        'target': str(plugins_host.GLOBAL_DIR / slug),
    }


def _staged_wrapper(staging_id: str):
    """The staging folder for this id, or None when it is malformed, gone or outside STAGING."""
    wrapper = pack_install.staging_dir(STAGING, staging_id)
    if not pack_install.is_sha256(staging_id) or not wrapper.is_dir():
        return None
    if STAGING.resolve() not in wrapper.resolve().parents:
        return None
    return wrapper


def _swap_in(source: Path, target: Path, slug: str, replacing: bool):
    """Move the staged plugin into place; an old copy is parked aside until the move succeeds.

    Returns None on success or the error dict.
    """
    global_dir = plugins_host.GLOBAL_DIR
    global_dir.mkdir(parents=True, exist_ok=True)
    parked = global_dir.parent / f'.plugin-trash-{slug}-{int(time.time())}'
    parked_old = False
    try:
        if replacing:
            # Stop the loaded copy first (on_unload, sys.modules), then trade the folders.
            plugins_host.unload(slug)
            target.replace(parked)
            parked_old = True
        shutil.move(str(source), str(target))
    except Exception as exc:  # noqa: BLE001
        if parked_old and not target.exists():
            with suppress(OSError):
                parked.replace(target)
        return {'ok': False, 'stage': 'commit', 'error': f'{type(exc).__name__}: {exc}'}
    finally:
        if parked_old and parked.exists() and target.exists():
            shutil.rmtree(parked, ignore_errors=True)
    return None


def install(staging_id: str, consent_sha256: str, *, replace: bool = False) -> dict:
    """Move the reviewed plugin into the GLOBAL user plugin folder, switched OFF."""
    digest = str(staging_id or '').strip()
    wrapper = _staged_wrapper(digest)
    if wrapper is None:
        return _failure(
            'commit',
            'bản soi đã hết hạn, hãy chọn lại tệp',
            'the preview has expired, please choose the file again',
        )
    if not consent_sha256 or consent_sha256 != digest:
        return _failure(
            'commit',
            'nội dung tệp đã đổi so với lúc xem, hãy xem lại',
            'the file changed since you previewed it, please review it again',
        )
    folders = [child for child in wrapper.iterdir() if child.is_dir()]
    if len(folders) != 1:
        return _failure(
            'commit',
            'bản soi hỏng, hãy chọn lại tệp',
            'the preview is broken, please choose the file again',
        )
    source = folders[0]
    slug = source.name
    # Check again: the bundled and pack slug sets may have changed since inspect().
    slug_ok = plugins_host.valid_slug(slug)
    if not slug_ok:
        return _failure('commit', 'slug không hợp lệ', 'invalid slug')
    problem = _reserved_slug_error(slug) or _check_tree(source)
    if problem:
        return problem
    manifest_path = _manifest_file(source)
    if manifest_path is None or _entry(source) is None:
        return _failure(
            'validate', 'thiếu plugin.yaml hoặc plugin.py', 'plugin.yaml or plugin.py is missing'
        )
    manifest, problem = _read_manifest(manifest_path)
    if problem:
        return problem

    target_dir = plugins_host.GLOBAL_DIR / slug
    replacing = target_dir.exists()
    if replacing and not replace:
        return _failure(
            'commit',
            f"Đã có plugin '{slug}'. Bật 'Thay bản đang có' để thay nó.",
            f"A plugin named '{slug}' is already installed. "
            "Turn on 'Replace the installed version' to replace it.",
            code='exists',
        )

    # Always switched off, whatever the zip said; written the same way as the on/off switch.
    manifest['enabled'] = False
    manifest['slug'] = slug
    try:
        dumped = yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False)
        manifest_path.write_text(dumped, encoding='utf-8')
    except Exception as exc:  # noqa: BLE001
        return _failure(
            'commit', f'ghi plugin.yaml lỗi: {exc}', f'could not write plugin.yaml: {exc}'
        )

    move_error = _swap_in(source, target_dir, slug, replacing)
    if move_error:
        return move_error
    shutil.rmtree(wrapper, ignore_errors=True)
    plugins_host.invalidate()
    return {
        'ok': True,
        'slug': slug,
        'enabled': False,
        'replaced': replacing,
        'user_gate': bool(plugins_host._env_user_enabled()),
        'dir': str(target_dir),
    }
