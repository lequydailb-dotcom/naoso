"""Pack a whole brain into one .zip and unpack such a file into a new brain.

Why: an owner wants to move a brain to another machine, or keep a copy, as a single file. The
brain picker gives every row an Export button (GET /brains/export) and the panel an "Upload a
brain" button (POST /brains/import).

The file carries knowledge: notes, pictures, agents, skills, workflows, memory. It never carries
what should not leave in a file that may be forwarded: the brain's git folder, raw chat and run
logs, learned files holding customer chat text, and the configs Naota writes with a hub token
inside. That list is the backup's own (git_brain._BACKUP_SKIP_SUBSTR), so backup and export always
agree on what is private, plus a few names that are secret wherever they appear (.env, private
keys, .mcp.json).

An uploaded file comes from somewhere else and is handled that way:
- each member name is checked (no absolute path, no "..", no symlink), and the private names are
  dropped while unpacking;
- the disk must hold it with KEEP_FREE to spare, and unpacking stops when the sizes the zip
  announced turn out to be false;
- it always lands in a NEW brain folder, unpacked in a work folder first and moved into place only
  when complete, never over an existing brain;
- anything that would run by itself arrives switched off: plugins (real Python), loops and pending
  reminders. The owner turns back on what they want, on this machine, knowing what it does.

Size: a brain may hold tens of thousands of files and gigabytes of text, so no byte cap applies.
The server is protected by its free disk instead: a job only starts if KEEP_FREE remains after it.
The one-million file cap only stops a zip made of countless empty entries.

Built for Cloudflare Tunnel (the HTTPS route DEPLOY.md recommends), which cuts request bodies past
roughly 100MB and replies that have not begun within roughly 100 seconds:
- an export is packed in the background (start, then poll progress) and fetched when ready, so
  the download begins immediately at any size;
- an upload travels in CHUNK-sized pieces that the server joins; a failed piece is resent from
  the offset the server reports."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import threading
import time
import uuid
import zipfile
from pathlib import Path

import brain_label
import fastyaml
import git_brain
import localefmt

# Only there to refuse a zip made of countless empty entries.
MAX_FILES = 1000 * 1000
# Free space the disk must still have after an export or an import.
KEEP_FREE = 1 << 30
# One upload piece; far below the ~100MB Cloudflare allows per request.
CHUNK = 32 << 20
MANIFEST = 'naota-brain.json'
IMPORT_PREFIX = '.naota-import-'
# Export jobs and uploads are named by a uuid4 hex; anything else is refused.
_JOB_ID = re.compile(r'^[0-9a-f]{32}$')
# Bytes copied per read while unpacking a member.
_COPY_BLOCK = 1 << 20
# Progress is reported every this many exported files.
_PROGRESS_EVERY = 200

_PRIVATE_FILE_NAMES = frozenset(
    {
        '.env',
        '.mcp.json',
        '.mcp_hub.json',
        '.naota-learn.lock',
        '.ds_store',
        '.credentials.json',
        'settings.local.json',
    }
)
_PRIVATE_KEY_STARTS = ('id_rsa', 'id_dsa', 'id_ecdsa', 'id_ed25519')
_PRIVATE_ENDINGS = ('.tmp', '.pem', '.key', '.p12', '.pfx')
_NEVER_PACKED_DIRS = frozenset({'.git', '.trash'})

# Checked on import only (since 2026-11-10). These folders hold what an engine EXECUTES rather than
# knowledge: hooks and permissions in .claude/settings*.json, MCP servers and commands in the other
# engines' folders. Naota writes its own versions when needed, so a brain file from another person
# never brings any. Skills kept inside them (.claude/skills, .agents/skills) and the rest of .claude
# are ordinary content and are kept.
_ENGINE_FOLDERS = frozenset(
    {'.codex', '.grok', '.agents', '.gemini', '.antigravity', '.antigravitycli', '.naota'}
)
_CLAUDE_RUNTIME = re.compile(r'^\.claude/(settings[^/]*\.json|hooks(/.*)?)$')


def _posix_rel(rel) -> str:
    return str(rel or '').replace('\\', '/').strip('/')


def import_kept_out(rel):
    """True for a path an imported brain may not bring in, in addition to `kept_out`."""
    # Windows and macOS ignore case and trailing dots or spaces, so compare in that form.
    segments = [raw.rstrip('. ').casefold() for raw in _posix_rel(rel).split('/') if raw]
    last = len(segments) - 1
    for position in range(last):
        if segments[position] not in _ENGINE_FOLDERS:
            continue
        child_is_last = position + 1 == last
        if child_is_last or segments[position + 1] != 'skills':
            return True
    return _CLAUDE_RUNTIME.match('/'.join(segments)) is not None


class TooBig(Exception):
    """More than MAX_FILES files."""


class NoSpace(Exception):
    """Less than KEEP_FREE would stay free. Holds the bytes needed and the bytes free."""

    def __init__(self, need, free):
        super().__init__(f'need {need}, free {free}')
        self.need = need
        self.free = free


def free_bytes(path):
    probe = Path(path)
    # The target may not exist yet; measure the nearest folder that does.
    while probe.parent != probe and not probe.exists():
        probe = probe.parent
    with contextlib.suppress(OSError):
        return shutil.disk_usage(str(probe)).free
    return 0


def need_space(path, need):
    """Raise NoSpace unless `need` bytes fit below `path` and KEEP_FREE still remains."""
    available = free_bytes(path)
    if available < need + KEEP_FREE:
        raise NoSpace(KEEP_FREE + int(need), available)


def gb(n):
    gigabytes = max(0, n) / (1024**3)
    return f'{gigabytes:.1f} GB'


def no_space_text(e: 'NoSpace') -> str:
    need, free = gb(e.need), gb(e.free)
    return localefmt.chu(
        f'Máy chủ không đủ chỗ trống: cần khoảng {need}, còn {free}.',
        f'Not enough free disk on the server: about {need} needed, {free} free.',
    )


def too_many_text():
    cap = f'{MAX_FILES:,}'
    return localefmt.chu(f'Quá nhiều file (trần {cap}).', f'Too many files (limit {cap}).')


class BadFile(Exception):
    """Not something we can unpack as a brain (not a zip, empty, damaged)."""


def _is_private_name(file_name: str) -> bool:
    lowered = file_name.lower()
    return (
        lowered in _PRIVATE_FILE_NAMES
        or lowered.startswith(_PRIVATE_KEY_STARTS)
        or lowered.endswith(_PRIVATE_ENDINGS)
    )


def _in_agent_run_logs(folders: list) -> bool:
    # memory/agents/<slug>/runs/ holds an agent's run logs; all four folders sit above the file.
    for start in range(len(folders) - 3):
        top, agents, runs = folders[start], folders[start + 1], folders[start + 3]
        if top in ('memory', 'Memory') and agents == 'agents' and runs == 'runs':
            return True
    return False


def kept_out(rel):
    """True for a path (relative to the brain root) that is never packed into or out of a brain file."""
    clean = _posix_rel(rel)
    if not clean:
        return True
    segments = clean.split('/')
    if _NEVER_PACKED_DIRS.intersection(segments):
        return True
    padded = f'/{clean}/'
    private_folder = any(marker in padded for marker in git_brain._BACKUP_SKIP_SUBSTR)
    if private_folder or git_brain._learned_private(clean):
        return True
    return _is_private_name(segments[-1]) or _in_agent_run_logs(segments[:-1])


def _walk(root):
    """Yield (path, rel) for every file an export takes. Symlinks are skipped, so the walk stays
    inside the brain."""
    for folder, subfolders, names in os.walk(root, followlinks=False):
        here = Path(folder)
        prefix = '' if here == root else here.relative_to(root).as_posix() + '/'
        # Prune in place so os.walk never descends into a link or a private folder.
        subfolders[:] = [
            sub
            for sub in subfolders
            if not os.path.islink(os.path.join(folder, sub)) and not kept_out(prefix + sub)
        ]
        for name in names:
            path, rel = here / name, prefix + name
            if not path.is_symlink() and not kept_out(rel):
                yield path, rel


def _sizes(root: Path):
    """Yield (path, rel, size) for files whose size can be read; others are passed over."""
    for path, rel in _walk(root):
        try:
            size = path.stat().st_size
        except OSError:
            continue
        yield path, rel, size


def scan(root):
    """(files, bytes) this brain's export would contain. Raises TooBig beyond MAX_FILES."""
    count = size_sum = 0
    for _path, _rel, size in _sizes(Path(root)):
        size_sum += size
        count += 1
        if count > MAX_FILES:
            raise TooBig()
    return count, size_sum


