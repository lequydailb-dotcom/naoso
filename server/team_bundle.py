"""Pack a whole team into one shareable file, and read such a file back in another brain.

People pass on a TEAM, not one partner at a time (the idea comes from OpenMausBot's "Share team").
The file is a normal `naota-bundle` zip from share_bundle.py, with the members' partner files and
skills inside, plus one extra entry named `naota-team.json`:

    {"format": "naota-team", "version": 1, "name", "description", "tags", "leader",
     "members": [slugs], "instructions": [the team's pinned messages as plain text]}

An older Naota skips that entry and just imports the partners, so the file still works there.

Never shared: chat history, keys or passwords, model choices, Auto switches, memory. Anything that
looks like a secret (API keys, bearer tokens, JWTs, bot tokens, `password: ...` lines) is masked
before writing, and partner files lose their model fields and Auto switch so the receiver sets
those for their own machine."""

from __future__ import annotations

import io
import json
import re
import zipfile

import fastyaml

TEAM_ENTRY = 'naota-team.json'
MAX_INSTRUCTIONS = 20
INSTRUCTION_CHARS = 1500
# Frontmatter keys tied to the sender's setup or to switching work on; stripped before sharing.
DROP_KEYS = (
    'model',
    'model_provider',
    'reasoning',
    'effort',
    'auto',
    'auto_enabled',
    'auto_max_per_day',
    'pinned',
    'avatar_image',
    'workspace',
)

_MAX_MEMBERS = 30
_NAME_CHARS = 120

_KEY_PREFIXES = '|'.join(
    (
        '(?:sk|gsk|rk|xai)[_-]',
        'xox[baprs]-',
        'gh[pousr]_',
        'github_pat_',
        'hf_',
        'tvly-',
        'AKIA[0-9A-Z]{16}',
        'AIza[0-9A-Za-z_-]{30,}',
        r'ya29\.',
    )
)
_JWT_PART = '[A-Za-z0-9_-]{8,}'
_URL_SECRET_PARAMS = 'token|access_token|api_?key|key|secret|signature|sig|auth'
_LABELLED_SECRETS = r'mật\s*khẩu|password|passwd|api[_\s-]?key|secret|token'

# (pattern, replacement), applied in this order.
_MASKS = (
    (re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}'), 'Bearer [REDACTED]'),
    (re.compile(rf'\b(?:{_KEY_PREFIXES})[A-Za-z0-9_-]*'), '[REDACTED_KEY]'),
    (re.compile(rf'\beyJ{_JWT_PART}\.{_JWT_PART}\.{_JWT_PART}\b'), '[REDACTED_JWT]'),
    (re.compile(r'\b\d{8,}:[-A-Za-z0-9_]{30,}\b'), '[REDACTED_BOT_TOKEN]'),
    (
        re.compile(rf'(?i)([?&](?:{_URL_SECRET_PARAMS})=)' + r"""[^&\s"']{8,}"""),
        r'\1[REDACTED]',
    ),
    (re.compile(rf'(?i)((?:{_LABELLED_SECRETS})\s*[:=]\s*)\S{{6,}}'), r'\1[REDACTED]'),
)


def scrub(text: str) -> str:
    """Mask every secret-looking token in the text."""
    masked = str(text or '')
    for pattern, replacement in _MASKS:
        masked = pattern.sub(replacement, masked)
    return masked


def _yaml_text(meta: dict) -> str:
    from yaml import safe_dump

    return safe_dump(meta, sort_keys=False, allow_unicode=True)


def _parsed_frontmatter(header: str) -> dict | None:
    """The frontmatter as a dict (empty when blank); None when it is broken or not a mapping."""
    try:
        loaded = fastyaml.safe_load(header) or {}
    except Exception:
        loaded = None
    return loaded if isinstance(loaded, dict) else None


def clean_partner_file(text: str) -> str:
    """Partner file minus the machine-specific frontmatter keys, with secrets masked throughout."""
    split = fastyaml.split_frontmatter(text or '')
    meta = _parsed_frontmatter(split[0]) if split else None
    cleaned = text
    if meta is not None:
        for key in DROP_KEYS:
            meta.pop(key, None)
        header = _yaml_text(meta).strip()
        body = split[1].lstrip('\n')
        cleaned = f'---\n{header}\n---\n{body}'
    return scrub(cleaned)


