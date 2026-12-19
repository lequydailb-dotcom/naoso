"""Evidence of declared references, taken from the real bound context manifest, kept to the host.

This neither parses grants nor proves a full executable or runtime dependency set. Only the
semantic service hands in its verified host binding; JSON arriving over HTTP or from a model is
never accepted as this capture, and no path found while walking widens that grant.
"""

from __future__ import annotations

import re
from contextlib import suppress
from os.path import normcase, normpath
from pathlib import Path
from pathlib import PurePosixPath as _Posix
from urllib import parse as _url

import improvement_store as store
from improvement_cases import output_path
from improvement_skill_patch import reference_inventory

_BARE_LINK = re.compile(r'\]\(([^\s)#]+)(?:#[^\s)]*)?\)')
_FULL_LINK = re.compile(r'!?\[[^\]\r\n]*\]\(([^)\r\n]*)\)')
_SCHEMED = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*://|mailto:|data:)[^\s`<>\"'()\[\]{}]+")
_RUNNABLE = frozenset(('.py', '.sh', '.ps1', '.exe', '.bat', '.cmd', '.js', '.mjs', '.cjs'))
_ROOTED_PREFIXES = ('skills/', 'agents/', '.claude/', '.agents/')
_GRAPH_LIMIT = 1000
# Failures while reading a granted file that mean it is no longer the captured one.
_UNSTABLE = (ValueError, OSError, PermissionError)


def _link_kind(target: str) -> str:
    """'markdown' for a plain local link target, 'unsupported' for URLs and odd spellings."""
    local = (
        re.fullmatch(r'[^\s()<>]+', target) is not None
        and '://' not in target
        and not target.startswith(('mailto:', 'data:'))
    )
    return 'markdown' if local else 'unsupported'


def _declared(raw):
    body = raw.decode('utf-8')
    links = _FULL_LINK.findall(body)
    # Links whose labels are too complex for the full pattern are still picked up by the bare
    # one. Link targets are cut out before plain names are read, because the same spelling can
    # point at a root-relative file in one place and a document-relative one in another.
    rest = _FULL_LINK.sub('', body)
    links += _BARE_LINK.findall(rest)
    rest = _BARE_LINK.sub('', rest)
    found = {(uri, 'unsupported') for uri in _SCHEMED.findall(rest)}
    rest = _SCHEMED.sub('', rest)
    found |= {(name, 'plain') for name in reference_inventory(rest.encode('utf-8'))}
    for link in links:
        target = link.strip().split('#', 1)[0]
        # A bare anchor points inside the same document, so it adds no file.
        if target:
            found.add((target, _link_kind(target)))
    return sorted(found)


def _normal(path) -> str:
    """A path as compared against grants: normalised, case-folded where the OS folds, slashes."""
    return normcase(normpath(str(path))).replace('\\', '/')


def _spelling(ref, kind):
    """The reference as written on disk, or None for a kind that never names a file."""
    if kind == 'markdown':
        with suppress(UnicodeError):
            return _url.unquote(ref, errors='strict')
        return None
    return None if kind == 'unsupported' else ref


def _identity(ref, root, relative, kind):
    spelled = _spelling(ref, kind)
    if spelled is None:
        return None
    spelled = spelled.replace('\\', '/')
    if Path(spelled).is_absolute():
        # Allowed here, but it must still equal exactly one grant that already exists.
        return _normal(Path(spelled))
    # A plain name qualified by a repository folder resolves from the root that declares it;
    # a Markdown link always resolves from the declaring document's folder.
    rooted = kind == 'plain' and spelled.startswith(_ROOTED_PREFIXES)
    base = Path(root) if rooted else Path(root) / _Posix(relative).parent
    joined = _normal(base / spelled)
    inside = joined.startswith(_normal(root).rstrip('/') + '/')
    return joined if inside else None


def _locator_of(source, legacy):
    """Where a captured source lives, or None when the capture grants no file body for it."""
    if legacy:
        return dict(root=source['root'], relative=source['relative'])
    projected = (
        source.get('kind') == 'file'
        and source.get('role') == 'protected'
        and isinstance(source.get('projection'), str)
    )
    # Grants for metadata or discovery never cover a file body that was not projected.
    return source['locator'] if projected else None