def export_zip(root, dst: str, app_version: str = '', progress=None) -> tuple:
    """Write the brain at `root` into the zip `dst`. Everything sits in one top folder named after
    the brain's folder, beside a small manifest (label, folder, date) so an import keeps the name.
    Returns (files, bytes); `progress(files_done)` is called every few hundred files."""
    root = Path(root)
    top = root.name or 'brain'
    count = size_sum = 0
    with zipfile.ZipFile(dst, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        manifest = {
            'kind': 'naota-brain',
            'label': brain_label.display(root),
            'folder': top,
            'exported_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
            'app_version': app_version,
        }
        archive.writestr(f'{top}/{MANIFEST}', json.dumps(manifest, ensure_ascii=False, indent=2))
        for path, rel, size in _sizes(root):
            count += 1
            size_sum += size
            if count > MAX_FILES:
                raise TooBig()
            try:
                archive.write(path, f'{top}/{rel}')
            except (OSError, ValueError):
                continue
            if progress and not count % _PROGRESS_EVERY:
                progress(count)
    if progress:
        progress(count)
    return count, size_sum


def safe_name(name):
    """A brain folder name, by the same rule as /brains/new."""
    trimmed = (name or '').strip().strip('.')
    without_bad = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', '', trimmed)
    return without_bad[:60].strip()


def _clean_member(name) -> str | None:
    """A member name as a safe relative POSIX path, or None when it must be skipped."""
    posix = str(name or '').replace('\\', '/')
    absolute = posix.startswith('/') or re.match(r'^[A-Za-z]:', posix)
    if not posix or absolute:
        return None
    segments = [seg for seg in posix.split('/') if seg not in ('', '.')]
    if not segments or '..' in segments:
        return None
    return '/'.join(segments)


def _is_link(info) -> bool:
    unix_mode = info.external_attr >> 16
    return (unix_mode & 0o170000) == 0o120000


def _unique_folder(brains_dir, base):
    base = base or 'Brain'
    candidate, copy_number = brains_dir / base, 2
    while candidate.exists():
        candidate = brains_dir / f'{base} ({copy_number})'
        copy_number += 1
    return candidate


def _unique_label(brains_dir, label, root):
    original = brain_label.clean(label)
    if not original:
        return ''
    proposal, copy_number = original, 2
    while brain_label.taken_by(brains_dir, proposal, except_root=root):
        tail = f' ({copy_number})'
        proposal = original[: brain_label.MAX_LEN - len(tail)].rstrip() + tail
        copy_number += 1
    return proposal


def _children(d, name):
    """Subfolders of `d` named `name` in any case: macOS and Windows open `Plugins/` as `plugins/`."""
    try:
        return [entry for entry in d.iterdir() if entry.is_dir() and entry.name.casefold() == name]
    except OSError:
        return []


def _under_naota(root: Path, name: str) -> list:
    found = []
    for naota_dir in _children(root, 'naota'):
        found.extend(_children(naota_dir, name))
    return found


def _plugin_dirs(root):
    return _children(root, 'plugins') + _under_naota(root, 'plugins')


def _plugin_manifests(d):
    manifests = []
    try:
        plugins = [entry for entry in d.iterdir() if entry.is_dir()]
    except OSError:
        return manifests
    wanted = ('plugin.yaml', 'plugin.yml')
    for plugin in plugins:
        with contextlib.suppress(OSError):
            manifests.extend(
                [f for f in plugin.iterdir() if f.is_file() and f.name.casefold() in wanted]
            )
    return manifests


def _set_aside(path: Path) -> None:
    path.rename(path.with_name(path.name + '.off'))


def _off_plugins(root):
    # PyYAML is only needed to write; reading goes through fastyaml like everywhere else.
    import yaml

    switched = 0
    for manifest_path in (m for folder in _plugin_dirs(root) for m in _plugin_manifests(folder)):
        try:
            manifest = fastyaml.safe_load(manifest_path.read_text(encoding='utf-8')) or {}
        except Exception:
            manifest = None
        if isinstance(manifest, dict):
            if manifest.get('enabled'):
                manifest['enabled'] = False
                dumped = yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False)
                manifest_path.write_text(dumped, encoding='utf-8')
                switched += 1
            continue
        # An unreadable manifest cannot be edited to off, so the plugin's code is set aside.
        for entry in list(manifest_path.parent.iterdir()):
            if entry.is_file() and entry.name.casefold() in ('plugin.py', '__init__.py'):
                _set_aside(entry)
        switched += 1
    return switched