def _texts(values) -> list:
    return [str(value) for value in values]


def team_manifest(team: dict, members: list[str], leader: str, instructions: list[str]) -> dict:
    """The `naota-team.json` content, with every free text field masked and trimmed."""
    kept_notes = [note for note in instructions if str(note or '').strip()]
    return dict(
        format='naota-team',
        version=1,
        name=scrub(str(team.get('name') or ''))[:_NAME_CHARS],
        description=scrub(str(team.get('description') or ''))[:2000],
        tags=[tag[:40] for tag in _texts(team.get('tags') or [])][:10],
        leader=leader if leader in members else '',
        members=list(dict.fromkeys(members)),
        instructions=[
            scrub(str(note))[:INSTRUCTION_CHARS] for note in kept_notes[:MAX_INSTRUCTIONS]
        ],
    )


def _cleaned_entry(name: str, data: bytes) -> bytes:
    """Partner files lose machine keys and secrets, skill files lose secrets, the rest is as is."""
    if not name.endswith('.md'):
        return data
    if name.startswith('agents/'):
        cleaner = clean_partner_file
    elif name.startswith('skills/'):
        cleaner = scrub
    else:
        return data
    return cleaner(data.decode('utf-8', 'replace')).encode('utf-8')


def add_team_entry(zip_bytes: bytes, manifest: dict) -> bytes:
    """Copy the bundle zip with each partner and skill file cleaned, then add the team entry."""
    source = zipfile.ZipFile(io.BytesIO(zip_bytes))
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, 'w', zipfile.ZIP_DEFLATED) as target:
        for entry in source.infolist():
            name = entry.filename
            target.writestr(name, _cleaned_entry(name, source.read(name)))
        target.writestr(TEAM_ENTRY, json.dumps(manifest, ensure_ascii=False, indent=1))
    return packed.getvalue()


def _is_team_manifest(manifest) -> bool:
    return (
        isinstance(manifest, dict)
        and manifest.get('format') == 'naota-team'
        and isinstance(manifest.get('members'), list)
    )


def read_team_entry(data: bytes) -> dict | None:
    """The team manifest inside the file; None for a plain bundle or anything that is not a zip."""
    try:
        payload = zipfile.ZipFile(io.BytesIO(data)).read(TEAM_ENTRY)
        manifest = json.loads(payload.decode('utf-8'))
    except (zipfile.BadZipFile, KeyError, OSError, ValueError):
        manifest = None
    if not _is_team_manifest(manifest):
        return None
    slugs = [slug for slug in manifest['members'] if str(slug or '').strip()]
    notes = _texts(manifest.get('instructions') or [])
    manifest['members'] = _texts(slugs)[:_MAX_MEMBERS]
    manifest['instructions'] = [note[:INSTRUCTION_CHARS] for note in notes][:MAX_INSTRUCTIONS]
    manifest['name'] = str(manifest.get('name') or 'Team')[:_NAME_CHARS]
    return manifest


def _skill_folders(names: list[str]) -> list[str]:
    folders = set()
    for name in names:
        parts = name.split('/')
        if parts[0] == 'skills' and len(parts) >= 3:
            folders.add(parts[1])
    return sorted(folders)


def preview(data: bytes) -> dict:
    """Summary of the file for the review screen shown before it is added."""
    manifest = read_team_entry(data)
    if manifest is None:
        return {'ok': False}
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        archive = None
    names = archive.namelist() if archive is not None else []
    return dict(
        ok=True,
        name=manifest['name'],
        description=manifest.get('description', ''),
        members=manifest['members'],
        leader=manifest.get('leader', ''),
        skills=_skill_folders(names),
        instructions=len(manifest['instructions']),
    )


def resolve_members(
    manifest: dict, imported: list[str], skipped: list[str], existing: set
) -> tuple[list[str], list[str]]:
    """Split the manifest's members into (present, missing) for the new team.

    Present means the partner is in the brain now: imported in this run, skipped because that slug
    already existed, or listed in `existing`."""
    present = set(existing)
    for key in [*imported, *skipped]:
        kind, colon, slug = key.partition(':')
        if kind == 'agent' and colon:
            present.add(slug)
    found, absent = [], []
    for slug in manifest['members']:
        (found if slug in present else absent).append(slug)
    return found, absent
