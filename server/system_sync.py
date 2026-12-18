"""system_sync.py - ships NAOTA's built-in abilities into every brain, apart from the user's data.

Why it exists: built-in skills (naota-builder, ingest/query/lint...) and the self-improvement
loop used to be seeded into a brain only when missing. A brain made by an old release therefore
never saw a newer skill, an external brain (path:) got nothing, and switching brains looked
like losing system features.

Two layers:
  * SYSTEM layer, shipped with the repo/image and versioned with the app:
      <project>/.claude/skills/<slug>/...   system skills (the reference copy). Each brain
                                            receives them through a manifest-tracked sync and
                                            a mirror, so Claude Code running with cwd=brain
                                            (chat included, no more cwd=/app) loads them
                                            natively.
      <project>/system/loops/<slug>.md      system loops (templates with a {today} slot).
  * BRAIN layer, the user's own data: memory/, sources/, wiki/, and the agents, workflows,
    skills and loops the user made. An app update never overwrites it.

Inside a brain the canonical skill home is the flat <brain>/skills/<slug>/SKILL.md, next to
agents/, workflows/ and memory/. System skills are installed there, then mirrored to
<brain>/.claude/skills for Claude Code's native loader. The mirror is derived data only; Naota's
own router never depends on it. Brains that still keep skills under .claude/skills are moved by
migrate_brain() (idempotent, one way, nothing lost).

How an update decides what to touch:
  * <brain>/.naota/system-manifest.json remembers the hash of what was installed per file.
  * File missing: install it. A system file the user deleted comes back, like an OS file; to
    stop using one, DISABLE it (skills/.disabled), and the sync leaves it disabled.
  * File present and untouched (hash equals the manifest, or one of LEGACY_HASHES of an
    earlier shipped copy): replace it with the app's current copy. That is how system
    features follow the app version.
  * File present and edited by the user: keep the user's copy and stop managing it.
  * Loops: the operational fields the user tunes (enabled/mode/interval_min/goal/quiet_hours/
    max_runs_per_day/workspace/tools_profile) survive an update of the prompt body.

The "same content" hash is normalised: CRLF becomes LF, ISO dates become <DATE> (a seed stamps
the install date), trailing spaces go away; for loops the volatile keys above are dropped.

MAINTENANCE: when a release changes the text of a system file, add the hash of the OLD text to
LEGACY_HASHES (run `python server/system_sync.py --hash` BEFORE editing to print current hashes).
The manifest covers every brain that has synced at least once."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sys
import threading
from pathlib import Path
import fastyaml
import localefmt  # dates follow the configured time zone instead of a hard-coded UTC+7
import yaml

PROJECT_ROOT = Path(__file__).parents[1]
SYSTEM_SKILLS_DIR = PROJECT_ROOT / '.claude' / 'skills'
SYSTEM_LOOPS_DIR = PROJECT_ROOT / 'system' / 'loops'
MANIFEST_REL = Path('.naota') / 'system-manifest.json'

# Loop keys that the user and the UI change during normal use (self_improve.save_loop rewrites
# them on toggle). Changing them does not count as "edited", and an update carries them over.
_LOOP_VOLATILE_KEYS = {
    'enabled',
    'mode',
    'interval_min',
    'goal',
    'quiet_hours',
    'max_runs_per_day',
    'workspace',
    'tools_profile',
    'updated',
}

_DATE_RE = re.compile(r'\d{4}-\d{2}-\d{2}')


def _say(message: str) -> None:
    print(message, file=sys.stderr)


@contextlib.contextmanager
def _logged(label: str):
    """Run the block; an exception is printed under `label` instead of propagating."""
    try:
        yield
    except Exception as e:
        _say(f'{label}: {type(e).__name__}: {e}')


def _today_stamp() -> str:
    return localefmt.now().strftime('%Y-%m-%d')


def _installed_version() -> str:
    version = ''
    with contextlib.suppress(Exception):
        version = (PROJECT_ROOT / 'VERSION').read_text(encoding='utf-8').strip()
    return version


# ---- normalised hashing ----


def _norm_text(text: str) -> str:
    unified = (text or '').replace('\r\n', '\n').replace('\ufeff', '')
    unified = _DATE_RE.sub('<DATE>', unified)
    trimmed = [row.rstrip() for row in unified.split('\n')]
    return '\n'.join(trimmed).strip() + '\n'


def _split_frontmatter(text: str):
    """(meta dict, body). Text without frontmatter gives ({}, text)."""
    pieces = fastyaml.split_frontmatter(text)
    if not pieces:
        return {}, (text or '')
    header, body = pieces[0], pieces[1]
    parsed = None
    with contextlib.suppress(Exception):
        parsed = fastyaml.safe_load(header)
    return (parsed if isinstance(parsed, dict) else {}), body


def _sha256(payload: str) -> str:
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def skill_hash(text: str) -> str:
    """Normalised hash of a whole SKILL.md (or any file shipped inside a skill)."""
    return _sha256(_norm_text(text))


def loop_hash(text: str) -> str:
    """Normalised hash of a loop file: frontmatter minus the volatile keys, plus the body."""
    fields, prompt = _split_frontmatter(text)
    kept = {}
    for name in sorted(fields, key=str):
        if str(name) not in _LOOP_VOLATILE_KEYS:
            kept[str(name)] = fields[name]
    head = json.dumps(kept, ensure_ascii=False, sort_keys=True, default=str)
    return _sha256(head + '\n---\n' + _norm_text(prompt))


# Hashes of copies shipped before the manifest existed: a brain file matching one of them is an
# old seed nobody edited, so it is safe to update. Keys are "skills/<slug>" or "loops/<slug>";
# the values are filled in near the bottom of this file.
LEGACY_HASHES: dict[str, set] = {}


# ---- where the system copies live ----

_SKILL_SLUGS_CACHE: set | None = None


def _visible_skill_dirs(base: Path):
    """Sub-folders of `base` that hold a SKILL.md and are not hidden, sorted by name."""
    found = []
    for entry in sorted(base.iterdir()):
        if entry.is_dir() and not entry.name.startswith('.') and (entry / 'SKILL.md').is_file():
            found.append(entry)
    return found


def system_skill_slugs() -> set:
    """Slugs of the SYSTEM skills (from <project>/.claude/skills), cached for the process."""
    global _SKILL_SLUGS_CACHE
    cached = _SKILL_SLUGS_CACHE
    if cached is None:
        cached = set()
        with contextlib.suppress(Exception):
            if SYSTEM_SKILLS_DIR.is_dir():
                cached = {folder.name for folder in _visible_skill_dirs(SYSTEM_SKILLS_DIR)}
        _SKILL_SLUGS_CACHE = cached
    return cached


def is_system_skill(slug: str) -> bool:
    return slug in system_skill_slugs()


def _skill_package_items(folder: Path) -> list:
    """Every file of one skill package as manifest items, SKILL.md first.

    A skill is a package, not a single file: html-to-webcake ships tools/*.js that its body
    tells the agent to run. Reading only SKILL.md meant that subtree reached no brain at all,
    so the skill was broken everywhere and finally dropped instead of fixed.

    SKILL.md keeps the key `skills/<slug>` (not `skills/<slug>/SKILL.md`): running brains
    already recorded that key, and a new key would look like an unknown entry, get stamped
    user-modified, and silently stop the skill from ever updating again. Extra files use
    `skills/<slug>/<relative path>`.
    """
    slug = folder.name
    body = (folder / 'SKILL.md').read_text(encoding='utf-8')
    items = [(f'skills/{slug}', 'skill', slug, body, 'SKILL.md')]
    for extra in sorted(path for path in folder.rglob('*') if path.is_file()):
        rel = extra.relative_to(folder).as_posix()
        if rel == 'SKILL.md':
            continue
        # hidden at ANY depth (.DS_Store, tools/.cache/...) stays out, not only at the top
        if any(part.startswith('.') for part in rel.split('/')):
            continue
        try:
            text = extra.read_text(encoding='utf-8')
        except (UnicodeDecodeError, OSError) as problem:
            _say(f'[system sync] skipping {extra}: {type(problem).__name__}')
        else:
            items.append((f'skills/{slug}/{rel}', 'skill', slug, text, rel))
    return items


def _system_items():
    """System items as (key, kind, slug, rendered content, path inside the skill)."""
    collected = []
    with _logged('[system sync] could not read system skills'):
        if SYSTEM_SKILLS_DIR.is_dir():
            for folder in _visible_skill_dirs(SYSTEM_SKILLS_DIR):
                collected.extend(_skill_package_items(folder))
    with _logged('[system sync] could not read system loops'):
        if SYSTEM_LOOPS_DIR.is_dir():
            for loop_file in sorted(SYSTEM_LOOPS_DIR.glob('*.md')):
                template = loop_file.read_text(encoding='utf-8')
                name = loop_file.stem
                rendered = template.replace('{today}', _today_stamp())
                collected.append((f'loops/{name}', 'loop', name, rendered, f'{name}.md'))
    return collected


# ---- manifest ----


def _manifest_file(brain: Path) -> Path:
    return brain / MANIFEST_REL


def _load_manifest(brain: Path) -> dict:
    location = _manifest_file(brain)
    loaded = None
    with contextlib.suppress(Exception):
        if location.exists():
            loaded = json.loads(location.read_text(encoding='utf-8'))
    if not isinstance(loaded, dict):
        return {'files': {}}
    loaded.setdefault('files', {})
    return loaded


def _write_atomically(destination: Path, content: str) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = destination.with_suffix(destination.suffix + '.tmp')
    staging.write_text(content, encoding='utf-8', newline='\n')
    staging.replace(destination)


def _save_manifest(brain: Path, manifest: dict) -> None:
    manifest['app_version'] = _installed_version()
    manifest['synced_at'] = localefmt.now().isoformat(timespec='seconds')
    _write_atomically(_manifest_file(brain), json.dumps(manifest, ensure_ascii=False, indent=2))


# ---- skill locations inside a brain ----


def _skill_paths(root: Path, slug: str, rel: str = 'SKILL.md'):
    """(enabled path, disabled path) of one file of a skill.

    Canonical home is <root>/skills (flat, like agents/workflows/memory); mirror_skills()
    copies it to <root>/.claude/skills for Claude Code. `rel` is the path inside the skill
    folder (SKILL.md by default, tools/... for the rest)."""
    home = root / 'skills'
    return home / slug / rel, home / '.disabled' / slug / rel


def migrate_brain(root) -> None:
    """Move legacy <root>/.claude/skills/** into the canonical <root>/skills/**, idempotently.

    Both the enabled tree and its .disabled tree move, so a skill the user switched off is not
    reinstalled as enabled. A slug already present in the canonical tree wins and is left
    alone. Source and target sit under the same root, hence the same disk, so shutil.move is
    an atomic rename. Errors are caught per slug so one bad skill does not block the others."""
    brain = Path(root)
    legacy = brain / '.claude' / 'skills'
    if legacy.is_dir():
        canonical = brain / 'skills'
        for source_base, target_base in (
            (legacy, canonical),
            (legacy / '.disabled', canonical / '.disabled'),
        ):
            with _logged(f'[skill migrate] {source_base}'):
                if source_base.is_dir():
                    _move_missing_skills(source_base, target_base)


def _move_missing_skills(source_base: Path, target_base: Path) -> None:
    candidates = sorted(
        folder
        for folder in source_base.iterdir()
        if folder.is_dir() and folder.name != '.disabled' and (folder / 'SKILL.md').is_file()
    )
    for folder in candidates:
        target = target_base / folder.name
        with _logged(f'[skill migrate] {folder} -> {target}'):
            # a canonical copy already there wins: never overwrite it
            if not target.exists():
                target_base.mkdir(parents=True, exist_ok=True)
                shutil.move(str(folder), str(target))


# ---- shortening descriptions in the mirror ----

# `description:` plus its translations (`description_en:`, `description_th:`): the English text
# also lands in the fixed head of every chat turn, so it obeys the same cap.
_DESCRIPTION_LINE = re.compile(r'^(description(?:_[a-z]{2})?\s*:\s*)(.*)$', re.MULTILINE)


def _frontmatter_end(source: str) -> int:
    """Offset just past the frontmatter block; 0 when the file has none.

    Knowing where the block ends is what makes scanning for SEVERAL keys safe: a
    `description:` line inside the skill body (a YAML example in its own docs, say) must never
    be rewritten. The older one-key version only avoided that by luck, taking the first match."""
    closing = source.find('\n---', 3) if (source or '').startswith('---') else -1
    return closing + 4 if closing >= 0 else 0


def _block_scalar_tail(text: str, start: int) -> str:
    """The lines that belong to a folded/literal scalar beginning right after `start`.

    Blank lines and indented lines are part of the block; the first other line ends it.
    The first element is the (empty) rest of the `description:` line itself."""
    rows = text[start:].split('\n')
    taken = 0
    while taken < len(rows):
        row = rows[taken]
        if row.strip() and row[:1] not in (' ', '\t'):
            break
        taken += 1
    return '\n'.join(rows[:taken])


def _description_value(text: str, m):
    """(plain description text, offset where its source ends) or None when unreadable."""
    written = m.group(2).strip()
    stop = m.end()
    if written.startswith(('>', '|')):
        # `>`, `>-`, `|`: the value sits on the deeper-indented lines below. Not rare at all:
        # the two longest descriptions in a real brain (963 and 893 chars) are written so.
        tail = _block_scalar_tail(text, stop)
        snippet = f'description: {written}\n{tail}\n'
        try:
            value = fastyaml.safe_load(snippet).get('description')
        except Exception:
            value = None
        return (value, stop + len(tail)) if isinstance(value, str) else None
    quoted = len(written) >= 2 and written[0] == written[-1] and written[0] in '"\''
    if not quoted:
        return written, stop
    # strip the outer quotes so the length counts real characters
    try:
        unquoted = fastyaml.safe_load(written)
    except Exception:
        return None
    return (unquoted if isinstance(unquoted, str) else written), stop


def _shorten_one_description(text: str, m, cap: int) -> tuple | None:
    """Shorten one description key. None when it fits or cannot be handled safely.
    Otherwise (new text, offset to continue scanning from)."""
    parsed = _description_value(text, m)
    if parsed is None or len(parsed[0]) <= cap:
        return None
    value, stop = parsed
    short = value[: cap - 1].rstrip()  # leave one slot for the ellipsis so the total fits
    last_space = short.rfind(' ')
    if last_space > cap * 0.6:
        short = short[:last_space].rstrip()  # break on a word boundary when it is not too early
    # written back as a JSON string, which YAML always reads safely
    replacement = json.dumps(short + '…', ensure_ascii=False)
    value_at = m.start(2)
    return text[:value_at] + replacement + text[stop:], value_at + len(replacement)


def _cap_desc(text: str, cap: int) -> str | None:
    """Bring every description key of the frontmatter down to <= cap chars; None = unchanged.

    Only the MIRROR is shortened. Claude Code's native loader reads frontmatter in
    `.claude/skills`, and that skill list is part of the FIXED head of every chat turn.
    Measured on a real brain: 14 of 30 skills were over the project's own 150-char cap (the
    longest 1,018), 10,095 description chars per session; capped, 3,892, about 61% less. The
    canonical copy in `skills/` keeps the user's words, since the mirror is derived anyway.
    Nothing is lost: descriptions only route, the body still loads in full when the skill is
    used, and Naota's router has always cut at 150 itself."""
    current = text or ''
    limit = _frontmatter_end(current)
    cursor = 0
    touched = False
    while cursor < limit:
        found = _DESCRIPTION_LINE.search(current, cursor, limit)
        if found is None:
            break
        outcome = _shorten_one_description(current, found, cap)
        if outcome is None:
            cursor = found.end()
        else:
            limit += len(outcome[0]) - len(current)  # the text shrank: the block end moves up
            current, cursor = outcome
            touched = True
    return current if touched else None


def _copy_skill_md_shortened(src: Path, dst: Path) -> None:
    """Copy a SKILL.md with over-long descriptions shortened; any trouble copies it verbatim."""
    with contextlib.suppress(Exception):
        import skill_router

        # skill_router.SKILL_SUMMARY_MAX, the short form: Claude Code lists every mirrored
        # skill with its description at the start of each session, while Naota's own router
        # reads the full text from `skills/` (skill_finder).
        shortened = _cap_desc(src.read_text(encoding='utf-8'), skill_router.SKILL_SUMMARY_MAX)
        if shortened is not None:
            dst.write_text(shortened, encoding='utf-8')
            return
    shutil.copy2(str(src), str(dst))


# ---- the mirror into <brain>/.claude/skills ----
#
# mirror_skills sits on the HOT path: build_system_prompt runs it for every dashboard turn,
# Telegram message, Kanban task, loop round, reminder and learn spawn. The first version read
# and hashed every SKILL.md twice per call, about 52ms per turn on a 27-skill brain, blocking
# the event loop. The signature below only stats files (reads no bytes), roughly 2-8ms
# depending on the brain (measured on the whole function, see CHANGELOG), and it covers
# sub-folders too.
_MIRROR_SIG: dict = {}  # resolved root -> signature of the last mirrored source tree
_MIRROR_RETRY: dict = {}  # resolved root -> slugs whose copy FAILED and must be retried
_MIRROR_LOCKS: dict = {}  # resolved root -> that root's own mirror lock
_MIRROR_LOCKS_GUARD = threading.Lock()  # guards only the creation of entries in _MIRROR_LOCKS
# _MIRROR_SIG and _MIRROR_RETRY need no guard of their own. _MIRROR_LOCKS does, because
# get-then-create must be atomic or two threads could make two different locks for one root.
# The other two only see single dict operations (atomic under the GIL), and every write
# happens while holding the root's lock, so no two threads write the same key.


def _mirror_lock(key: str) -> threading.Lock:
    """The per-root mirror lock. It must NEVER be the sync lock: sync_brain calls mirror_skills
    while holding that lock, which is not reentrant, so taking it here would hang the first
    chat turn. This lock is only taken inside mirror_skills and nothing else is acquired while
    it is held, so there is no cycle and no deadlock."""
    with _MIRROR_LOCKS_GUARD:
        if key not in _MIRROR_LOCKS:
            _MIRROR_LOCKS[key] = threading.Lock()
        return _MIRROR_LOCKS[key]


def _mirror_signature(canonical: Path) -> str:
    """Signature of a skill tree built from stat calls alone, no file is read.

    Folds (posix relative path, st_mtime_ns, st_size) of every file into one sha256. Folders
    named .disabled are skipped because disabled skills are not mirrored. Symlinks are never
    followed (is_dir and stat both use follow_symlinks=False): there are none today, but a
    looping link would make a walk endless. Missing folder gives ''. An entry that raises
    OSError is just skipped."""
    if not canonical.is_dir():
        return ''
    stamps = []
    pending = [canonical]
    while pending:
        folder = pending.pop()
        entries = []
        # The with-block matters: os.scandir keeps a directory handle until closed, and on
        # Windows an open handle stops the folder from being deleted or renamed until GC,
        # which breaks tempfile-based tests and the skill toggle (rmtree of the mirror).
        with contextlib.suppress(OSError), os.scandir(folder) as listing:
            entries = list(listing)
        for entry in entries:
            with contextlib.suppress(OSError):
                if not entry.is_dir(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    rel = Path(entry.path).relative_to(canonical).as_posix()
                    stamps.append(f'{rel}\x00{info.st_mtime_ns}\x00{info.st_size}')
                elif entry.name != '.disabled':
                    pending.append(Path(entry.path))
    digest = hashlib.sha256()
    for row in sorted(stamps):  # sorted, so the walk order of the OS does not matter
        digest.update(row.encode('utf-8', 'replace'))
        digest.update(b'\x01')
    return digest.hexdigest()


def _copy_skill_into_mirror(folder: Path, mirror: Path) -> None:
    """Copy one enabled skill package, recursively, into the mirror."""
    target_dir = mirror / folder.name
    relatives = sorted(
        path.relative_to(folder).as_posix() for path in folder.rglob('*') if path.is_file()
    )
    for rel in relatives:
        target = target_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if rel == 'SKILL.md':
            _copy_skill_md_shortened(folder / rel, target)
        else:
            shutil.copy2(str(folder / rel), str(target))


def _root_key(path, tolerated) -> str:
    """Cache key of a brain root: its resolved path, or the path as given when resolving
    raises one of `tolerated`."""
    try:
        return str(Path(path).resolve())
    except tolerated:
        return str(path)


def _mirror_targets(canonical: Path, only) -> list:
    """Enabled skill folders to copy; `only` narrows them to the given slugs."""
    return sorted(
        folder
        for folder in canonical.iterdir()
        if folder.is_dir()
        and folder.name != '.disabled'
        and (only is None or folder.name in only)
        and (folder / 'SKILL.md').is_file()
    )


def mirror_skills(root) -> None:
    """One-way, recursive mirror of <root>/skills into <root>/.claude/skills, enabled skills
    only (references/, scripts/, templates/ included, a skill is a package).

    It lets Claude Code contexts with cwd=brain (workflow/loop/learn/lint) load skills natively
    as a bonus. Add/update only: .disabled is skipped (mirroring it would re-enable a skill
    natively) and unknown entries under .claude stay (removing a mirror when a skill is
    disabled or deleted is the endpoint's job). The mirror is derived, so a failure here never
    breaks Naota's main router.

    HOT PATH. Stage 1 is the stat-only signature gate (about 2-8ms per brain, measured on
    three live brains), where nearly every turn stops. Stage 2, the real copy, runs only when
    the source tree changed, or when skills failed to copy last time; then ONLY those slugs are
    copied again (_MIRROR_RETRY), so a permanently broken skill costs its own rglob, not the
    whole brain on every turn.

    KNOWN LIMIT: the signature describes the SOURCE and the cache lives in memory, so a mirror
    damaged from OUTSIDE while the source stays the same heals only after a restart. That is a
    deliberate trade (see spec mirror-skills-tree-design.md). Toggling a skill DOES heal: the
    disable branch of /skills/toggle (main.py) moves the source to .disabled and calls this
    function right there, so the cache records the disabled signature at once and re-enabling
    always computes a different signature and copies everything again. (The first B4 version
    did not call it on disable; since rename keeps st_mtime_ns/st_size, re-enabling returned to
    the exact cached signature and the rmtree'd mirror was never rebuilt until restart. That
    CRITICAL bug is fixed and guarded in test_system_sync.py.)"""
    brain = Path(root)
    canonical = brain / 'skills'
    if not canonical.is_dir():
        return
    key = _root_key(brain, OSError)
    try:
        sig = _mirror_signature(canonical)

        def unchanged() -> bool:
            return bool(sig) and _MIRROR_SIG.get(key) == sig

        if unchanged() and not _MIRROR_RETRY.get(key):
            return  # stage 1: same tree and nothing owed, the common case
        lock = _mirror_lock(key)
        if not lock.acquire(blocking=False):
            return  # another thread is mirroring this very root; it covers our work too
        try:
            # Check AGAIN now that the lock is held; this second check is the whole point of
            # double-checked locking. Getting the lock does not mean nobody just finished our
            # job: another thread may have copied, stored the signature and released the lock
            # right before we took it (the lock was free, so acquire succeeded). Without this,
            # two threads that both saw "changed" in stage 1 would both copy.
            # Compare the SAME `sig` taken in stage 1, never a fresh one: it is the snapshot
            # this copy is based on. POST /skills may write in the meantime, and a recomputed
            # signature would compare a different snapshot than the one we are about to copy.
            owed = _MIRROR_RETRY.get(key)
            if unchanged() and not owed:
                return
            # Same tree but still here: only the skills that failed earlier are owed, so copy
            # just those. A changed tree copies everything (old debts included). This keeps the
            # hot path around 2-8ms with a PERMANENTLY broken skill; "no cache on error" would
            # mean a full rglob + copy2 of the whole brain every turn. On a synthetic brain
            # built for the measurement (27 skills/135 files, not any real brain) that was
            # 161ms per turn against 18ms when stage 1 hits, worse than the ~52ms this design
            # replaced. Permanent failures are real (MAX_PATH on deep references/ under a long
            # brain path, a file held by another process, ACL trouble) and must not become a
            # per-turn tax.
            failed = set()
            for folder in _mirror_targets(canonical, owed if unchanged() else None):
                try:
                    _copy_skill_into_mirror(folder, brain / '.claude' / 'skills')
                except Exception as e:
                    # one broken skill does not block the rest; remember its name so the next
                    # call retries only it
                    failed.add(folder.name)
                    _say(f'[skill mirror] {folder.name}: {type(e).__name__}: {e}')
            # Store the signature of the snapshot this copy actually used (`sig` from stage 1),
            # not one computed now. The source can move during the copy (POST /skills writing
            # mid-session is the main case this path serves). If it jumped from S_old to S_new
            # we copied S_old; caching S_new would claim the mirror is current, stage 1 would
            # exit forever and the update would be lost. Caching the snapshot costs at worst one
            # extra copy next call. It is also what makes acquire(blocking=False) above valid:
            # a thread that misses the lock trusts the holder to record exactly what it copied.
            # Failed skills no longer prevent caching; they are kept apart in _MIRROR_RETRY.
            # _MIRROR_RETRY is written BEFORE _MIRROR_SIG: stage 1 reads the two dicts in two
            # separate steps, and in this order any thread that sees the NEW signature also
            # sees the NEW debt list, so no retry is skipped.
            if failed:
                _MIRROR_RETRY[key] = failed
            else:
                _MIRROR_RETRY.pop(key, None)
            if sig:
                _MIRROR_SIG[key] = sig
        finally:
            lock.release()
    except Exception as e:
        _say(f'[skill mirror] {brain}: {type(e).__name__}: {e}')


# ---- the sync itself ----


def _loop_keeping_user_fields(new_content: str, cur_text: str) -> str:
    """New loop text that keeps the operational fields the user set (enabled/mode/interval...)."""
    fresh_meta, fresh_body = _split_frontmatter(new_content)
    user_meta = _split_frontmatter(cur_text)[0]
    for name in _LOOP_VOLATILE_KEYS:
        if name != 'updated' and name in user_meta:
            fresh_meta[name] = user_meta[name]
    fresh_meta['updated'] = _today_stamp()
    header = yaml.safe_dump(
        fresh_meta,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=1000,
    ).strip()
    if not fresh_body.strip():
        return f'---\n{header}\n---\n'
    return f'---\n{header}\n---\n{fresh_body.lstrip()}'


_LOCK = threading.Lock()
_SYNCED_ROOTS: set = set()


def _item_destination(brain: Path, kind: str, slug: str, rel: str) -> Path:
    if kind != 'skill':
        return brain / 'Naota' / 'loops' / f'{slug}.md'
    # Extra files follow their skill folder: a disabled skill keeps ALL its files under
    # .disabled, not just SKILL.md. Whether it is disabled is read from SKILL.md.
    head_on, head_off = _skill_paths(brain, slug)
    disabled = head_off.exists() and not head_on.exists()
    on_path, off_path = _skill_paths(brain, slug, rel)
    return off_path if disabled else on_path


def _sync_item(brain: Path, files: dict, item, result: dict) -> bool:
    """Install, update or leave one system file. True when the manifest changed."""
    key, kind, slug, content, rel = item
    hasher = skill_hash if kind == 'skill' else loop_hash
    shipped = hasher(content)
    target = _item_destination(brain, kind, slug, rel)
    known = files.get(key) or {}

    if not target.exists():
        # missing: install (system files come back on their own; disabling uses .disabled)
        _write_atomically(target, content)
        files[key] = {'hash': shipped, 'status': 'managed'}
        result['installed'].append(key)
        return True

    on_disk_text = target.read_text(encoding='utf-8')
    on_disk = hasher(on_disk_text)
    if on_disk == shipped:
        # already current: only make sure the manifest says so (brains from before it)
        if known.get('hash') == shipped and known.get('status') == 'managed':
            return False
        files[key] = {'hash': shipped, 'status': 'managed'}
        return True

    recorded = known.get('hash')
    untouched = on_disk == recorded or on_disk in LEGACY_HASHES.get(key, set())
    if untouched:
        # an old seed nobody edited: follow the app version
        if kind == 'loop':
            _write_atomically(target, _loop_keeping_user_fields(content, on_disk_text))
        else:
            _write_atomically(target, content)
        files[key] = {'hash': shipped, 'status': 'managed'}
        result['updated'].append(key)
        return True

    # edited by the user: their copy wins and the app stops touching it
    result['kept_user'].append(key)
    if known.get('status') == 'user-modified':
        return False
    files[key] = {'hash': recorded or on_disk, 'status': 'user-modified'}
    return True


def sync_brain(brain_root) -> dict:
    """Bring the system abilities into one brain. Idempotent, safe to run any number of times.
    Returns {"ok", "installed": [...], "updated": [...], "kept_user": [...]}."""
    brain = Path(brain_root)
    report = {'ok': True, 'installed': [], 'updated': [], 'kept_user': []}
    with _LOCK:
        # 1. Move legacy .claude/skills into skills/ BEFORE installing system skills, so a
        #    system skill the user disabled (its .disabled tree moved too) is not re-enabled.
        with _logged(f'[system sync] migrate {brain}'):
            migrate_brain(brain)
        # 2. Install or update system skills and loops in the canonical tree.
        shipped_items = _system_items()
        manifest = _load_manifest(brain)
        tracked = manifest['files']
        dirty = False
        for item in shipped_items:
            try:
                dirty = _sync_item(brain, tracked, item, report) or dirty
            except Exception as e:
                _say(f'[system sync] {item[0]} @ {brain}: {type(e).__name__}: {e}')
                report['ok'] = False
        if dirty:
            with _logged(f'[system sync] writing manifest {brain}'):
                _save_manifest(brain, manifest)
        # 3. Mirror skills/ into .claude/skills for native Claude (cwd=brain).
        with _logged(f'[system sync] mirror {brain}'):
            mirror_skills(brain)
    return report


def ensure_synced(brain_root) -> dict | None:
    """Sync each brain root once per process lifetime; cheap enough for the hot path.
    An external brain picked through 'path:' is covered on its first use."""
    key = _root_key(brain_root, Exception)
    with _LOCK:
        first_visit = key not in _SYNCED_ROOTS
        _SYNCED_ROOTS.add(key)
    if not first_visit:
        return None
    try:
        outcome = sync_brain(brain_root)
    except Exception as e:
        _say(f'[system sync] {brain_root}: {type(e).__name__}: {e}')
        return None
    added, refreshed = outcome.get('installed'), outcome.get('updated')
    if added or refreshed:
        _say(f'[system sync] {brain_root}: installed {len(added)}, updated {len(refreshed)}')
    return outcome


# ---- LEGACY_HASHES data ----
# Seeds shipped BEFORE the manifest existed (one hash each where the text never changed).


def _legacy(key: str, *hashes: str) -> None:
    LEGACY_HASHES[key] = set(hashes)


_legacy(
    'skills/ingest-source',
    # also the copy before contextual retrieval
    '313675bc61ad2aae69b282e9289a1a126ce89eb7688e1e2bfa3cfa409428878d',
)
_legacy(
    'skills/naota-builder',
    '24081f68ed0152b09fc482dc79680e68e249e8153bc1c442f4a01af15b7f012f',
    # before the metaprompt frame was added
    '6f040dde409adf27ee69fed22c2c0490a5717c53a640d02d02fd670ee1bbfd76',
    # before fix I1 final-fix-gd2: the Loop section taught hand-written YAML instead of
    # naota_schedule, and the template lacked owner_chat/goal
    'b399b173c59b4a6c61fdf294944aec06e9cd6cdcd28d02cabaf1cbb424dc844b',
    # before agents moved from `group` to `tags`
    '407a1eebf9248304be7d7d9db11d627afb38ef2fdb446661f8a68df776acd8f2',
    # before the agent template gained model_provider
    '886c8abf0fbc02bf7d605cc398ae75e2e5e1505d3f9333679abf6ea0a7f5b8e2',
    # before the plugin section switched to the naota_plugin tool
    '614d78decdd8501f983bbb1fc14a7de491f1bdbc28817b062c87a3dfaaec8b8e',
)
_legacy(
    'skills/lint-wiki',
    'd12ab25e78405804c378af7ffb13c136d5fd6639cd5140b17231a533704b8bc8',
    # before it started from naota_wiki op=map
    '68e678ad331e4a93bfa5fb0e8b173ea9fa9be83a0e47315d64c41346b9dd9e60',
)
_legacy(
    'skills/query-wiki',
    'de1f90fb9094ea7ab66fef95b62f0c8627058599165bb0ba1ae99e40163eb261',
    # before it searched with naota_wiki instead of reading wiki/index.md
    'e02eb3ba911b3bd7f1ef79447e5b37d8f7368f3c4793504af0851272f6325d4d',
)


if __name__ == '__main__' and '--hash' in sys.argv:
    # Print the normalised hashes of the CURRENT system files; run it before editing one so
    # the old hash can go into LEGACY_HASHES of the next release.
    for item_key, item_kind, _slug, item_text, _rel in _system_items():
        digest_fn = skill_hash if item_kind == 'skill' else loop_hash
        print(f'{item_key}: {digest_fn(item_text)}')