# Every `enabled:` line in a frontmatter, whatever its value, quotes or trailing comment.
_ENABLED_KEY_LINE = re.compile(
    r'^([ \t]*["\']?enabled["\']?[ \t]*:[ \t]*).*$', re.IGNORECASE | re.MULTILINE
)
# Same pattern as the loop loader itself (self_improve._FM_RE).
_FRONTMATTER = re.compile(r'^---\s*\n(.*?)\n---\s*\n?(.*)$', re.DOTALL)


def _loop_enabled(text):
    """True or False exactly as the loop loader would read it (`bool(frontmatter["enabled"])`),
    or None when the loader would find no loop in this text."""
    found = _FRONTMATTER.match(text)
    if found is None:
        return None
    try:
        header = fastyaml.safe_load(found.group(1))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(header, dict):
        return None
    return bool(header.get('enabled', False))


def _forced_off(text) -> str | None:
    """The text with every `enabled:` line rewritten to false, or None when that edit does not
    leave the loader reading the loop as off."""
    found = _FRONTMATTER.match(text)
    if found is None:
        return None
    start, end = found.span(1)
    header = _ENABLED_KEY_LINE.sub(lambda line: line.group(1) + 'false', found.group(1))
    edited = text[:start] + header + text[end:]
    return edited if _loop_enabled(edited) is False else None


