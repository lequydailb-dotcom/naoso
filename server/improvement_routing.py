"""M4: improving how a skill gets picked, by changing nothing but its description.

Spec 9.2 and 16.1 treat a skill's `description` as a behaviour surface of its own. A routing
candidate rewrites that one value; the body, every other frontmatter key, the name, the enabled
flag and the group must stay byte-for-byte the same.

The evaluator replays Naota's main-chat skill routing (`skill_finder`) twice per request: once over
the skills as they are, once with the target skill wearing the candidate description. For a
request the router either preloads the body of a skill it is confident about ("load"), lists the
few that fit with their descriptions for the model to choose from ("suggest"), or offers nothing
("none"); `skill_finder.decision` reports which. With a live registry (`Routing`) the brain's own
index is used, including the bodies' "When to use" sections and learned requests; without one,
`route()` decides from descriptions alone, deterministically. CLI engines also pick skills by
model judgement from their own native list. That path is not measured here, and reports have to
say so.

Every case is `positive` (this skill should win), `negative` (no skill should be picked) or
`competing` (a different skill should win). The hard gate of M4: a candidate must never turn a
negative or competing case that was correct into a wrong or unneeded pick.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import skill_router as SR
from improvement_comparison_results import _statistics
import improvement_store as IM

KINDS = ('positive', 'negative', 'competing')
LABELS = ('correct', 'missed', 'wrong_skill', 'unnecessary', 'deferred')
MAX_CASES = 200

_BLOCK_SCALAR_MARKERS = ('|', '>', '|-', '>-', '|+', '>+')
_DESCRIPTION_LINE = re.compile(r'description\s*:')
_CANDIDATE_ID = re.compile(r'irc_[0-9a-f]{32}')
_OVERLAY_ID = re.compile(r'iro_[0-9a-f]{32}')
_SKILL_REF = re.compile(r'skills/([a-z0-9][a-z0-9_-]{0,127})/SKILL\.md')
_REGRESSION_KINDS = ('negative', 'competing')


def _yaml_scalar(text: str) -> str:
    # A JSON string literal is also a valid double-quoted YAML scalar.
    return json.dumps(text, ensure_ascii=False)


def _clean_description(description) -> str:
    if type(description) is not str:
        raise ValueError('invalid_routing_description')
    single_line = ' '.join(description.split())
    issue = SR.validate_description(single_line)
    if issue or not single_line:
        raise ValueError('invalid_routing_description')
    return single_line


def _frontmatter_split(text: str, newline: str) -> tuple:
    """(header, everything from the closing `---` on) of a Markdown file with frontmatter."""
    if not text.startswith('---'):
        raise ValueError('routing_frontmatter_required')
    closing_at = text.find(newline + '---', 3)
    if closing_at < 0:
        raise ValueError('routing_frontmatter_required')
    return text[:closing_at], text[closing_at:]


def patch_description(raw: bytes, description: str) -> bytes:
    """Swap in a new value for the single-line top-level `description:` and nothing else; any
    other shape is refused."""
    description = _clean_description(description)
    text = raw.decode('utf-8')
    newline = '\r\n' if '\r\n' in text[:4096] else '\n'
    header, remainder = _frontmatter_split(text, newline)
    header_lines = header.split(newline)
    matches = [n for n, line in enumerate(header_lines) if _DESCRIPTION_LINE.match(line)]
    if len(matches) != 1:
        raise ValueError('routing_description_line_required')
    (position,) = matches
    current_value = header_lines[position].split(':', 1)[1].strip()
    next_line = header_lines[position + 1] if position + 1 < len(header_lines) else ''
    continues = next_line[:1] in (' ', '\t') and next_line.strip()
    if current_value in _BLOCK_SCALAR_MARKERS or continues:
        # V1 leaves block and folded scalars alone; the owner can still rewrite them by hand.
        raise ValueError('routing_multiline_description_unsupported')
    header_lines[position] = 'description: ' + _yaml_scalar(description)
    rewritten = (newline.join(header_lines) + remainder).encode('utf-8')
    original_parts = SR.split_frontmatter(text)
    patched_parts = SR.split_frontmatter(rewritten.decode('utf-8'))
    if original_parts is None or patched_parts is None:
        raise ValueError('routing_body_changed')
    if original_parts[1] != patched_parts[1]:
        raise ValueError('routing_body_changed')
    original_meta = dict(original_parts[0])
    patched_meta = dict(patched_parts[0])
    if patched_meta.get('description') != description:
        raise ValueError('routing_description_not_applied')
    for meta in (original_meta, patched_meta):
        meta.pop('description', None)
    if original_meta != patched_meta:
        raise ValueError('routing_other_metadata_changed')
    return rewritten


def route(
    query: str, manifests: list, *, min_score: float = 0.0, ambiguity_margin: float = 0.0
) -> dict:
    """What the main chat would decide if it only had these manifests' descriptions
    (skill_finder.decision over a description-only index). `min_score` and `ambiguity_margin`
    were knobs of the older word-overlap router and are accepted but unused."""
    import skill_finder

    index = skill_finder.index_from_manifests(manifests)
    return skill_finder.decision(skill_finder.choose(index, query))


def label(case: dict, decision: dict) -> str:
    """Grade one case. The router's pick is the skill at the front: the preloaded one, or the
    first suggestion. An expected skill suggested further down is `deferred` (the model reads
    every suggestion and chooses), unless a different skill's body was preloaded, which is a
    wrong pick."""
    expected = case.get('expected') or ''
    action = decision.get('action')
    if action == 'fallback':
        # The router could not decide this turn (a source it could not read): neither hit nor miss.
        return 'deferred'
    picked = ''
    if action in ('load', 'suggest'):
        picked = decision.get('slug') or ''
    shortlist = list(decision.get('suggested') or ([picked] if picked else []))
    if not expected:
        return 'unnecessary' if picked or shortlist else 'correct'
    if picked == expected:
        return 'correct'
    if action != 'load' and expected in shortlist:
        return 'deferred'
    return 'wrong_skill' if picked else 'missed'


def validate_cases(cases, slugs) -> list:
    if type(cases) is not list or not 1 <= len(cases) <= MAX_CASES:
        raise ValueError('invalid_routing_cases')
    accepted = []
    normalised_queries = set()
    for submitted in cases:
        if type(submitted) is not dict or set(submitted) - {'query', 'expected', 'kind'}:
            raise ValueError('invalid_routing_case')
        query = submitted.get('query')
        kind = submitted.get('kind')
        expected = submitted.get('expected') or ''
        well_formed = (
            type(query) is str
            and 1 <= len(query.strip()) <= 500
            and kind in KINDS
            and type(expected) is str
        )
        if not well_formed:
            raise ValueError('invalid_routing_case')
        wants_nothing = kind == 'negative'
        if wants_nothing != (expected == '') or (expected and expected not in slugs):
            raise ValueError('invalid_routing_case_expectation')
        fingerprint = ' '.join(query.casefold().split())
        if fingerprint in normalised_queries:
            raise ValueError('duplicate_routing_case')
        normalised_queries.add(fingerprint)
        accepted.append({'query': query.strip(), 'expected': expected, 'kind': kind})
    if all(case['kind'] not in _REGRESSION_KINDS for case in accepted):
        # With no such case the regression gate checks nothing and every description passes.
        raise ValueError('routing_regression_case_required')
    return accepted


def _paired_outcome(before_label: str, after_label: str) -> str:
    if before_label == after_label:
        return 'tie'
    if before_label != 'correct' and after_label != 'correct':
        return 'tie'
    return 'win' if after_label == 'correct' else 'loss'


def evaluate(
    cases: list,
    baseline: list,
    target: str,
    description: str,
    *,
    multiple_tests: int = 1,
    decide=None,
) -> dict:
    """Paired routing report for one candidate description. The manifests are read by the host,
    never supplied by a client.

    `decide(query, descriptions)` is the real decision (skill_finder over the brain's own index,
    with or without the overlay). Without it, the pure description-only `route()` over the given
    manifests stands in."""
    slugs = {manifest['slug'] for manifest in baseline}
    if target not in slugs:
        raise PermissionError('routing_target_unavailable')
    accepted = validate_cases(cases, slugs)
    if decide is None:
        with_candidate = [
            {**manifest, 'description': description} if manifest['slug'] == target else manifest
            for manifest in baseline
        ]

        def description_only(query, descriptions):
            return route(query, with_candidate if descriptions else baseline)

        decide = description_only

    tally = {side: dict.fromkeys(LABELS, 0) for side in ('baseline', 'candidate')}
    outcomes = dict.fromkeys(('win', 'loss', 'tie', 'unknown'), 0)
    regressions = 0
    per_case = []
    for case in accepted:
        before = decide(case['query'], None)
        after = decide(case['query'], {target: description})
        before_label = label(case, before)
        after_label = label(case, after)
        tally['baseline'][before_label] += 1
        tally['candidate'][after_label] += 1
        outcome = _paired_outcome(before_label, after_label)
        outcomes[outcome] += 1
        broke_gate = (
            case['kind'] in _REGRESSION_KINDS
            and before_label == 'correct'
            and after_label in ('wrong_skill', 'unnecessary')
        )
        if broke_gate:
            regressions += 1
        per_case.append(
            {
                **case,
                'baseline': {**before, 'label': before_label},
                'candidate': {**after, 'label': after_label},
                'outcome': outcome,
            }
        )
    statistics = _statistics(outcomes, multiple_tests)
    if regressions:
        verdict = 'rejected'
    else:
        verdict = 'eligible' if statistics['significant'] else 'inconclusive'
    return {
        'version': 1,
        'target': target,
        'description': description,
        'cases': per_case,
        'counts': tally,
        'outcomes': outcomes,
        'statistics': statistics,
        'required_loss_count': regressions,
        'mechanical_verdict': verdict,
        'measured_router': 'naota_skill_finder',
        'native_cli_routing': 'not_measured',
        'business_eligibility': 'unverified',
    }


# ================================================================ stored candidates and overlays

MAIN_SELECTOR = {'context': 'main'}

_OVERLAY_FIELDS = (
    'target_id',
    'candidate_id',
    'canonical_ref',
    'base_hash',
    'description',
    'state',
    'reason',
    'generation',
    'created_at',
    'updated_at',
)
_OVERLAY_BY_ID = 'SELECT * FROM improvement_routing_overlays WHERE id=?'


def _reader(store):
    """A plain connection to the improvement store that closes itself."""
    return closing(store._conn())


def _writer(store):
    """One write transaction on the improvement store."""
    return store._Tx(store)


def main_scope_hash() -> str:
    """Scope of the brain's own main chat. Assistant chats only list skill names, so a
    description overlay never affects them."""
    return IM._hash(MAIN_SELECTOR)


def _slug_of(canonical_ref: str) -> str:
    found = _SKILL_REF.fullmatch(canonical_ref or '')
    if found is None:
        raise PermissionError('routing_target_unsupported')
    return found.group(1)


def _overlay_public(row) -> dict:
    public = {field: row[field] for field in _OVERLAY_FIELDS}
    public['overlay_id'] = row['id']
    public['scope'] = dict(MAIN_SELECTOR)
    return public


def _frontmatter_of(content: bytes) -> dict:
    return SR.split_frontmatter(content.decode('utf-8'))[0]


class Routing:
    """The owner's commands: evaluate a candidate description, apply it to the main chat,
    revert it, and reconcile overlays whose skill changed underneath them."""

    def __init__(self, assets, *, clock=time.time, registry=None):
        """`registry` is the live capability registry; with it, evaluation uses the production
        lazy router."""
        if type(assets) is not IM.ImprovementStore:
            raise TypeError('concrete_routing_assets_required')
        self.assets = assets
        self.store = assets.store
        self.blobs = assets.blobs
        self.clock = clock
        self.registry = registry

    def _decider(self, brain_id):
        """Decision function for this brain's main chat as it runs live (skill_finder over the
        brain's own index of descriptions, "When to use" sections and learned requests), with or
        without the overlay. Each distinct view is indexed once per evaluation."""
        if self.registry is not None:
            return self._live_decision(Path(brain_id))
        return None

    @staticmethod
    def _live_decision(root: Path):
        import skill_finder

        by_view = {}

        def live_decision(query, descriptions):
            view_key = json.dumps(descriptions or {}, sort_keys=True, ensure_ascii=False)
            index = by_view.get(view_key)
            if index is None:
                index = by_view[view_key] = skill_finder.index_for(
                    root, descriptions=descriptions or None
                )
            return skill_finder.decision(skill_finder.choose(index, query, root=root))

        return live_decision

    def _migrated_reader(self):
        """Bring the schema up to date, then open a read connection."""
        IM.ensure(self.store)
        return _reader(self.store)

    def _read_rows(self, sql: str, params) -> list:
        """Rows of one read, or none at all while the schema is too old to hold the tables."""
        if not self._schema_ready():
            return []
        with _reader(self.store) as connection:
            return connection.execute(sql, params).fetchall()

    def _schema_ready(self) -> bool:
        return IM._schema_version(self.store) >= 13

    def _replay(self, connection, brain_id, event_key, action, payload):
        return self.assets._replay(connection, brain_id, event_key, action, payload)

    def _require_enabled(self, connection, brain_id):
        if self.assets._policy(connection, brain_id)['mode'] == 'off':
            raise PermissionError('improvement_disabled')

    def evaluate(
        self, principal, target_id: str, description: str, cases: list, *, event_key: str
    ) -> dict:
        brain_id = IM._brain(principal)
        payload = {'target_id': target_id, 'description': description, 'cases': cases}
        with self._migrated_reader() as connection:
            earlier = self._replay(connection, brain_id, event_key, 'routing_evaluate', payload)
            if earlier is not None:
                return earlier
            self._require_enabled(connection, brain_id)
            target = self.assets._target(connection, brain_id, target_id)
            if target['kind'] != 'skill' or target['status'] != 'live':
                raise PermissionError('target_unavailable')
        slug = _slug_of(target['canonical_ref'])
        skill = SR.read_skill_asset(Path(brain_id), slug)
        if skill is None or skill.relative_path != target['canonical_ref']:
            raise PermissionError('skill_unavailable')
        frontmatter = SR.split_frontmatter(skill.text)[0]
        if SR.ban_dich(frontmatter, 'description'):
            # V1 overlays only the base description; a translation would be replaced unnoticed.
            raise ValueError('routing_translated_description_unsupported')
        patched = patch_description(skill.content, description)
        if _frontmatter_of(patched).get('description') == frontmatter.get('description'):
            raise ValueError('routing_description_unchanged')
        description = _frontmatter_of(patched)['description']
        report = evaluate(
            cases,
            SR.list_skill_manifests(Path(brain_id)),
            slug,
            description,
            decide=self._decider(brain_id),
        )
        report_blob = self.blobs.write(brain_id, IM._json(report).encode('utf-8'))
        patched_blob = self.blobs.write(brain_id, patched)
        with _writer(self.store) as connection:
            earlier = self._replay(connection, brain_id, event_key, 'routing_evaluate', payload)
            if earlier is not None:
                return earlier
            self._require_enabled(connection, brain_id)
            if self.assets._target(connection, brain_id, target_id)['status'] != 'live':
                raise PermissionError('target_unavailable')
            candidate_id = 'irc_' + secrets.token_hex(16)
            verdict = report['mechanical_verdict']
            connection.execute(
                'INSERT INTO improvement_routing_candidates VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (
                    candidate_id,
                    brain_id,
                    target_id,
                    skill.content_hash,
                    description,
                    patched_blob,
                    IM._hash(report),
                    report_blob,
                    verdict,
                    principal.by,
                    self.clock(),
                ),
            )
            outcome = {
                'candidate_id': candidate_id,
                'target_id': target_id,
                'description': description,
                'verdict': verdict,
                'report': report,
            }
            self.assets._event(
                connection, principal, event_key, 'routing_evaluate', payload, outcome
            )
            return outcome

    def candidates(self, principal, *, target_id: str) -> list:
        brain_id = IM._brain(principal)
        found = self._read_rows(
            'SELECT id,target_id,description,verdict,created_at '
            'FROM improvement_routing_candidates WHERE brain_id=? AND target_id=? '
            'ORDER BY created_at DESC LIMIT 50',
            (brain_id, target_id),
        )
        return [{**dict(record), 'candidate_id': record['id']} for record in found]

    def overlays(self, principal, *, target_id: str | None = None) -> list:
        brain_id = IM._brain(principal)
        one_target = target_id is not None
        where = 'brain_id=? AND target_id=?' if one_target else 'brain_id=?'
        params = (brain_id, target_id) if one_target else (brain_id,)
        stored = self._read_rows(
            f'SELECT * FROM improvement_routing_overlays WHERE {where} '
            'ORDER BY created_at DESC LIMIT 100',
            params,
        )
        return [_overlay_public(record) for record in stored]

    def apply(self, principal, candidate_id: str, *, event_key: str) -> dict:
        brain_id = IM._brain(principal)
        if type(candidate_id) is not str or not _CANDIDATE_ID.fullmatch(candidate_id):
            raise ValueError('invalid_routing_candidate')
        payload = {'candidate_id': candidate_id}
        with self._migrated_reader() as connection:
            earlier = self._replay(connection, brain_id, event_key, 'routing_apply', payload)
            if earlier is not None:
                return earlier
            candidate = connection.execute(
                'SELECT * FROM improvement_routing_candidates WHERE id=? AND brain_id=?',
                (candidate_id, brain_id),
            ).fetchone()
            if candidate is None:
                raise PermissionError('routing_candidate_unavailable')
            if candidate['verdict'] == 'rejected':
                raise PermissionError('routing_candidate_rejected')
            target = self.assets._target(connection, brain_id, candidate['target_id'])
        slug = _slug_of(target['canonical_ref'])
        with _writer(self.store) as connection:
            earlier = self._replay(connection, brain_id, event_key, 'routing_apply', payload)
            if earlier is not None:
                return earlier
            self._require_enabled(connection, brain_id)
            live_target = self.assets._target(connection, brain_id, candidate['target_id'])
            skill = SR.read_skill_asset(Path(brain_id), slug)
            if live_target['status'] != 'live' or skill is None:
                raise PermissionError('skill_unavailable')
            if skill.content_hash != candidate['base_hash']:
                raise IM.ConflictError('routing_base_changed')
            main_scope = main_scope_hash()
            occupied = connection.execute(
                'SELECT 1 FROM improvement_routing_overlays WHERE brain_id=? AND target_id=? '
                "AND scope_hash=? AND state='active'",
                (brain_id, live_target['id'], main_scope),
            ).fetchone()
            if occupied:
                raise IM.ConflictError('routing_scope_busy')
            overlay_id = 'iro_' + secrets.token_hex(16)
            applied_at = self.clock()
            connection.execute(
                'INSERT INTO improvement_routing_overlays VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    overlay_id,
                    brain_id,
                    live_target['id'],
                    candidate_id,
                    live_target['canonical_ref'],
                    candidate['base_hash'],
                    candidate['description'],
                    main_scope,
                    'active',
                    'owner_apply',
                    1,
                    principal.by,
                    applied_at,
                    applied_at,
                ),
            )
            public = _overlay_public(connection.execute(_OVERLAY_BY_ID, (overlay_id,)).fetchone())
            self.assets._event(connection, principal, event_key, 'routing_apply', payload, public)
            return public

    def revert(
        self, principal, overlay_id: str, *, expected_generation: int, event_key: str
    ) -> dict:
        brain_id = IM._brain(principal)
        if type(overlay_id) is not str or not _OVERLAY_ID.fullmatch(overlay_id):
            raise ValueError('invalid_routing_overlay')
        bad_generation = type(expected_generation) is not int or expected_generation < 1
        if bad_generation or not self._schema_ready():
            raise ValueError('invalid_routing_overlay')
        payload = {'overlay_id': overlay_id, 'expected_generation': expected_generation}
        with _writer(self.store) as connection:
            earlier = self._replay(connection, brain_id, event_key, 'routing_revert', payload)
            if earlier is not None:
                return earlier
            overlay = connection.execute(
                'SELECT * FROM improvement_routing_overlays WHERE id=? AND brain_id=?',
                (overlay_id, brain_id),
            ).fetchone()
            if overlay is None:
                raise PermissionError('routing_overlay_unavailable')
            if overlay['generation'] != expected_generation:
                raise IM.ConflictError('stale_routing_overlay')
            if overlay['state'] != 'active':
                raise IM.ConflictError('routing_overlay_not_active')
            connection.execute(
                "UPDATE improvement_routing_overlays SET state='reverted',reason='owner_revert',"
                'generation=generation+1,updated_at=? WHERE id=?',
                (self.clock(), overlay_id),
            )
            public = _overlay_public(connection.execute(_OVERLAY_BY_ID, (overlay_id,)).fetchone())
            self.assets._event(connection, principal, event_key, 'routing_revert', payload, public)
            return public

    def _suspension_reason(self, brain_id, overlay, source_gone):
        """Why an active overlay no longer fits its skill, or None while it still does."""
        slug = _slug_of(overlay['canonical_ref'])
        if overlay['target_status'] != 'live':
            return 'target_retired'
        if source_gone(brain_id, slug):
            return 'source_unavailable'
        from improvement_activation import _file_identity

        skill = SR.read_skill_asset(Path(brain_id), slug)
        try:
            swapped = _file_identity(brain_id, overlay['canonical_ref']) != overlay['identity']
        except OSError:
            swapped = False
        if skill is not None and (skill.content_hash != overlay['base_hash'] or swapped):
            return 'canonical_changed'
        return None

    def reconcile(self, principal) -> list:
        """Suspend overlays whose base skill changed for good (edited, disabled, deleted, or its
        target retired)."""
        from improvement_activation import _source_gone

        brain_id = IM._brain(principal)
        if not self._schema_ready():
            return []
        with _reader(self.store) as connection:
            active = connection.execute(
                'SELECT o.*,t.status AS target_status,t.identity '
                'FROM improvement_routing_overlays o '
                'JOIN improvement_targets t ON t.id=o.target_id AND t.brain_id=o.brain_id '
                "WHERE o.brain_id=? AND o.state='active'",
                (brain_id,),
            ).fetchall()
        to_suspend = []
        for overlay in active:
            reason = self._suspension_reason(brain_id, overlay, _source_gone)
            if reason is not None:
                to_suspend.append((overlay, reason))
        paused = []
        for overlay, reason in to_suspend:
            with _writer(self.store) as connection:
                changed = connection.execute(
                    "UPDATE improvement_routing_overlays SET state='suspended',reason=?,"
                    'generation=generation+1,updated_at=? '
                    "WHERE id=? AND state='active' AND generation=?",
                    (reason, self.clock(), overlay['id'], overlay['generation']),
                ).rowcount
                if changed:
                    paused.append({'overlay_id': overlay['id'], 'reason': reason})
        return paused


# ================================================================ used while answering


def _overlay_still_valid(brain_id, row, file_identity) -> bool:
    # A disabled or edited skill never carries an overlay.
    skill = SR.read_skill_asset(Path(brain_id), _slug_of(row['canonical_ref']))
    return (
        skill is not None
        and skill.relative_path == row['canonical_ref']
        and skill.content_hash == row['base_hash']
        and file_identity(brain_id, row['canonical_ref']) == row['identity']
    )


def main_chat_descriptions(root) -> dict:
    """{slug: description} for the brain's main chat on an API engine. Falls back to the
    canonical descriptions ({}) whenever anything is uncertain."""
    import improvement_activation as IA
    from improvement_task_skill_scope import has_binding

    wired_sources = IA._SOURCES[0]
    if wired_sources is None or has_binding():
        # A bound task scope serves its frozen projection; live overlays are never mixed in.
        return {}
    database_path = wired_sources[0]
    try:
        if not database_path.is_file():
            return {}
        brain_id = str(Path(root).resolve(strict=True))
        read_only_uri = database_path.resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(read_only_uri, uri=True, timeout=5)) as connection:
            connection.row_factory = sqlite3.Row
            installed = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='improvement_routing_overlays'"
            ).fetchone()
            # No table yet means no overlay was ever applied: the canonical descriptions stand.
            active = []
            if installed:
                active = connection.execute(
                    'SELECT o.canonical_ref,o.base_hash,o.description,t.identity '
                    'FROM improvement_routing_overlays o '
                    'JOIN improvement_targets t ON t.id=o.target_id AND t.brain_id=o.brain_id '
                    "WHERE o.brain_id=? AND o.scope_hash=? AND o.state='active' "
                    "AND t.status='live'",
                    (brain_id, main_scope_hash()),
                ).fetchall()
        descriptions = {}
        for row in active:
            slug = _slug_of(row['canonical_ref'])
            if _overlay_still_valid(brain_id, row, IA._file_identity):
                descriptions[slug] = row['description']
        return descriptions
    except (OSError, ValueError, sqlite3.Error, PermissionError) as error:
        print(f'[improvement routing] {type(error).__name__}: {error}', file=sys.stderr)
        return {}


def with_descriptions(metas: list, descriptions: dict) -> list:
    """Skill metadata rows with the owner-applied descriptions swapped in; other rows unchanged."""
    if descriptions:
        return [_with_description(meta, descriptions) for meta in metas]
    return metas


def _with_description(meta: dict, descriptions: dict) -> dict:
    slug = meta.get('slug')
    return {**meta, 'description': descriptions[slug]} if slug in descriptions else meta
