"""Export and import Naota capabilities (agent / skill / workflow) as a .zip bundle, so they can
be SHARED between brains and between people.

A "naota-bundle" is one .zip file:
  naota-bundle.json          manifest (kind, primary, items, app_version)
  agents/<slug>.md           an agent (one file)
  workflows/<slug>.md        a workflow (one file)
  skills/<slug>/...          a skill (the whole folder: SKILL.md plus its assets)

Dependencies travel WITH the bundle so the receiver can run it straight away:
  workflow -> the agents it names (step.agent and verify_agent) -> those agents' skills
  agent    -> the agent's skills
SYSTEM skills (naota-builder, ingest, query, lint...) are never packed: every app already has them.

Import reads a .zip bundle (or a single .md for an agent or workflow) and writes into the right
brain folder. Safety rails:
  - no zip-slip / path traversal: only agents/, workflows/ and skills/ are accepted, and any
    '..' or absolute path is refused;
  - limits on the file count, the total extracted size and each file's size (zip bombs);
  - an existing slug is SKIPPED unless overwrite=True (slugs are kept as they are, so a
    workflow's references to its agents never break).

This module only touches files inside the folders it is given; it never imports main or mcp
(that would make an import cycle).
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import unicodedata
import zipfile
from pathlib import Path

import fastyaml
import localefmt  # timestamps in the configured time zone, not a hard-coded UTC+7

_MAX_FILES = 300
_MAX_TOTAL = 20 << 20  # 20 MB extracted in total
_MAX_ONE = 5 << 20  # 5 MB per file
_ALLOWED_TOP = ('agents/', 'workflows/', 'skills/')
_MANIFEST = 'naota-bundle.json'
_SKILL_FILE = 'SKILL.md'
_MAC_JUNK_DIR = '__MACOSX/'
_RESERVED_AGENT = 'naota-core'
_NOTHING = (None, None)  # build_bundle's answer when there is nothing to pack


def _load_meta(frontmatter: str) -> dict:
    """The frontmatter as a dict; {} when it does not parse or is not a mapping."""
    loaded = {}
    with contextlib.suppress(Exception):
        loaded = fastyaml.safe_load(frontmatter) or {}
    return loaded if isinstance(loaded, dict) else {}


def _parse(text: str):
    """(meta dict, body) of a .md file with YAML frontmatter."""
    split = fastyaml.split_frontmatter(text)
    if split:
        return _load_meta(split[0]), split[1]
    return {}, text or ''


def slugify(name: str) -> str:
    """ASCII slug without diacritics (the same way main.py makes slugs).

    Unicode cannot split "đ" into a letter plus a mark (it is a letter of its own, not d plus a
    mark), so it is replaced by hand BEFORE the ASCII filter; without that "Chốt đơn" becomes
    `chot-on`, unlike `_ascii_slug` in main.py, which already turns đ into d."""
    plain = str(name or '').replace('đ', 'd').replace('Đ', 'D')
    ascii_only = unicodedata.normalize('NFKD', plain).encode('ascii', 'ignore').decode()
    return re.sub(r'[^a-zA-Z0-9]+', '-', ascii_only).strip('-').lower()


def _safe_name(label: str) -> str:
    cleaned = re.sub(r'[^A-Za-z0-9._-]+', '-', str(label or 'bundle')).strip('-')
    return cleaned or 'bundle'


def _valid_slug(slug: str) -> bool:
    text = slug or ''
    return bool(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', text)) and '..' not in text


def _valid_file_slug(slug: str) -> bool:
    """Agents and workflows are one flat .md file whose name may carry diacritics ("mây-work").
    See skill_router."""
    from skill_router import valid_file_slug

    return valid_file_slug(slug)


def _read_text(path: Path) -> str:
    return path.read_text(encoding='utf-8', errors='replace')


# ----- export -----


class _Packer:
    """Collects the files and manifest items of one bundle, following dependencies."""

    def __init__(self, agents_dir, workflows_dir, skills_root, include_deps, system_slugs):
        self.agents_dir = Path(agents_dir)
        self.workflows_dir = Path(workflows_dir)
        self.skills_root = Path(skills_root)
        self.include_deps = include_deps
        self.system_slugs = system_slugs
        self.files: dict[str, bytes] = {}
        self.items: list[dict] = []
        self.seen = {'agent': set(), 'skill': set(), 'workflow': set()}

    def skill(self, wanted):
        slug = str(wanted or '')
        if not _valid_slug(slug) or slug in self.seen['skill'] or slug in self.system_slugs:
            return
        folder = self.skills_root / slug
        skill_md = folder / _SKILL_FILE
        if not skill_md.is_file():
            return
        self.seen['skill'].add(slug)
        for path in sorted(folder.rglob('*')):
            if path.is_file():
                inside = path.relative_to(self.skills_root).as_posix()  # <slug>/...
                self.files[f'skills/{inside}'] = path.read_bytes()
        meta, _body = _parse(_read_text(skill_md))
        self.items.append({'type': 'skill', 'slug': slug, 'name': meta.get('name', slug)})

    def _single_file(self, kind, folder, top, wanted):
        """Pack one flat .md (agent or workflow); its frontmatter, or None when skipped."""
        slug = str(wanted or '')
        if not _valid_file_slug(slug) or slug in self.seen[kind]:
            return None
        path = folder / f'{slug}.md'
        if not path.is_file():
            return None
        self.seen[kind].add(slug)
        text = _read_text(path)
        self.files[f'{top}{slug}.md'] = text.encode('utf-8')
        meta, _body = _parse(text)
        self.items.append({'type': kind, 'slug': slug, 'name': meta.get('name', slug)})
        return meta

    def agent(self, wanted):
        meta = self._single_file('agent', self.agents_dir, 'agents/', wanted)
        if meta is not None and self.include_deps:
            for skill_slug in meta.get('skills') or []:
                self.skill(skill_slug)

    def workflow(self, wanted):
        meta = self._single_file('workflow', self.workflows_dir, 'workflows/', wanted)
        if meta is None or not self.include_deps:
            return
        for step in meta.get('steps') or []:
            if isinstance(step, dict):
                self.agent(step.get('agent'))
                self.agent(step.get('verify_agent'))


def _requested_slugs(slug) -> list[str]:
    """`slug` as a list: one string, or a list/tuple of them, blanks dropped."""
    raw = [slug] if isinstance(slug, str) else list(slug or [])
    return [str(one) for one in raw if str(one or '').strip()]


def _zip_bytes(manifest: dict, files: dict) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(_MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=1))
        for arcname, content in files.items():
            archive.writestr(arcname, content)
    return buffer.getvalue()


def build_bundle(
    kind,
    slug,
    *,
    agents_dir,
    workflows_dir,
    skills_root,
    include_deps=True,
    system_slugs=frozenset(),
    app_version='',
):
    """(zip_bytes, filename) for ONE or SEVERAL capabilities of one kind, with dependencies.

    `slug` is a str (one capability, as before) or a list/tuple (multiple choice: the Studio
    page's select all / download selected). Several still make ONE naota-bundle: manifest.items
    has been a list from the start, so the IMPORT side needs nothing new - a bundle of 5
    workflows imports exactly like one workflow with 4 dependencies. (None, None) when there is
    nothing to pack.
    """
    slugs = _requested_slugs(slug)
    if not slugs:
        return _NOTHING
    packer = _Packer(agents_dir, workflows_dir, skills_root, include_deps, system_slugs)
    pack_one = {'agent': packer.agent, 'skill': packer.skill, 'workflow': packer.workflow}.get(
        kind, lambda _slug: None
    )
    for one in slugs:
        pack_one(one)
    if not packer.files:
        return _NOTHING

    # primary = the FIRST one found. The v1 manifest shape is kept so a multi-choice bundle
    # opens in every older Naota (import reads only items and files, never primary).
    chosen = [item for item in packer.items if item['type'] == kind and item['slug'] in slugs]
    primary = chosen[0] if chosen else {}
    manifest = dict(
        format='naota-bundle',
        version=1,
        kind=kind,
        primary={
            'type': kind,
            'slug': primary.get('slug', slugs[0]),
            'name': primary.get('name', slugs[0]),
        },
        items=packer.items,
        app_version=app_version,
        created=localefmt.now().isoformat(timespec='seconds'),
    )
    content = _zip_bytes(manifest, packer.files)
    if len(chosen) <= 1:
        filename = f'{_safe_name(primary.get("name") or slugs[0])}.naota.zip'
    else:
        filename = f'naota-{kind}-x{len(chosen)}.naota.zip'
    return content, filename


# ----- import -----


def _flat_md_slug(rel):
    """Slug of `rel` when it is a plain `<slug>.md` with a valid file slug, else None."""
    stem = rel[:-3]
    flat_md = '/' not in rel and rel.endswith('.md') and _valid_file_slug(stem)
    return stem if flat_md else None


def _dst_for(arc, agents_dir, workflows_dir, skills_root):
    """(target_path, type, slug) for one valid arcname; None when it is skipped or invalid."""
    top = next((prefix for prefix in _ALLOWED_TOP if arc.startswith(prefix)), None)
    rel = arc.removeprefix(top) if top else ''
    if rel == '' or rel.endswith('/'):
        return None
    flat = {'agents/': (agents_dir, 'agent'), 'workflows/': (workflows_dir, 'workflow')}
    if top in flat:
        folder, kind = flat[top]
        slug = _flat_md_slug(rel)
        return None if slug is None else (Path(folder) / rel, kind, slug)
    # Everything else lives under skills/<slug>/.
    slug, _sep, _rest = rel.partition('/')
    return (Path(skills_root) / rel, 'skill', slug) if _valid_slug(slug) else None


def _utf8(data: bytes) -> str | None:
    with contextlib.suppress(Exception):
        return data.decode('utf-8')
    return None


def _skill_meta(archive, arc) -> dict:
    """Frontmatter of the SKILL.md at `arc`; {} when it cannot be read."""
    with contextlib.suppress(Exception):
        return _parse(archive.read(arc).decode('utf-8', 'replace'))[0]
    return {}


class _Importer:
    """One import run: the folders, the overwrite choice and what happened so far."""

    def __init__(self, agents_dir, workflows_dir, skills_root, overwrite):
        self.agents_dir = agents_dir
        self.workflows_dir = workflows_dir
        self.skills_root = skills_root
        self.overwrite = overwrite
        self.errors: list[str] = []
        self.imported: set[str] = set()
        self.skipped: set[str] = set()

    def result(self) -> dict:
        only_skipped = self.skipped - self.imported
        return dict(
            imported=sorted(self.imported), skipped=sorted(only_skipped), errors=self.errors
        )

    def fail(self, vi: str, en: str) -> None:
        self.errors.append(localefmt.chu(vi, en))

    def write(self, target: Path, blob: bytes, kind, slug, arc=None):
        key = f'{kind}:{slug}'
        # Naota Core is the platform's system assistant: its slug is reserved, and a bundled
        # `agents/naota-core.md` would only shadow it.
        if kind == 'agent' and str(slug).lower() == _RESERVED_AGENT:
            self.skipped.add(key)
            return
        try:
            if target.exists() and not self.overwrite:
                self.skipped.add(key)
                return
            target.parent.mkdir(parents=True, exist_ok=True)
            staging = target.with_suffix(target.suffix + '.tmp')
            staging.write_bytes(blob)
            staging.replace(target)
            self.imported.add(key)
        except Exception as error:
            self.errors.append(f'{arc or key}: {type(error).__name__}: {error}')

    def skill_exists(self, slug) -> bool:
        """The skill folder is already there and must not be overwritten."""
        return (Path(self.skills_root) / slug).exists() and not self.overwrite

    # ----- a single .md file -----

    def single_md(self, data: bytes, name: str):
        text = _utf8(data)
        if text is None:
            self.fail(
                'File không đọc được (cần .zip hoặc .md UTF-8).',
                'The file cannot be read (needs a .zip or a UTF-8 .md).',
            )
            return
        meta, _body = _parse(text)
        kind = str(meta.get('type') or '').lower()
        if kind in ('agent', 'workflow'):
            wanted = meta.get('slug') or meta.get('name') or Path(name).stem
            slug = slugify(wanted)
            if _valid_file_slug(slug):
                folder = self.agents_dir if kind == 'agent' else self.workflows_dir
                self.write(Path(folder) / f'{slug}.md', data, kind, slug)
            else:
                self.fail(
                    'Không xác định được slug hợp lệ từ file.',
                    'Could not work out a valid slug from the file.',
                )
            return
        looks_like_skill = name.endswith('skill.md') or 'group' in meta or 'description' in meta
        if not (meta.get('name') and looks_like_skill):
            self.fail(
                'File .md không rõ là agent/skill/workflow. Skill nên nhập bằng gói .zip / .skill.',
                'The .md file is not clearly an agent/skill/workflow. Import skills as a .zip / '
                '.skill bundle.',
            )
            return
        # A lone SKILL.md (an unpacked Claude skill) -> skills/<slug>/SKILL.md
        slug = slugify(meta['name'])
        if _valid_slug(slug):
            self.write(Path(self.skills_root) / slug / _SKILL_FILE, data, 'skill', slug)
            return
        self.fail(
            'Không xác định được tên skill hợp lệ từ file SKILL.md.',
            'Could not work out a valid skill name from SKILL.md.',
        )

    # ----- a .zip file -----

    def refused(self, arc, info) -> bool:
        """Shared rail for every member: its size and path traversal. Records why it was refused."""
        if info.file_size > _MAX_ONE:
            self.errors.append(
                f'{arc}: ' + localefmt.chu('file quá lớn (>5MB).', 'file too large (>5MB).')
            )
            return True
        unsafe = arc.startswith('/') or '..' in arc.split('/') or ':' in arc
        if unsafe:
            self.errors.append(
                f'{arc}: ' + localefmt.chu('đường dẫn không hợp lệ.', 'invalid path.')
            )
        return unsafe

    def naota_bundle(self, archive, members):
        existing_skills = set()  # skill slugs already present (the whole folder is skipped)
        for info in members:
            arc = info.filename.replace('\\', '/')
            if arc == _MANIFEST or self.refused(arc, info):
                continue
            destination = _dst_for(arc, self.agents_dir, self.workflows_dir, self.skills_root)
            if not destination:
                continue  # a file outside agents/workflows/skills is ignored quietly
            target, kind, slug = destination
            if kind == 'skill':
                if slug in existing_skills:
                    self.skipped.add(f'skill:{slug}')
                    continue
                if self.skill_exists(slug):
                    existing_skills.add(slug)
                    self.skipped.add(f'skill:{slug}')
                    continue
            self.write(target, archive.read(info), kind, slug, arc=arc)

    def one_skill(self, archive, members, skill_md_arc):
        """Import the skill whose SKILL.md is `skill_md_arc`, with everything beside and below it."""
        prefix = skill_md_arc[: -len(_SKILL_FILE)]  # "" (the root) or ".../folder/"
        skill_meta = _skill_meta(archive, skill_md_arc)
        folder_name = prefix.rstrip('/').rsplit('/', 1)[-1]
        slug = slugify(skill_meta.get('name') or '') or slugify(folder_name)
        if not _valid_slug(slug):
            self.fail(
                "Không xác định được tên skill hợp lệ từ gói (thiếu 'name' trong SKILL.md).",
                "Could not work out a valid skill name from the bundle (no 'name' in SKILL.md).",
            )
            return
        if self.skill_exists(slug):
            self.skipped.add(f'skill:{slug}')
            return
        for info in members:
            arc = info.filename.replace('\\', '/')
            if not arc.startswith(prefix) or self.refused(arc, info):
                continue
            rel = arc.removeprefix(prefix)
            leaf = rel.rsplit('/', 1)[-1]
            if not rel or _MAC_JUNK_DIR in arc or leaf in ('.DS_Store',):
                continue  # junk left by the Mac archiver
            self.write(
                Path(self.skills_root) / slug / rel, archive.read(info), 'skill', slug, arc=arc
            )

    def claude_skills(self, archive, members, arcs):
        """A CLAUDE-style skill bundle (.skill / .zip): SKILL.md at the root or in a subfolder.

        One bundle may hold SEVERAL sibling skill folders (another tool's whole skills folder
        zipped up, or a multi-choice bundle the user unzipped and zipped again); earlier only the
        first skill was imported and the rest were lost without a word."""
        skill_mds = sorted(
            (
                arc
                for arc in arcs
                if arc.rsplit('/', 1)[-1] == _SKILL_FILE and _MAC_JUNK_DIR not in arc
            ),
            key=lambda arc: (arc.count('/'), arc),
        )
        if not skill_mds:
            self.fail(
                'Gói .zip không phải naota-bundle và không có SKILL.md - không rõ nhập gì.',
                'The .zip is not a naota-bundle and has no SKILL.md - unclear what to import.',
            )
            return
        # A SKILL.md at the very root means the whole bundle is ONE skill. Otherwise every
        # SKILL.md at the shallowest depth is a sibling skill; a deeper SKILL.md belongs to the
        # folder above it.
        depth = skill_mds[0].count('/')
        tops = (
            skill_mds[:1] if depth == 0 else [arc for arc in skill_mds if arc.count('/') == depth]
        )
        for skill_md_arc in tops:
            self.one_skill(archive, members, skill_md_arc)

    def zip_file(self, data: bytes):
        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
        except Exception as error:
            self.fail(f'Không mở được file .zip: {error}', f'Could not open the .zip file: {error}')
            return
        members = [info for info in archive.infolist() if not info.is_dir()]
        if len(members) > _MAX_FILES:
            self.fail(
                f'Gói có quá nhiều file (>{_MAX_FILES}).',
                f'The bundle has too many files (>{_MAX_FILES}).',
            )
            return
        if sum(info.file_size for info in members) > _MAX_TOTAL:
            self.fail(
                'Gói giải nén quá lớn (>20MB).', 'The bundle is too large when extracted (>20MB).'
            )
            return
        arcs = [info.filename.replace('\\', '/') for info in members]
        if _MANIFEST in arcs or any(arc.startswith(_ALLOWED_TOP) for arc in arcs):
            self.naota_bundle(archive, members)
        else:
            self.claude_skills(archive, members, arcs)


def import_bundle(
    data: bytes, filename, *, agents_dir, workflows_dir, skills_root, overwrite=False
):
    """Import one .zip bundle (or a lone .md). Returns {imported, skipped, errors}, each a list
    of 'type:slug'."""
    importer = _Importer(agents_dir, workflows_dir, skills_root, overwrite)
    lowered_name = (filename or '').lower()
    if data[:2] == b'PK' or lowered_name.endswith('.zip'):
        importer.zip_file(data)
    else:
        importer.single_md(data, lowered_name)
    return importer.result()