def _off_loops(root):
    """Switch off every loop of an imported brain; returns how many had to be switched.

    Security fix of 2026-11-10: the earlier rule only rewrote a line reading exactly
    `enabled: true|yes|on`, while the loader takes `bool()` of whatever YAML yields. So
    `enabled: true # x`, `enabled: 1`, `enabled: "true"` and `"enabled": true` all survived an
    import switched on, in whatever `mode` the file chose. Now the frontmatter is parsed the way
    the loader parses it, every `enabled:` line is rewritten, and the result is parsed again. A
    file that still reads as on, or can no longer be judged, is renamed to `<name>.md.off`, which
    the loader never opens."""
    switched = 0
    for folder in _under_naota(root, 'loops'):
        for path in sorted(folder.iterdir()):
            if not path.is_file() or path.suffix.casefold() != '.md':
                continue
            try:
                text = path.read_text(encoding='utf-8')
            except (OSError, UnicodeDecodeError):
                _set_aside(path)
                switched += 1
                continue
            if _loop_enabled(text) is False:
                continue
            edited = _forced_off(text)
            if edited is not None:
                path.write_text(edited, encoding='utf-8')
                switched += 1
            elif text.lstrip().startswith('---'):
                # Frontmatter that editing cannot switch off (flow style, broken YAML): keep the
                # file but out of the loader's reach.
                _set_aside(path)
                switched += 1
    return switched


