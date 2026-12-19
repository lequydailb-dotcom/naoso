"""Structural checks for a proposed edit to a skill body, done on raw bytes.

Passing these checks says nothing about whether the edit is any good. Nothing here touches files,
permissions, engines or sources: the owner staging service has to settle provenance and authority
and screen sensitive content on its own.
"""

from __future__ import annotations

import hashlib
import re

import fastyaml
import yaml

import improvement_cases as IC
import improvement_store as IM
from improvement_blobs import MAX_ASSET_BYTES

_FIELDS = {
    'version',
    'target_id',
    'base_revision_id',
    'before_hash',
    'operation',
    'start',
    'end',
    'replacement',
    'hypothesis',
    'failure_signature',
    'expected_behavior',
    'possible_regressions',
    'evidence_refs',
    'angle',
}

_FRONTMATTER_LIMIT = 16384
_BOM = b'\xef\xbb\xbf'
_FENCE_OPEN = re.compile(rb'---[ \t]*\r?\n')
_FENCE_CLOSE = re.compile(rb'---[ \t]*(?:\r?\n|$)')

_PATH_CHAR = r'[^\s`<>\"\'()\[\]{}]'
_REFERENCE_FORMS = (
    # absolute Windows path
    r'[A-Za-z]:[\\/]' + _PATH_CHAR + '+',
    # skill-relative folders such as scripts/run.py or ../.claude/skills/x
    r'(?:\.{1,2}[\\/])*(?:\.claude[\\/]|\.agents[\\/])?'
    r'(?:skills|agents|scripts|helpers|references|assets)[\\/]' + _PATH_CHAR + '+',
    # any file name with an executable or script extension
    r'(?:[\w.-]+/)*[\w.-]+\.(?:py|sh|ps1|exe|bat|cmd|js|mjs|cjs)\b',
)
_REFERENCE_PATTERN = re.compile(r'(?<![\w])(?:' + '|'.join(_REFERENCE_FORMS) + ')', re.I)

_YAML_INDIRECTION = (yaml.tokens.AliasToken, yaml.tokens.AnchorToken, yaml.tokens.TagToken)
_YAML_STR_TAG = 'tag:yaml.org,2002:str'
_ROUTING_FIELDS = ('body_start', 'prefix_hash', 'frontmatter_hash', 'implicit_description')
_EVIDENCE_KINDS = ('owner_request', 'tuning_trial')


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _decoded_skill(data):
    """Validate raw skill bytes (size, no NUL, strict UTF-8) and return the text."""
    if type(data) is not bytes or len(data) > MAX_ASSET_BYTES or b'\x00' in data:
        raise ValueError('invalid_skill_bytes')
    try:
        return data.decode('utf-8', errors='strict')
    except UnicodeError as error:
        raise ValueError('invalid_skill_utf8') from error


def _plain_mapping_keys(text):
    """Keys of a top-level YAML mapping, refusing anything parsers could read differently.

    Aliases, anchors, tags, non-string keys and repeated keys all count as ambiguous. Returns None
    for an empty document.
    """
    for token in yaml.scan(text, Loader=yaml.SafeLoader):
        if isinstance(token, _YAML_INDIRECTION):
            raise ValueError('ambiguous_skill_layout')
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    if root is None:
        return None
    if not isinstance(root, yaml.nodes.MappingNode):
        raise ValueError('ambiguous_skill_layout')
    keys = []
    for key_node, _value in root.value:
        if not isinstance(key_node, yaml.nodes.ScalarNode) or key_node.tag != _YAML_STR_TAG:
            raise ValueError('ambiguous_skill_layout')
        keys.append(key_node.value)
    if len(set(keys)) != len(keys):
        raise ValueError('ambiguous_skill_layout')
    return keys


def _frontmatter_values(header):
    if len(header) > _FRONTMATTER_LIMIT:
        raise ValueError('skill_frontmatter_too_large')
    try:
        text = header.decode('utf-8', errors='strict')
        if _plain_mapping_keys(text) is None:
            return {}
        return fastyaml.safe_load(text) or {}
    except (yaml.YAMLError, UnicodeError, RecursionError) as error:
        raise ValueError('ambiguous_skill_layout') from error


def _first_line(body):
    """First non-blank line as ordinary discovery sees it (text-mode newlines, stripped).

    Only used for comparison; the file bytes themselves are never normalised.
    """
    text = body.decode('utf-8', errors='strict')
    text = text.replace('\r\n', '\n').replace('\r', '\n').strip()
    if not text:
        return ''
    return text.split('\n', 1)[0]


def _closing_fence(base, opening):
    """(header bytes, offset just past the closing fence) for a frontmatter block."""
    header_start = opening.end()
    cursor = header_start
    for line in base[header_start:].splitlines(keepends=True):
        if line.startswith(b'---'):
            if _FENCE_CLOSE.fullmatch(line) is None:
                raise ValueError('ambiguous_skill_layout')
            return base[header_start:cursor], cursor + len(line)
        cursor += len(line)
        if cursor - header_start > _FRONTMATTER_LIMIT:
            raise ValueError('skill_frontmatter_too_large')
    raise ValueError('ambiguous_skill_layout')


def _routing_line_end(base, body_start):
    """Offset after the first non-blank line of the body, which stays frozen."""
    body_text = base[body_start:].decode('utf-8')
    leading = body_text[: len(body_text) - len(body_text.lstrip())]
    line_start = body_start + len(leading.encode('utf-8'))
    newline = base.find(b'\n', line_start)
    return len(base) if newline < 0 else newline + 1


