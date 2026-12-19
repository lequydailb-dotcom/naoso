"""Skill discovery for a brain: the one place main.py and mcp_hub.py both ask, so the API side and
the CLI side can never disagree about which skills exist.

Where skills live inside a brain:
  - <brain>/skills/<slug>/SKILL.md is the canonical copy and the only place that is written
    (flat, next to agents/, workflows/ and memory/).
  - Older places that are still read, never written:
        <brain>/.claude/skills/<slug>   legacy, and the mirror Claude Code loads natively (cwd=brain)
        <brain>/.agents/<slug>          the oldest layout
  - A switched-off skill sits in <base>/.disabled/<slug>.

Naota owns this router, independent of any engine: every brain (Claude, Codex, OpenRouter, the
API engines) learns about skills from here, through the list in the system prompt and the
naota_use_skill tool. The `.claude/skills` mirror is a derived bonus for Claude Code only.

Everything in this module only reads and tolerates OSError. Moving legacy skills into place and
writing the mirror happen in system_sync.py.

The description limits (SKILL_DESC_MAX, SKILL_SUMMARY_MAX) are defined here too, so a skill author
is measured by one ruler instead of a different cut in every caller.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import unicodedata
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import fastyaml
from skill_asset_io import open_skill_source

# One path segment: no '/', no '..', so base / slug cannot climb out of base.
_SLUG_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')

# Per-language frontmatter keys such as `description_en` or `name_th`: a two-letter code, the same
# shape lang_registry.chuan_hoa produces.
_KHOA_NGON_NGU_RE = re.compile(r'^(name|description)_([a-z]{2})$')

# Read order. The canonical folder comes first, so it wins whenever a slug appears twice.
_READ_BASES = ('skills', '.claude/skills', '.agents')
_DISABLED = '.disabled'
_SKILL_FILE = 'SKILL.md'
_DEFAULT_GROUP = 'Chung'

# A description may be up to 1,024 characters, as in the Agent Skills standard; skills imported
# from Anthropic or other stores are written to that size, and the earlier cap of 150 cut most of
# them. That cap existed because every description used to be pasted into the system prompt. Now
# the prompt lists slugs only and `skill_finder` ranks skills by their full description each turn,
# so the whole text is useful. The limit is still checked on every write (POST /skills, learn.py),
# so nothing longer is ever stored and then silently shortened.
SKILL_DESC_MAX = 1024

# The one-line form still shown in two places: the `.claude/skills` mirror that Claude Code loads
# (system_sync shortens the mirror's copy; the canonical file keeps everything) and the first body
# line that stands in when a skill has no description.
SKILL_SUMMARY_MAX = 150

# Entry and character caps of the old descriptive skill list. `cat_theo_ngan_sach` still applies
# them for the improvement trial catalog; SKILL_LIST_CHAR_BUDGET is now also the budget of the
# names-only router list, roughly 150 slugs.
SKILL_LIST_MAX = 40
SKILL_LIST_CHAR_BUDGET = 4000

# Stock openings ("Use this skill when ...") that every skill shares. They spend the character
# budget without telling one skill from another, so writes refuse them.
_BOILERPLATE_OPENINGS = (
    r'kích\s+hoạt\s+khi',
    r'sử\s+dụng\s+skill\s+này\s+khi',
    r'dùng\s+skill\s+này\s+khi',
    r'skill\s+này\s+(dùng|được\s+dùng)',
    r'use\s+this\s+skill\s+when',
    r'activate\s+when',
)
_DESC_BOILERPLATE_RE = re.compile(r'^\s*(' + '|'.join(_BOILERPLATE_OPENINGS) + ')', re.I)


def validate_description(description) -> str | None:
    """Check a description before it is saved. None means fine; otherwise the reason, ready to show
    the user. Pure, no I/O, so the module stays read-only."""
    text = (description or '').strip()
    # Empty is allowed: POST /skills falls back to the first body line.
    reason = None
    if text:
        # Imported late so this module's top level needs only the stdlib and fastyaml.
        import localefmt

        size = len(text)
        cap = SKILL_DESC_MAX
        if size > cap:
            reason = localefmt.chu(
                f'description dài {size} ký tự, vượt trần {cap} (chuẩn Agent Skills). '
                f'Naota chỉ đọc {cap} ký tự đầu để tìm skill, phần dư bị bỏ qua. Rút gọn, '
                "đưa ví dụ chi tiết xuống mục '## Khi nào dùng' trong thân file.",
                f'description is {size} characters, over the {cap} limit (the Agent Skills '
                f'standard). Naota reads only the first {cap} characters to find a skill, so '
                "the rest is ignored. Shorten it and move detailed examples into a '## When to "
                "use' section in the body.",
            )
        elif _DESC_BOILERPLATE_RE.match(text):
            reason = localefmt.chu(
                "description mở đầu bằng cụm sáo rỗng (vd 'Kích hoạt khi ...'). Mọi "
                'skill đều mở như vậy nên nó đốt ngân sách mà không phân biệt gì. Nêu '
                "thẳng năng lực, vd 'Tóm tắt biên bản họp thành danh sách việc cần làm.'",
                "description opens with filler (e.g. 'Activates when ...'). Every "
                'skill opens that way, so it burns the budget without telling skills apart. '
                "State the capability directly, e.g. 'Summarize meeting minutes into a list "
                "of action items.'",
            )
    return reason


def _clean_text(value) -> str:
    return value.strip() if isinstance(value, str) else ''


def theo_ngon_ngu(meta: dict, khoa: str, lang: str = '') -> str:
    """Frontmatter value of `khoa`, preferring the translation for `lang`.

    With English requested this reads `description_en`, otherwise the plain `description`. A
    missing or blank translation falls back to the original, never to empty: a Vietnamese
    description still routes (models read both), while an empty one would make the skill vanish
    from the router. That is also why translating skill descriptions is optional when a new
    language is added.
    """
    value = ''
    if isinstance(meta, dict):
        code = str(lang or '').strip().lower()[:2]
        if code:
            value = _clean_text(meta.get(f'{khoa}_{code}'))
        value = value or _clean_text(meta.get(khoa))
    return value


def la_khoa_ngon_ngu(key) -> bool:
    """Whether a key is a translation key (`description_en`, `name_th`...). Writers use it to keep
    keys the edit form does not send back."""
    return _KHOA_NGON_NGU_RE.match(str(key or '')) is not None


def ban_dich(meta: dict, khoa: str = 'description') -> dict:
    """Every non-blank translation of `khoa` in the frontmatter, as {language code: text}."""
    found = {}
    if isinstance(meta, dict):
        for key, value in meta.items():
            parts = _KHOA_NGON_NGU_RE.match(str(key))
            text = _clean_text(value)
            if parts is not None and parts.group(1) == khoa and text:
                found[parts.group(2)] = text
    return found


def skills_base(brain_root, canonical: bool = True) -> Path:
    """Skill folder of a brain: <root>/skills when canonical, else the <root>/.claude/skills mirror."""
    if canonical:
        return Path(brain_root) / 'skills'
    return mirror_base(brain_root)


def mirror_base(brain_root) -> Path:
    """Where the mirror goes so Claude Code loads skills natively with cwd=brain."""
    return Path(brain_root).joinpath('.claude', 'skills')


def valid_slug(value: str) -> bool:
    candidate = str(value or '').strip()
    if not candidate or '..' in candidate:
        return False
    return _SLUG_RE.match(candidate) is not None


# Assistants and workflows are single flat .md files, and unlike skill folders (always ASCII) many
# were named with Vietnamese letters: `_slugify("Mây Work")` keeps them, and so do the sample
# assistants ("người-giải-thích.md"). `valid_slug` takes only A-Z0-9, which made the settings of
# every such assistant fail with "Không tải được trợ lý này". This pattern accepts letters of any
# script (Unicode \w) but still exactly one name segment: no `/`, `\`, `:` and no `..`.
_FILE_SLUG_RE = re.compile(r'^[^\W_][\w.-]{0,99}$')


def valid_file_slug(value: str) -> bool:
    candidate = unicodedata.normalize('NFC', str(value or '').strip())
    if not candidate or '..' in candidate:
        return False
    return _FILE_SLUG_RE.match(candidate) is not None


def _bases(brain: Path):
    """(relative name, folder) of every skill base, in read order."""
    return [(base_rel, brain / base_rel) for base_rel in _READ_BASES]


_SWITCHED_OFF = object()


def _look_in(base: Path, name: str):
    """What one base says about a slug: the enabled SKILL.md, None when the slug is not there,
    or _SWITCHED_OFF when it is disabled there or cannot be checked."""
    verdict = _SWITCHED_OFF
    with suppress(OSError):
        if not (base / _DISABLED / name / _SKILL_FILE).is_file():
            candidate = base / name / _SKILL_FILE
            verdict = candidate if candidate.is_file() else None
    return verdict


def resolve_skill_file(root, slug: str) -> Path | None:
    """SKILL.md of an enabled skill, searched in read order. None for a bad slug, a missing
    skill, or one whose first match is switched off. The slug is a single checked segment, so
    joining it to a base cannot leave that base."""
    if valid_slug(slug):
        name = str(slug).strip()
        for _base_rel, base in _bases(Path(root)):
            verdict = _look_in(base, name)
            if verdict is _SWITCHED_OFF:
                break
            if verdict is not None:
                return verdict
    return None


SKILL_ASSET_MAX_BYTES = 1024 * 1024


@dataclass(frozen=True)
class SkillAsset:
    """The bytes of one ordinary skill read, taken once. It grants nothing beyond that read: not an
    improvement grant, not a pin for the whole task."""

    slug: str
    relative_path: str
    content: bytes
    content_hash: str
    frontmatter_hash: str

    @property
    def text(self) -> str:
        # Same result as read_text(errors='replace') with universal newlines.
        decoded = self.content.decode('utf-8', errors='replace')
        return decoded.replace('\r\n', '\n').replace('\r', '\n')


_STAMP_FIELDS = ('st_dev', 'st_ino', 'st_mode', 'st_size', 'st_mtime_ns')


def _skill_stamp(stat_result) -> tuple:
    """Identity and content stamp of a stat result; ctime is left out (see _read_once)."""
    return tuple(getattr(stat_result, field) for field in _STAMP_FIELDS)


def _same_file_throughout(*infos) -> bool:
    """True when every consecutive pair of stat results describes the same unchanged file."""
    return all(_skill_stamp(a) == _skill_stamp(b) for a, b in zip(infos, infos[1:]))


class _Refused(Exception):
    """Internal: the skill file is not safe to hand out as one stable read."""


def _require(condition) -> None:
    if not condition:
        raise _Refused


def _read_once(brain: Path, slug: str, limit: int) -> SkillAsset:
    selected = resolve_skill_file(brain, slug)
    _require(selected is not None)
    real = selected.resolve(strict=True)
    relative = real.relative_to(brain).as_posix()
    at_start = real.stat()
    _require(stat.S_ISREG(at_start.st_mode) and at_start.st_size <= limit)
    with open_skill_source(brain, real, limit) as handle:
        at_open = os.fstat(handle.fileno())
        raw = handle.read(limit + 1)
        at_close = os.fstat(handle.fileno())
    at_end = real.stat()
    _require(len(raw) <= limit and len(raw) == at_start.st_size)
    _require(_same_file_throughout(at_start, at_open, at_close, at_end))
    # On Windows the path stat and the descriptor stat may mean different things by ctime, so
    # ctime is only compared within each kind.
    _require(at_start.st_ctime_ns == at_end.st_ctime_ns)
    _require(at_open.st_ctime_ns == at_close.st_ctime_ns)
    _require(selected.resolve(strict=True) == real)
    _require(resolve_skill_file(brain, slug) == selected)
    header_hash = _frontmatter_header(raw[:16384])[1]
    digest = hashlib.sha256(raw).hexdigest()
    return SkillAsset(str(slug).strip(), relative, raw, digest, header_hash)


def read_skill_asset(root, slug: str, max_bytes: int = SKILL_ASSET_MAX_BYTES) -> SkillAsset | None:
    """Read an enabled skill exactly once. Returns None when the file changed while being read,
    points outside the brain, is not a regular file, or is larger than `max_bytes`."""
    asset = None
    if type(max_bytes) is int and 0 < max_bytes <= SKILL_ASSET_MAX_BYTES:
        with suppress(_Refused, OSError, ValueError, RuntimeError):
            asset = _read_once(Path(root).resolve(strict=True), slug, max_bytes)
    return asset


def _yaml_mapping(header: str) -> dict:
    """Parse a YAML header leniently: anything that is not a mapping becomes {}."""
    parsed = None
    with suppress(Exception):
        parsed = fastyaml.safe_load(header)
    return parsed if isinstance(parsed, dict) else {}


def split_frontmatter(document: str):
    """(meta dict, body). Without frontmatter: ({}, document). Broken YAML gives an empty dict."""
    parts = fastyaml.split_frontmatter(document)
    if parts:
        return _yaml_mapping(parts[0]), parts[1]
    return {}, (document or '')


def read_frontmatter_only(skill_file: Path, max_bytes: int = 16384) -> tuple[dict, str]:
    """Only the bounded YAML header and its hash. Discovery (phase 8) must never take in a body."""
    raw = b''
    with suppress(OSError), skill_file.open('rb') as source:
        raw = source.read(max(512, int(max_bytes)))
    # An unreadable file reads as empty bytes, which have no header.
    header = _frontmatter_header(raw)
    return header


def _frontmatter_header(data: bytes) -> tuple[dict, str]:
    """(meta, sha256 of the header text) from the leading bytes of a file; ({}, '') if none."""
    closing = data.find(b'\n---', 3) if data.startswith(b'---') else -1
    if closing == -1:
        return {}, ''
    header = data[3:closing].decode('utf-8', errors='replace')
    meta = _yaml_mapping(header)
    return meta, hashlib.sha256(header.encode('utf-8', errors='replace')).hexdigest()


def _meta_of(smd: Path, lang: str = '') -> dict:
    """{name, description, group} of one SKILL.md. With no description the first body line stands
    in. `lang` picks `name_<lang>` / `description_<lang>` when present."""
    source_text = None
    with suppress(OSError):
        source_text = smd.read_text(encoding='utf-8', errors='replace')
    if source_text is None:
        return {'name': smd.parent.name, 'description': '', 'group': _DEFAULT_GROUP}
    meta, body = split_frontmatter(source_text)
    description = theo_ngon_ngu(meta, 'description', lang)
    if not description:
        body = (body or '').strip()
        description = body.split('\n')[0][:SKILL_SUMMARY_MAX] if body else ''
    return {
        'name': theo_ngon_ngu(meta, 'name', lang) or smd.parent.name,
        'description': description,
        'group': meta.get('group') or _DEFAULT_GROUP,
    }


def _iter_skill_dirs(base_dir: Path):
    """Skill folders (holding a SKILL.md) directly under base, sorted, without .disabled."""
    with suppress(OSError):
        for entry in sorted(base_dir.iterdir()):
            if entry.is_dir() and entry.name != _DISABLED and (entry / _SKILL_FILE).is_file():
                yield entry


def _disabled_dirs(base: Path):
    """Generator of switched-off skill folders under base/.disabled (unsorted; may raise OSError)."""
    return (
        entry
        for entry in (base / _DISABLED).iterdir()
        if entry.is_dir() and (entry / _SKILL_FILE).is_file()
    )


def _frozen_rows(scope, lang) -> list:
    frozen = []
    for row in scope.manifests(lang):
        relative = row['relative_path']
        extra = {
            'enabled': True,
            'source': str(Path(relative).parent.parent),
            'path': str(scope.root / relative),
        }
        frozen.append({**row, **extra})
    return frozen


def _task_metadata(brain_root, lang):
    """The frozen skill view of the task bound to this call, or None when no task is bound."""
    import sqlite3

    from improvement_blobs import AssetUnavailable
    from improvement_task_skill_scope import ScopeUnavailable, current

    try:
        scope = current(brain_root)
        return None if scope is None else _frozen_rows(scope, lang)
    except (ScopeUnavailable, AssetUnavailable, OSError, sqlite3.Error):
        # A bound task whose view is unavailable must not fall back to reading the live disk.
        return []


class _SkillScan:
    """Collects skills across the read bases; the first base to show a slug decides it."""

    def __init__(self, brain: Path, lang: str):
        self.brain = brain
        self.lang = lang
        self.found = []
        self.seen = set()

    def add(self, folder: Path, base_rel: str, enabled: bool) -> None:
        if folder.name not in self.seen:
            self.seen.add(folder.name)
            self._record(folder, base_rel, enabled)

    def _record(self, folder: Path, base_rel: str, enabled: bool) -> None:
        skill_file = folder / _SKILL_FILE
        meta = _meta_of(skill_file, self.lang)
        self.found.append(
            {
                'slug': folder.name,
                'name': meta['name'],
                'description': meta['description'],
                'group': meta['group'],
                'enabled': enabled,
                'source': base_rel,
                'path': str(skill_file),
            }
        )

    def scan(self, base_rel: str, base: Path) -> None:
        for folder in _iter_skill_dirs(base):
            # A folder whose switch-off marker cannot even be checked is skipped.
            with suppress(OSError):
                if not (base / _DISABLED / folder.name / _SKILL_FILE).is_file():
                    self.add(folder, base_rel, True)
        with suppress(OSError):
            if (base / _DISABLED).is_dir():
                for folder in sorted(_disabled_dirs(base)):
                    self.add(folder, base_rel, False)


def list_skills(root, lang: str = '') -> list:
    """Every skill in the brain, enabled or not, one entry per slug. The canonical folder wins,
    including its on/off state. Items: {slug, name, description, group, enabled, source, path}.
    `lang` is the display and routing language (see theo_ngon_ngu); empty means the file text."""
    frozen = _task_metadata(root, lang)
    if frozen is not None:
        return frozen
    scan = _SkillScan(Path(root), lang)
    for base_rel, base in _bases(scan.brain):
        scan.scan(base_rel, base)
    return scan.found


def _usage_counts(root) -> dict:
    counts = {}
    if root:
        with suppress(Exception):
            import skill_usage

            counts = skill_usage.read_usage(root)
    return counts if isinstance(counts, dict) else {}


def _number(value, kind):
    with suppress(TypeError, ValueError):
        return kind(value or 0)
    return kind(0)


def xep_theo_uu_tien(skills: list, root=None) -> list:
    """Order skills by how much the router should see them: pinned, then most used, then most
    recently used, then by slug.

    The list gets cut when it is too long (SKILL_LIST_MAX), and `list_skills` returns folder
    order, which is alphabetical. Cutting that order would drop an important skill just because
    of its name, silently: the user only notices Naota no longer knows how to do something.
    `skill_usage` already counts uses for exactly this.

    Never raises. A missing or broken usage file falls back to slug order, and a brain that has
    never used a skill has all counts at zero, so its order is the same as before this existed.
    """
    counts = _usage_counts(root)

    def rank(meta):
        record = counts.get(meta.get('slug') or '')
        if not isinstance(record, dict):
            record = {}
        uses = _number(record.get('use_count'), int)
        last_used = _number(record.get('last_used_at'), float)
        # Negated for descending order. The slug breaks ties so the order is the same from one
        # run to the next, which matters a lot when chasing a bug.
        pinned_first = 0 if record.get('pinned') else 1
        return (pinned_first, -uses, -last_used, str(meta.get('slug') or ''))

    with suppress(Exception):
        return sorted(skills, key=rank)
    return list(skills)


def cat_theo_ngan_sach(metas: list, so_max: int = None, ngan_sach: int = None) -> tuple:
    """Keep skills within both an entry cap and a character budget. Returns (kept, how many cut).

    Characters are counted on the line `_skill_router_block` prints ("- slug (name): description"),
    not on the raw dict, because a budget on something we do not send would mean nothing.
    """
    limit = SKILL_LIST_MAX if so_max is None else so_max
    budget = SKILL_LIST_CHAR_BUDGET if ngan_sach is None else ngan_sach
    kept = []
    used = 0
    for meta in metas:
        if len(kept) >= limit:
            break
        description = (meta.get('description') or '').replace('\n', ' ')[:SKILL_DESC_MAX]
        line = f'- {meta.get("slug", "")} ({meta.get("name", "")}): {description}'
        cost = len(line) + 1
        # The first entry is always kept, however small the budget. An empty list would make
        # Naota claim it has no skills, which is false and sends it off re-creating one.
        if kept and used + cost > budget:
            break
        kept.append(meta)
        used += cost
    return kept, len(metas) - len(kept)


def list_enabled_meta(root, lang: str = '') -> list:
    """Enabled skills only: what goes into the system prompt router and the naota_use_skill tool."""
    frozen = _task_metadata(root, lang)
    if frozen is not None:
        return frozen
    return [meta for meta in list_skills(root, lang) if meta.get('enabled')]


def _inside_path(skill_file: Path, brain: Path):
    """POSIX path of the resolved file relative to the brain, or None if it lies outside."""
    relative = None
    with suppress(OSError, ValueError):
        relative = skill_file.resolve().relative_to(brain.resolve()).as_posix()
    return relative


def list_skill_manifests(root, lang: str = '') -> list:
    """Manifests of enabled skills, built from the frontmatter and relative path only."""
    brain = Path(root)
    manifests = []
    seen = set()
    for _base_rel, base in _bases(brain):
        # A switched-off canonical skill also hides an enabled copy in a legacy folder.
        with suppress(OSError):
            seen.update(folder.name for folder in _disabled_dirs(base))
        for folder in _iter_skill_dirs(base):
            if folder.name in seen:
                continue
            seen.add(folder.name)
            skill_file = folder / _SKILL_FILE
            meta, header_hash = read_frontmatter_only(skill_file)
            relative = _inside_path(skill_file, brain)
            if relative is None:
                continue
            description = theo_ngon_ngu(meta, 'description', lang)
            manifests.append(
                {
                    'slug': folder.name,
                    'name': theo_ngon_ngu(meta, 'name', lang) or folder.name,
                    'description': description[:SKILL_DESC_MAX],
                    'group': str(meta.get('group') or _DEFAULT_GROUP),
                    'relative_path': relative,
                    'frontmatter_hash': header_hash,
                }
            )
    manifests.sort(key=lambda manifest: manifest['slug'])
    return manifests


def skill_manifest_signature(brain_root) -> tuple:
    """A stat-only fingerprint of every skill file, so phase 8 can skip re-parsing YAML headers on
    turns where nothing changed."""
    brain = Path(brain_root)
    entries = []
    for _base_rel, base in _bases(brain):
        folders = list(_iter_skill_dirs(base))
        with suppress(OSError):
            folders.extend(_disabled_dirs(base))
        for folder in folders:
            skill_file = folder / _SKILL_FILE
            with suppress(OSError, ValueError):
                info = skill_file.stat()
                relative = skill_file.resolve().relative_to(brain.resolve()).as_posix()
                entries.append((relative, info.st_mtime_ns, info.st_size))
    return tuple(sorted(entries))


def enabled_slugs(brain_root) -> list:
    """Slugs of the enabled skills, in list order."""
    return [meta['slug'] for meta in list_enabled_meta(brain_root)]