def _off_reminders(root):
    store = root / 'Naota' / 'reminders.json'
    try:
        data = json.loads(store.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return 0
    reminders = data.get('reminders') if isinstance(data, dict) else None
    if not isinstance(reminders, list):
        return 0
    paused = 0
    for entry in reminders:
        if isinstance(entry, dict) and entry.get('status') == 'pending':
            entry['status'] = 'paused'
            paused += 1
    if paused:
        staging = store.with_name(store.name + '.import')
        staging.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(staging, store)
    return paused


def _usable_members(archive: zipfile.ZipFile) -> list:
    """(info, clean name) for each file member worth unpacking. Raises TooBig or BadFile."""
    file_infos = [info for info in archive.infolist() if not info.is_dir()]
    if len(file_infos) > MAX_FILES + 1:
        raise TooBig()
    usable = []
    for info in file_infos:
        clean = _clean_member(info.filename)
        if clean and not _is_link(info):
            usable.append((info, clean))
    if not usable:
        raise BadFile('empty')
    return usable


def _shared_top(members: list) -> str:
    """'name/' when every member sits in one top folder (what Naota writes, and what zipping a
    folder by hand gives), else ''."""
    tops = {clean.split('/', 1)[0] for _info, clean in members}
    if len(tops) != 1 or any('/' not in clean for _info, clean in members):
        return ''
    return tops.pop() + '/'


def _read_manifest(archive: zipfile.ZipFile, members: list, top: str) -> dict:
    wanted = top + MANIFEST
    hit = next((info for info, clean in members if clean == wanted), None)
    if hit is None:
        return {}
    try:
        parsed = json.loads(archive.read(hit).decode('utf-8')) or {}
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _copy_member(archive, info, target: Path, copied: int, declared: int) -> int:
    """Stream one member to `target`; returns the running byte total. The total may never pass
    what the zip declared: more data than announced means the sizes lie, and we stop before the
    disk fills."""
    with archive.open(info) as source, open(target, 'wb') as sink:
        for block in iter(lambda: source.read(_COPY_BLOCK), b''):
            copied += len(block)
            if copied > declared:
                raise BadFile('sizes lie')
            sink.write(block)
    return copied


def import_zip(fileobj, brains_dir, filename: str = '', label: str = '', work_dir=None) -> dict:
    """Unpack a brain file into a NEW folder of `brains_dir`. Returns {name, path, label, files,
    paused}. Raises BadFile or TooBig, and leaves nothing behind when it does.

    Unpacking happens below `work_dir` first (the state folder, outside BRAINS_DIR, so a backup
    sync running meanwhile never copies a half-unpacked brain), then the folder is moved into
    place in one step."""
    brains_dir = Path(brains_dir)
    work = Path(work_dir) if work_dir else brains_dir
    try:
        archive = zipfile.ZipFile(fileobj)
    except (zipfile.BadZipFile, OSError, ValueError):
        raise BadFile('not a zip')
    with archive:
        members = _usable_members(archive)
        top = _shared_top(members)
        manifest = _read_manifest(archive, members, top)
        declared = sum(info.file_size for info, _clean in members)
        need_space(brains_dir, declared)

        folder = (
            safe_name(str(manifest.get('folder') or ''))
            or safe_name(top.rstrip('/'))
            or safe_name(Path(str(filename or '')).stem)
            or 'Brain'
        )
        brains_dir.mkdir(parents=True, exist_ok=True)
        work.mkdir(parents=True, exist_ok=True)
        staging = work / f'{IMPORT_PREFIX}{uuid.uuid4().hex[:12]}'
        staging.mkdir()
        try:
            staging_real = staging.resolve()
            count = copied = 0
            for info, clean in members:
                inner = clean[len(top) :] if top else clean
                skip = not inner or inner == MANIFEST
                if skip or kept_out(inner) or import_kept_out(inner):
                    continue
                target = (staging / inner).resolve()
                if staging_real not in target.parents:
                    continue
                count += 1
                if count > MAX_FILES:
                    raise TooBig()
                target.parent.mkdir(parents=True, exist_ok=True)
                copied = _copy_member(archive, info, target, copied, declared)
            if count == 0:
                raise BadFile('empty')
            paused = {}
            paused['plugins'] = _off_plugins(staging)
            paused['loops'] = _off_loops(staging)
            paused['reminders'] = _off_reminders(staging)
            final = _unique_folder(brains_dir, folder)
            # A rename on one disk, a copy between disks.
            shutil.move(str(staging), str(final))
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    wanted_label = (
        (label or '').strip() or str(manifest.get('label') or '') or brain_label.display(final)
    )
    unique = _unique_label(brains_dir, wanted_label, final) or final.name
    shown = brain_label.write(final, unique)
    return dict(name=final.name, path=str(final), label=shown, files=count, paused=paused)


# ---- background export: start it, poll it, download it ----

_JOBS = {}
_LOCK = threading.Lock()
# How long a finished file waits for its download (retries included) before it is swept away.
_DONE_KEEP_S = 30 * 60


def _quiet_unlink(path):
    with contextlib.suppress(OSError):
        os.unlink(path)


def _sweep_exports(out_dir):
    now = time.time()
    with _LOCK:
        for job_id, job in list(_JOBS.items()):
            finished_long_ago = now - job.get('finished', now) > _DONE_KEEP_S
            if job['status'] not in ('done', 'error') or not finished_long_ago:
                continue
            _JOBS.pop(job_id, None)
            if job.get('path'):
                _quiet_unlink(job['path'])
        in_use = {job.get('path') for job in _JOBS.values()}
    # Zips left by jobs this process no longer knows (a restart, say) go after the same delay.
    with contextlib.suppress(OSError):
        for leftover in Path(out_dir).glob('*.zip'):
            if str(leftover) in in_use:
                continue
            if now - leftover.stat().st_mtime > _DONE_KEEP_S:
                leftover.unlink()


def _run_export(job, root, app_version):
    def update(**changes):
        with _LOCK:
            job.update(changes)

    def fail(message):
        update(status='error', error=message, finished=time.time())

    try:
        count, size_sum = scan(root)
        update(total=count, status='pack')
        # Deflate never produces more than the raw bytes, so the raw total is a safe bound.
        need_space(Path(job['path']).parent, size_sum)
        export_zip(root, job['path'], app_version, progress=lambda done: update(done=done))
        update(status='done', done=count, finished=time.time())
    except TooBig:
        fail(too_many_text())
    except NoSpace as e:
        fail(no_space_text(e))
    except Exception as e:  # noqa: BLE001
        fail(localefmt.chu(f'Nén thất bại: {e}', f'Compression failed: {e}'))
    if job['status'] == 'error':
        _quiet_unlink(job['path'])


def _lookup(table: dict, key):
    """The entry for a well-formed id, else None. Call with _LOCK held."""
    if _JOB_ID.match(str(key or '')):
        return table.get(key)
    return None


def export_start(root, out_dir, name: str, app_version: str = '') -> dict:
    """Pack `root` on a background thread, or join the run already packing it. Returns the
    job's public view."""
    root = Path(root)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    _sweep_exports(out)
    root_key = str(root)
    with _LOCK:
        running = next(
            (
                job
                for job in _JOBS.values()
                if job['root'] == root_key and job['status'] in ('scan', 'pack')
            ),
            None,
        )
        if running is not None:
            return _view(running)
        job_id = uuid.uuid4().hex
        job = dict(
            id=job_id,
            root=root_key,
            name=name,
            status='scan',
            done=0,
            total=0,
            error='',
            path=str(out / f'{job_id}.zip'),
            started=time.time(),
        )
        _JOBS[job_id] = job
    worker = threading.Thread(
        target=_run_export, args=(job, root, app_version), name='brain-export', daemon=True
    )
    worker.start()
    return _view(job)


def _view(j):
    return {key: j[key] for key in ('id', 'status', 'done', 'total', 'error', 'name')}


def export_status(jid) -> dict | None:
    with _LOCK:
        job = _lookup(_JOBS, jid)
        return _view(job) if job else None


def export_file(jid) -> tuple | None:
    """(path, download name) for a finished export, else None."""
    with _LOCK:
        job = _lookup(_JOBS, jid)
        ready = bool(job) and job['status'] == 'done' and os.path.isfile(job['path'])
        return (job['path'], job['name']) if ready else None


# ---- chunked upload: start, send the pieces, finish ----


class Offset(Exception):
    """A piece arrived for a different position than the server has reached. Holds that position."""

    def __init__(self, received):
        Exception.__init__(self, str(received))
        self.received = received


def _part(work, uid):
    if not _JOB_ID.match(str(uid or '')):
        raise BadFile('bad id')
    return work / f'{uid}.part', work / f'{uid}.json'


def _upload_state(part: Path, meta: Path) -> tuple:
    """(metadata, bytes received) of an open upload; BadFile when there is no such upload."""
    try:
        return json.loads(meta.read_text(encoding='utf-8')), part.stat().st_size
    except (OSError, ValueError):
        raise BadFile('unknown upload')


def sweep_uploads(work, older_than_s=86400):
    """Delete pieces of uploads nobody finished and import folders left by a crash."""
    now = time.time()
    with contextlib.suppress(OSError):
        for entry in Path(work).iterdir():
            with contextlib.suppress(OSError):
                if now - entry.stat().st_mtime > older_than_s:
                    if entry.is_dir() and entry.name.startswith(IMPORT_PREFIX):
                        shutil.rmtree(entry, ignore_errors=True)
                    elif entry.suffix in ('.part', '.json'):
                        entry.unlink()


def upload_start(work, size: int, filename: str = '') -> dict:
    """Open an upload of `size` bytes. The disk needs room for the file and, later, about as
    much again once unpacked."""
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    sweep_uploads(work)
    size = int(size or 0)
    if size <= 0:
        raise BadFile('empty')
    need_space(work, 2 * size)
    upload_id = uuid.uuid4().hex
    part, meta = _part(work, upload_id)
    part.write_bytes(b'')
    record = {'size': size, 'filename': str(filename or '')[:200], 'started': time.time()}
    meta.write_text(json.dumps(record), encoding='utf-8')
    return {'id': upload_id, 'chunk': CHUNK}


def upload_chunk(work, uid, offset, data):
    """Append one piece at `offset` and return the bytes received so far. Raises Offset when
    `offset` is not where the file stands (the client then resends from there), and BadFile for
    an unknown upload or an oversized piece."""
    part, meta = _part(Path(work), uid)
    record, received = _upload_state(part, meta)
    if int(offset) != received:
        raise Offset(received)
    after = received + len(data)
    if len(data) > CHUNK or after > int(record.get('size') or 0):
        raise BadFile('piece too big')
    with open(part, 'ab') as sink:
        sink.write(data)
    return after


def bad_file_text():
    return localefmt.chu(
        'File này không phải bộ não Naota xuất ra (cần file .zip có ghi chú bên trong).',
        'This is not a brain file exported by Naota (a .zip with notes inside).',
    )


_IMPORTS = {}


def upload_finish(work, uid: str, brains_dir, label: str = '', after=None) -> dict:
    """Unpack a complete upload into a new brain on a background thread (a large brain takes
    longer than a proxy waits for a reply). `after(result)` runs on that thread once the brain is
    in place; poll with import_status(uid). Raises Offset while pieces are missing, dropping
    nothing, so the client can resume."""
    part, meta = _part(Path(work), uid)
    work = Path(work)
    record, received = _upload_state(part, meta)
    if received != int(record.get('size') or 0):
        raise Offset(received)
    with _LOCK:
        if uid in _IMPORTS:
            return dict(_IMPORTS[uid])
        job = {'status': 'unpack', 'error': '', 'result': None}
        _IMPORTS[uid] = job

    def unpack():
        result, problem = None, ''
        try:
            with open(part, 'rb') as stream:
                result = import_zip(stream, brains_dir, record.get('filename') or '', label, work)
            # The brain is already in place, so a failing follow-up step is not fatal.
            if after:
                with contextlib.suppress(Exception):
                    after(result)
        except TooBig:
            problem = too_many_text()
        except NoSpace as e:
            problem = no_space_text(e)
        except BadFile:
            problem = bad_file_text()
        except Exception as e:  # noqa: BLE001
            problem = localefmt.chu(f'Không nhập được: {e}', f'Could not import: {e}')
        finally:
            for leftover in (part, meta):
                with contextlib.suppress(OSError):
                    leftover.unlink()
        with _LOCK:
            job.update(
                status='error' if problem else 'done',
                error=problem,
                result=result,
                finished=time.time(),
            )
            # Answers nobody came back for are forgotten after the same delay as exports.
            for key, entry in list(_IMPORTS.items()):
                if entry.get('finished') and time.time() - entry['finished'] > _DONE_KEEP_S:
                    _IMPORTS.pop(key, None)

    threading.Thread(target=unpack, name='brain-import', daemon=True).start()
    return dict(job)


def import_status(uid) -> dict | None:
    with _LOCK:
        job = _lookup(_IMPORTS, uid)
        return dict(job) if job else None