def _granted_sources(capture):
    """(record, locator) of every present source whose file body the capture really grants."""
    legacy = capture['version'] == 1
    return [
        (source, locator)
        for source in capture['sources']
        if (locator := _locator_of(source, legacy)) is not None and source['present']
    ]


def _read_checked(record, identifier, root, relative):
    """The authority and the (observed, text) read of a granted file, verified unchanged."""
    # Imported at call time through the module, so tests can stand in for the stable reader.
    import improvement_trial_context as trial_context
    import improvement_trial_dashboard as dashboard

    try:
        authority = dashboard._protected_authority(root, relative)
        wanted = trial_context.ContextSource(identifier, root, relative, record['required'])
        observed, text = trial_context._read(wanted)
        drifted = (
            observed['hash'] != record['hash']
            or observed['identity'] != record['identity']
            or dashboard._protected_authority(root, relative) != authority
            or text is None
        )
        if drifted:
            raise store.ConflictError('semantic_dependency_source_changed')
    except _UNSTABLE as failure:
        raise store.ConflictError('semantic_dependency_source_changed') from failure
    return authority, observed, text


class _Walk:
    """Depth-first walk of the declared-reference graph over the granted sources."""

    def __init__(self, grants):
        self.grants = grants
        self.nodes = {}
        self.edges = []
        self.unresolved = []
        self.open = set()
        self.runnable = False

    def _miss(self, ref, origin, reason):
        self.unresolved.append({'reference': ref, 'from': origin, 'reason': reason})

    def visit(self, ref, root, relative, origin, kind):
        if len(self.nodes) + len(self.unresolved) >= _GRAPH_LIMIT:
            raise ValueError('semantic_dependency_graph_too_large')
        target = _identity(ref, root, relative, kind)
        hits = []
        if target is not None:
            hits = [
                (record, locator)
                for record, locator in self.grants
                if _normal(Path(locator['root']) / locator['relative']) == target
            ]
        if len(hits) != 1:
            return self._miss(ref, origin, 'dependency_ungranted_or_ambiguous')
        record, locator = hits[0]
        name = record['ref']
        self.edges.append({'from': origin, 'to': name})
        if name in self.open:
            return self._miss(ref, origin, 'dependency_cycle')
        if name not in self.nodes:
            self._expand(record, locator, name)

    def _expand(self, record, locator, name):
        home = Path(locator['root'])
        where = output_path(locator['relative'])
        authority, observed, text = _read_checked(record, name, home, where)
        self.nodes[name] = dict(
            ref=name,
            relative=where,
            hash=observed['hash'],
            identity=observed['identity'],
            authority_hash=store._hash(authority),
            content=text,
        )
        if _Posix(where).suffix.lower() in _RUNNABLE:
            self.runnable = True
        self.open.add(name)
        for inner, inner_kind in _declared(text.encode('utf-8')):
            self.visit(inner, home, where, name, inner_kind)
        self.open.discard(name)


def dependency_evidence(capture, canonical_ref, before, after, *, candidate_root):
    document = output_path(canonical_ref)
    declared = _declared(before)
    if declared != _declared(after):
        raise ValueError('semantic_dependency_inventory_changed')
    start = Path(candidate_root)
    if not start.is_absolute():
        raise ValueError('semantic_dependency_root_invalid')
    walk = _Walk(_granted_sources(capture))
    for ref, kind in declared:
        walk.visit(ref, start, document, 'candidate', kind)
    doubtful = bool(walk.unresolved) or walk.runnable
    runtime = (
        'unsupported_executable_dependency' if walk.runnable else 'not_qualified_by_this_check'
    )
    return {
        'version': 1,
        'verdict': 'unknown' if doubtful else 'pass',
        'coverage': 'declared_reference_graph',
        'runtime': runtime,
        'nodes': [walk.nodes[name] for name in sorted(walk.nodes)],
        'edges': walk.edges,
        'unresolved': walk.unresolved,
        'references': sorted({ref for ref, _ in declared}),
        'manifest_hash': capture['plan_hash'],
    }