def body_layout(base: bytes) -> dict:
    """Locate the frozen prefix and the editable part of a skill file without rebuilding YAML.

    Plain text after a BOM is kept as it is. A BOM followed by a YAML header is refused because
    current discovery does not recognise that header, so the layout would be ambiguous.
    """
    _decoded_skill(base)
    has_bom = base.startswith(_BOM)
    if has_bom and base[len(_BOM) :].startswith(b'---'):
        raise ValueError('ambiguous_skill_layout')
    body_start = len(_BOM) if has_bom else 0
    header = b''
    metadata = {}
    opening = _FENCE_OPEN.match(base)
    if opening is not None:
        header, body_start = _closing_fence(base, opening)
        metadata = _frontmatter_values(header)
    elif base in (b'---', b'---\r'):
        raise ValueError('ambiguous_skill_layout')
    declared = metadata.get('description')
    has_declared = isinstance(declared, str) and bool(declared.strip())
    # Without a description, discovery routes on the first line, so that line is frozen too.
    implicit = None if has_declared else _first_line(base[body_start:])
    editable_start = body_start if implicit is None else _routing_line_end(base, body_start)
    return {
        'body_start': body_start,
        'editable_start': editable_start,
        'prefix_hash': _sha256(base[:body_start]),
        'frontmatter_hash': _sha256(header),
        'implicit_description': implicit,
    }


def _boundary(base, offset):
    """An offset must be an int inside `base` that does not split a UTF-8 sequence."""
    if type(offset) is not int or offset < 0 or offset > len(base):
        raise ValueError('invalid_candidate_region')
    try:
        for piece in (base[:offset], base[offset:]):
            piece.decode('utf-8', errors='strict')
    except UnicodeError as error:
        raise ValueError('invalid_candidate_region') from error


def reference_inventory(raw):
    """Paths and script names the text appears to mention: a lexical guess, not a dependency proof."""
    text = _decoded_skill(raw)
    found = {hit.group(0).rstrip('.,;:') for hit in _REFERENCE_PATTERN.finditer(text)}
    return sorted(found)


def _is_id(value):
    return type(value) is str and IC._ID.fullmatch(value) is not None


def _check_header_fields(patch, base):
    supported = (
        type(patch['version']) is int
        and patch['version'] == 1
        and patch['operation'] == 'replace_body_region'
        and patch['angle'] in ('execution', 'domain_process')
    )
    if not supported:
        raise ValueError('unsupported_candidate_patch')
    if not (_is_id(patch['target_id']) and _is_id(patch['base_revision_id'])):
        raise ValueError('invalid_candidate_identifier')
    IC._digest(patch['before_hash'])
    if patch['before_hash'] != _sha256(base):
        raise ValueError('candidate_base_changed')


def _encoded_replacement(patch, base, start, end):
    text = patch['replacement']
    if type(text) is not str or '\x00' in text:
        raise ValueError('invalid_candidate_replacement')
    try:
        data = text.encode('utf-8', errors='strict')
    except UnicodeError as error:
        raise ValueError('invalid_candidate_utf8') from error
    resulting_size = len(base) - (end - start) + len(data)
    if len(data) > MAX_ASSET_BYTES or resulting_size > MAX_ASSET_BYTES:
        raise ValueError('candidate_too_large')
    return data


def _check_rationale(patch):
    for field in ('hypothesis', 'failure_signature', 'expected_behavior'):
        IC._text(patch[field], 4000)
    regressions = patch['possible_regressions']
    if type(regressions) is not list or not 1 <= len(regressions) <= 16:
        raise ValueError('invalid_candidate_regressions')
    for item in regressions:
        IC._text(item, 2000)
    evidence = patch['evidence_refs']
    if type(evidence) is not list or len(evidence) > 32:
        raise ValueError('invalid_candidate_evidence')
    for entry in evidence:
        IC._fields(entry, {'kind', 'id'})
        if entry['kind'] not in _EVIDENCE_KINDS or not _is_id(entry['id']):
            raise ValueError('invalid_candidate_evidence')


def _check_owner_region(region, base, before_hash, editable_start, start, end):
    IC._fields(region, {'start', 'end', 'before_hash'})
    _boundary(base, region['start'])
    _boundary(base, region['end'])
    inside = (
        region['before_hash'] == before_hash
        and region['start'] >= editable_start
        and region['start'] <= start <= end <= region['end']
    )
    if not inside:
        raise ValueError('candidate_outside_owner_region')


def validate_body_patch(base: bytes, patch: dict, region: dict | None) -> dict:
    layout = body_layout(base)
    IC._fields(patch, _FIELDS)
    _check_header_fields(patch, base)
    start = patch['start']
    end = patch['end']
    _boundary(base, start)
    _boundary(base, end)
    if end < start or start < layout['editable_start']:
        raise ValueError('candidate_protected_region')
    replacement = _encoded_replacement(patch, base, start, end)
    _check_rationale(patch)
    if region is not None:
        _check_owner_region(
            region, base, patch['before_hash'], layout['editable_start'], start, end
        )
    content = b''.join((base[:start], replacement, base[end:]))
    edited = body_layout(content)
    if any(edited[field] != layout[field] for field in _ROUTING_FIELDS):
        raise ValueError('candidate_routing_changed')
    inventory = reference_inventory(base)
    if inventory != reference_inventory(content):
        raise ValueError('candidate_dependency_changed')
    return {
        'content': content,
        'content_hash': _sha256(content),
        'byte_size': len(content),
        'patch_hash': IM._hash(patch),
        'keep_base': content == base,
        'edit_status': 'awaiting_exact_diff' if region is None else 'within_owner_region',
        'semantic_status': 'unreviewed',
        'reference_inventory': inventory,
        'dependency_status': 'unresolved',
        'body_start': layout['body_start'],
        'prefix_hash': layout['prefix_hash'],
        'frontmatter_hash': layout['frontmatter_hash'],
    }
