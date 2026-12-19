"""Owner controls over a brain's memory (Naota Core spec, sections 10, 12 and 13).

Memory itself is unchanged: `memory/MEMORY.md` is the index every turn loads, and each memory is one
file under `memory/facts/`. This module only adds the controls on top of that layout:

- list every memory together with its frontmatter fields (type, origin, source, status, dates);
- edit the text or type of a memory, which marks it as written by the owner;
- forget a memory: its file and index line go away, and only a hash of its text is kept in
  `memory/forgotten.json`, so the learner and the index curator never resurrect it from old chats;
- a learning switch per brain (`memory/learning.json`). Off means the learner and agent lessons write
  nothing new and the model is told so; existing memories keep being used.

What forgetting cannot reach is said on screen and in the docs: git history of a versioned brain, and
backups taken earlier. Chats and memory are independent: removing one never removes the other.

The owner's profile is shared by all brains and stored in `STATE_DIR/user_profile.md` (spec 10.2).
An instance belongs to one account, hence one file. The prompt puts it before the brain's memory, so
the brain's own memory takes precedence on any conflict (10.3).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
import unicodedata
import contextlib
from pathlib import Path
from typing import Any

import fastyaml
import main_prompt_rendering
import yaml

_LOCK = threading.RLock()
FORGOTTEN = 'forgotten.json'
LEARNING = 'learning.json'
PROFILE_MAX = 4000

_SAFE_SLUG = re.compile(r'^[^\s/\\:]{1,120}$')
_MARKUP_CHARS = re.compile(r'[`*_>#\-\[\]()|]')
_SPACES = re.compile(r'\s+')
_PLAIN_KEY_LINE = re.compile(r'^([A-Za-z_][\w-]*):(?:[ \t]+(.*))?$')
_INDEX_ENTRY = re.compile(r'\s*-\s*\[([^\]]+)\]\(facts/([^)]+?)\.md\)\s*(?:[-:]\s*(.*))?$')

_FORGOTTEN_CAP = 2000
_EDIT_TOOLS = ('Write', 'Edit', 'MultiEdit', 'NotebookEdit')


def _flatten_for_hash(text: str) -> str:
    """Lowercase NFC text with markdown punctuation and runs of whitespace reduced to single spaces."""
    lowered = unicodedata.normalize('NFC', str(text or '')).lower()
    return _SPACES.sub(' ', _MARKUP_CHARS.sub(' ', lowered)).strip()


def fingerprint(content: str) -> str:
    """Twenty hex chars of SHA-256 over the flattened text; recognises a memory without storing it."""
    flat = _flatten_for_hash(content)
    if not flat:
        return ''
    return hashlib.sha256(flat.encode('utf-8')).hexdigest()[:20]


def _value_from_plain_line(raw_value: str) -> Any:
    """Parse one header value on its own. Text that only looks like a mapping stays text."""
    if not raw_value:
        return ''
    try:
        parsed = fastyaml.safe_load(raw_value)
    except Exception:  # noqa: BLE001 - not YAML by itself, so keep what was written
        return raw_value
    # The earlier writer only produced a mapping in `{...}` form; `Note: example` is just a phrase.
    if isinstance(parsed, dict) and not raw_value.startswith('{'):
        return raw_value
    return parsed


def _rescue_plain_header(header: str) -> dict | None:
    """Recover a header that YAML rejects but that still has one `key: value` per line.

    The old unquoted writer produced exactly that shape (`description: Note: example`). Each value is
    parsed separately so lists and dates come back typed. Any other shape (indentation, a line without
    a key) gives None, because guessing could drop data.
    """
    recovered: dict[str, Any] = {}
    for line in str(header or '').splitlines():
        line = line.rstrip()
        if not line.strip():
            continue
        match = _PLAIN_KEY_LINE.match(line)
        if match is None:
            return None
        recovered[match.group(1)] = _value_from_plain_line((match.group(2) or '').strip())
    return recovered or None


def _read(raw: str) -> tuple[dict, str, str]:
    """Return (meta, body, state) for a memory file.

    state is 'none' without frontmatter, 'ok' for a YAML mapping, 'salvaged' when the plain-line
    rescue worked, and 'broken' otherwise. A broken file yields meta {} that must never be saved back.
    """
    pieces = fastyaml.split_frontmatter(raw)
    if not pieces:
        return {}, str(raw or '').strip(), 'none'
    header, rest = pieces[0], pieces[1].strip()
    try:
        parsed = fastyaml.safe_load(header) or {}
    except Exception:  # noqa: BLE001
        parsed = None
    if isinstance(parsed, dict):
        return parsed, rest, 'ok'
    rescued = _rescue_plain_header(header)
    if rescued is None:
        return {}, rest, 'broken'
    return rescued, rest, 'salvaged'


def _split(raw: str) -> tuple[dict, str]:
    fields, body, _ = _read(raw)
    return fields, body


def _yaml_lines(meta: dict) -> str:
    """Frontmatter text for the non-empty entries of `meta`, quoted wherever YAML needs it.

    Uses the same dump options as learn.dump_fm, so a colon, `#`, quotes or a leading `[` read back
    as the same value.
    """
    present = {}
    for key, value in meta.items():
        if value is None or str(value) == '':
            continue
        present[key] = value
    if not present:
        return ''
    return yaml.safe_dump(
        present, allow_unicode=True, sort_keys=False, default_flow_style=False, width=1000
    )


def _join(fields: dict, body: str) -> str:
    return f'---\n{_yaml_lines(fields)}---\n{body.strip()}\n'


def _append_header_keys(text: str, extra: dict) -> str | None:
    """Insert `extra` just before the closing `---`, leaving existing header bytes untouched.

    Returns None when the text has no frontmatter.
    """
    pieces = fastyaml.split_frontmatter(text)
    if not pieces:
        return None
    # The closing fence always starts a line, three characters before the body begins.
    fence_at = len(text) - len(pieces[1]) - 3
    return f'{text[:fence_at]}{_yaml_lines(extra)}{text[fence_at:]}'


def valid_slug(name) -> bool:
    candidate = str(name or '')
    hidden_or_climbing = candidate.startswith('.') or '..' in candidate
    return not hidden_or_climbing and _SAFE_SLUG.match(candidate) is not None


def _text_or_none(path: Path) -> str | None:
    """File contents as text, or None when the file cannot be opened."""
    with contextlib.suppress(OSError):
        return path.read_text(encoding='utf-8')
    return None


def _write_atomically(target: Path, content: str) -> None:
    staging = target.with_name(f'{target.name}.tmp')
    staging.write_text(content, encoding='utf-8')
    staging.replace(target)


# Forgotten memories


def _forgotten_file(memory_dir) -> Path:
    return Path(memory_dir).joinpath(FORGOTTEN)


def _load_json(path: Path):
    """Parsed JSON from `path`, or None when the file is missing or not JSON."""
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def forgotten(memory_dir: Path) -> list[dict]:
    stored = _load_json(_forgotten_file(memory_dir))
    if not isinstance(stored, dict):
        return []
    return [entry for entry in stored.get('items') or [] if isinstance(entry, dict)]


def is_forgotten(memory_dir: Path, *, slug: str = '', text: str = '') -> bool:
    """Whether this slug or this exact text was deliberately forgotten; asked before relearning."""
    wanted_fp = fingerprint(text) if text else ''
    return any(
        (slug and entry.get('slug') == slug) or (wanted_fp and entry.get('fp') == wanted_fp)
        for entry in forgotten(memory_dir)
    )


def _record_forgotten(memory_dir: Path, slug: str, title: str, body: str) -> None:
    entries = forgotten(memory_dir)
    entries.append(
        {
            'slug': slug,
            'fp': fingerprint(body),
            'title': str(title or slug)[:80],
            'at': time.strftime('%Y-%m-%d'),
        }
    )
    payload = json.dumps({'items': entries[-_FORGOTTEN_CAP:]}, ensure_ascii=False, indent=1)
    _write_atomically(_forgotten_file(memory_dir), payload)


# Writes that do not show up as files under memory/.
# Lessons added or revoked via the memory tool are kept in the lesson store. The turn receipt and the
# empty-claim check in memory_receipt still need to see that a write happened, so the tools log it here.
_LAST_WRITE_AT: dict[str, float] = {}


def note_change(memory_dir) -> None:
    stamp = time.time()
    with _LOCK:
        _LAST_WRITE_AT[str(Path(memory_dir))] = stamp


def changed_since(memory_dir, moment: float) -> bool:
    last = _LAST_WRITE_AT.get(str(Path(memory_dir)), 0.0)
    return last >= float(moment or 0)


# Learning switch


def learning_enabled(memory_dir: Path) -> bool:
    setting = _load_json(Path(memory_dir) / LEARNING)
    switched_off = isinstance(setting, dict) and setting.get('enabled') is False
    return not switched_off


def set_learning(memory_dir: Path, enable: bool) -> bool:
    enabled = bool(enable)
    switch_file = Path(memory_dir) / LEARNING
    switch_file.parent.mkdir(parents=True, exist_ok=True)
    switch_file.write_text(
        json.dumps({'enabled': enabled, 'updated': time.strftime('%Y-%m-%d')}), encoding='utf-8'
    )
    return enabled


LEARNING_OFF_NOTE = (
    '\n\n# === GHI NHỚ MỚI ĐANG TẮT (saving new memories is OFF) ===\n'
    'The user has turned off saving new memories for this brain. Keep using the memory that exists, '
    'but do NOT create or edit files in memory/ and do not add lines to MEMORY.md. If the user asks '
    'you to remember something, say clearly that saving memories is off and where to turn it back on '
    '(Naota Core, its memory section).'
)


# Listing, editing and forgetting


def _index_titles(memory_dir: Path) -> dict[str, str]:
    """Map slug to title using MEMORY.md and the secondary indexes; the first file listed wins."""
    from memory_index_files import index_files

    titles: dict[str, str] = {}
    for index_file in index_files(memory_dir):
        content = _text_or_none(index_file)
        if content is None:
            continue
        for line in content.splitlines():
            entry = _INDEX_ENTRY.match(line)
            if entry is None:
                continue
            titles.setdefault(entry.group(2), entry.group(1).strip())
    return titles


_LISTED_FIELDS = ('type', 'origin', 'provenance', 'source', 'status', 'scope', 'created', 'updated')


def _first_text_line(body: str) -> str:
    for line in body.splitlines():
        if line.strip():
            return line.strip()
    return ''


def list_memories(memory_dir: Path) -> list[dict[str, Any]]:
    facts_dir = Path(memory_dir) / 'facts'
    known_titles = _index_titles(memory_dir)
    if not facts_dir.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for fact in sorted(facts_dir.glob('*.md')):
        raw = _text_or_none(fact)
        if raw is None:
            continue
        fields, body = _split(raw)
        if fields.get('superseded_by'):
            continue  # a newer memory replaced this one
        row: dict[str, Any] = {
            'slug': fact.stem,
            'title': known_titles.get(fact.stem) or _first_text_line(body)[:80] or fact.stem,
            'body': body[:2000],
        }
        row.update((name, str(fields.get(name) or '')) for name in _LISTED_FIELDS)
        rows.append(row)
    rows.sort(key=lambda row: (row['updated'] or row['created'], row['slug']), reverse=True)
    return rows


def _fact_file(memory_dir, slug: str) -> Path:
    return Path(memory_dir, 'facts', f'{slug}.md')


def _require_slug(slug) -> None:
    if not valid_slug(slug):
        raise ValueError('bad slug')


def edit_memory(memory_dir: Path, slug: str, body: str, type_: str | None = None) -> dict:
    _require_slug(slug)
    new_body = str(body or '').strip()
    if not new_body:
        raise ValueError('empty')
    fact = _fact_file(memory_dir, slug)
    with _LOCK:
        if not fact.is_file():
            raise FileNotFoundError(slug)
        fields, _, state = _read(fact.read_text(encoding='utf-8'))
        if state == 'broken':
            # Saving the empty meta would wipe every key; the owner has to repair the header first.
            raise ValueError('frontmatter unreadable')
        if type_:
            fields['type'] = str(type_)[:20]
        today = time.strftime('%Y-%m-%d')
        # Written by the owner, so it counts as confirmed rather than inferred.
        fields.update(origin='owner-edited', status='confirmed', updated=today)
        fact.write_text(_join(fields, new_body), encoding='utf-8')
    return {'slug': slug, 'updated': today}


# main.py installs a callback here, invoked with (memory dir, {slug, title, learned}) after forgetting.
# When the owner removes something Naota learned by itself, that is strong evidence the learner erred.
on_forget = None


def _drop_index_line(index_file: Path, slug: str) -> bool:
    """Remove the index line pointing at `slug`; True when such a line was found."""
    marker = f'(facts/{slug}.md)'
    found = False
    with contextlib.suppress(OSError):
        lines = index_file.read_text(encoding='utf-8').splitlines(keepends=True)
        remaining = [line for line in lines if marker not in line]
        found = len(remaining) != len(lines)
        if found:
            index_file.write_text(''.join(remaining), encoding='utf-8')
    return found


def forget_memory(memory_dir: Path, slug: str) -> dict:
    """Remove a memory, keeping only its hash so it is not learnt again; report what went away."""
    _require_slug(slug)
    folder = Path(memory_dir)
    fact = _fact_file(folder, slug)
    with _LOCK:
        if not fact.is_file():
            raise FileNotFoundError(slug)
        fields, body = _split(fact.read_text(encoding='utf-8'))
        title = _index_titles(folder).get(slug, '') or slug
        _record_forgotten(folder, slug, title, body)
        fact.unlink()
        line_dropped = _drop_index_line(folder / 'MEMORY.md', slug)
    result = {'slug': slug, 'title': title, 'index_line_removed': line_dropped}
    listener = on_forget
    if listener is not None:
        # `learned` is true only for memories the self-learning loop wrote (origin naota-learned).
        self_learned = str(fields.get('origin') or '') == 'naota-learned'
        try:
            listener(folder, {**result, 'learned': self_learned})
        except Exception as exc:  # noqa: BLE001 - the forget already happened; a listener cannot undo it
            print(f'[memory forget] listener: {type(exc).__name__}: {exc}', file=sys.stderr)
    return result


# Owner profile, shared by every brain


def _profile_path() -> Path:
    import config

    return Path(config.STATE_DIR, 'user_profile.md')


def read_profile() -> str:
    stored = _text_or_none(_profile_path()) or ''
    return stored.strip()[:PROFILE_MAX]


def write_profile(new_text: str) -> str:
    cleaned = str(new_text or '').strip()[:PROFILE_MAX]
    target = _profile_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    _write_atomically(target, f'{cleaned}\n' if cleaned else '')
    return cleaned


def profile_block() -> str:
    """Prompt section with the owner's profile, placed ahead of the brain's memory."""
    # read_profile has already trimmed and capped the text; pass it on untouched, including any
    # whitespace sitting at the cap.
    return main_prompt_rendering.render_profile_block(read_profile(), preserve_full_protected=True)


# Claude Code deny rules, and the source stamp on new memories


def claude_deny_rules(brain_root) -> list[str]:
    """`disallowed_tools` entries for a Claude Code turn in this brain.

    Deny rules apply even under bypassPermissions. The model may never write the learning switch or
    the forgotten list; when learning is off, nothing under memory/ is writable. Every path appears
    twice: relative to the brain (the turn's cwd) and absolute.
    """
    if not brain_root:
        return []
    root = Path(brain_root)
    protected = (
        [f'memory/{LEARNING}', f'memory/{FORGOTTEN}']
        if learning_enabled(root / 'memory')
        else ['memory/**']
    )
    rules: list[str] = []
    for relative in protected:
        absolute = '/' + str((root / relative).as_posix()).lstrip('/')
        for tool in _EDIT_TOOLS:
            # A leading `//` marks an absolute path in Claude Code's rule syntax.
            rules.extend((f'{tool}({relative})', f'{tool}(/{absolute})'))
    return rules


# Spans of background work that may write files, one entry per run: [brain key, start, end], where
# end stays 0.0 while it runs. Chat turns stamp the memories they changed with their own source, and a
# memory written at the same time by a Kanban job, reminder or loop used to inherit that source. Now a
# memory changed while such work overlaps gets no source at all, since none beats a wrong one.
_WRITER_SPANS: list[list] = []
_SPAN_RETENTION_S = 3600
# Covers mtime granularity plus the gap between a write and the span reading the clock.
_STAMP_SLACK_S = 1.0


def _brain_identity(location) -> str:
    try:
        resolved = str(Path(location).expanduser().resolve())
    except Exception:  # noqa: BLE001
        resolved = str(location)
    return os.path.normcase(resolved)


def _within(path_key: str, brain_key: str) -> bool:
    return path_key == brain_key or path_key.startswith(brain_key.rstrip(os.sep) + os.sep)


@contextlib.contextmanager
def background_writer(brain_root, mode: str = 'full'):
    """Register background work in `brain_root` that may write (`auto`, `full`; `suggest` only reads)."""
    writes = str(mode or 'full').strip().lower() in ('auto', 'full')
    if brain_root and writes:
        entry = [_brain_identity(brain_root), time.time(), 0.0]
        with _LOCK:
            oldest_kept = time.time() - _SPAN_RETENTION_S
            _WRITER_SPANS[:] = [old for old in _WRITER_SPANS if not old[2] or old[2] >= oldest_kept]
            _WRITER_SPANS.append(entry)
        try:
            yield
        finally:
            entry[2] = time.time()
    else:
        yield


def background_active(brain_root) -> bool:
    """True while a loop, reminder or Kanban job is running in `brain_root`.

    luot_dang_chay checks this before attributing a turnless tool call to a chat, because during such
    work the call may belong to the work itself.
    """
    if not brain_root:
        return False
    key = _brain_identity(brain_root)
    with _LOCK:
        return any(not end and _within(key, brain) for brain, _, end in _WRITER_SPANS)


def _overlapping_spans(location, since: float) -> list[tuple]:
    """(start, end) of writers in the brain containing `location` alive at or after `since`."""
    key = _brain_identity(location)
    now = time.time()
    found = []
    with _LOCK:
        for brain, start, end in _WRITER_SPANS:
            finished = end or now
            if finished >= since and _within(key, brain):
                found.append((start, finished))
    return found


def background_at(brain_root, ts: float, slack: float = 2.0) -> bool:
    """Whether a background writer of `brain_root` was running at `ts`.

    change_receipt uses it: a schedule or file that appeared at that moment may belong to that work
    rather than to the chat turn.
    """
    if not brain_root:
        return False
    try:
        moment = float(ts)
    except (TypeError, ValueError):
        return False
    spans = _overlapping_spans(brain_root, moment - slack)
    return any(start - slack <= moment <= end + slack for start, end in spans)


def _written_by_background(mtime: float, spans: list[tuple]) -> bool:
    return any(start - _STAMP_SLACK_S <= mtime <= end + _STAMP_SLACK_S for start, end in spans)


def stamp_new_facts(memory_dir, *, source: str, since: float) -> list[str]:
    """Add the chat and date as `source` to memories this turn wrote without one (spec 12.3).

    The model is asked to record a source; this makes sure it is there. Returns the stamped slugs.
    """
    facts_dir = Path(memory_dir) / 'facts'
    if not source or not facts_dir.is_dir():
        return []
    busy_spans = _overlapping_spans(memory_dir, since)
    stamped: list[str] = []
    for fact in facts_dir.glob('*.md'):
        try:
            mtime = fact.stat().st_mtime
            if mtime < since:
                continue
            if _written_by_background(mtime, busy_spans):
                continue  # background work was writing here then, so the author is unknown
            text = fact.read_text(encoding='utf-8')
        except OSError:
            continue
        fields, body, state = _read(text)
        if state in ('broken', 'salvaged'):
            # Rebuilding an invalid header from what could be parsed would lose keys or quoting.
            print(
                f'[memory stamp] {fact.name}: frontmatter is not valid YAML, left as is',
                file=sys.stderr,
            )
            continue
        if not body or fields.get('source'):
            continue
        extra = {'source': source[:120]}
        if fields.get('origin') == 'owner-edited' and not fields.get('status'):
            extra['status'] = 'confirmed'
        # Only append the new keys: regenerating the whole header used to strip quotes elsewhere.
        if state == 'ok':
            updated_text = _append_header_keys(text, extra)
        else:
            updated_text = _join(extra, body)
        with _LOCK:
            try:
                fact.write_text(updated_text, encoding='utf-8')
            except OSError:
                continue
            stamped.append(fact.stem)
    return stamped
