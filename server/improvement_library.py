"""M8: deciding what to improve next, and governing the library of improvements
(spec 8.1, 15.3, 16.5, 18.2, 23 M8).

- Work is ranked only from the sources spec 8.1 accepts: an owner request, the same failure in at
  least two independent tasks, owner feedback that names the fault, or a review trace. Reactions,
  agreement, usage and the mere passing of time never open work. With no accepted source the
  queue is empty and no model is called. Cost is not something to optimise here.
- Refinement is bounded. A failure family gets at most two steps in a row per cycle; a third
  needs fresh evidence or the owner. Three tuning pairs that change no behaviour close the family
  as `no_progress`. A holdout that has been used is never iterated on.
- An export holds only what the owner chose to share: procedure texts, dependency versions and
  filtered verdict summaries, with secrets refused. Never raw conversations, owner rules,
  customer data or tokens. An import produces untested candidates only; no activation,
  permission or score comes with it.
- Governance lists every live improvement pointer of a brain and, on the owner's command, pauses
  them all (spec 18.2 "tạm ngừng"). The pause lives in the database, so it survives restarts and
  holds across processes.
"""

from __future__ import annotations

import json
import math
import re
import secrets
import sys
import time
from contextlib import closing
from typing import Callable

import improvement_store as IM

SOURCES = ('owner_request', 'repeated_failure', 'owner_feedback', 'review_trace')
SEVERITY = {'critical': 3, 'high': 2, 'normal': 1}
MAX_STEPS = 2
NO_PROGRESS_PAIRS = 3
EXPORT_VERSION = 1
_FAMILY = re.compile(r'[A-Za-z0-9_.:-]{1,80}')
_FORBIDDEN_EXPORT = (
    'owner_rules',
    'messages',
    'conversation',
    'transcript',
    'customer',
    'token',
    'secret',
    'password',
    'api_key',
    'phone',
    'email',
    'address',
)

_PACKAGE_FORMAT = 'naota-improvement-package'
_PACKAGE_FIELDS = ('format', 'version', 'procedures', 'dependencies', 'reports')
_REPORT_FIELDS = ('family', 'verdict', 'cases', 'evidence_level')
_PROCEDURE_FIELDS = {'agent_slug', 'text'}
_MAX_PACKAGE_PROCEDURES = 20
_PROCEDURE_ID = re.compile(r'iap_[0-9a-f]{32}')
_OWNER_REQUEST_BONUS = 100


def _reader(store):
    """A plain connection to the improvement store that closes itself."""
    return closing(store._conn())


def _writer(store):
    """One write transaction on the improvement store."""
    return store._Tx(store)


def _concrete_assets(assets, error_code: str):
    # Only the real store will do: a look-alike could bypass the checks the services rely on.
    if type(assets) is not IM.ImprovementStore:
        raise TypeError(error_code)
    return assets


def _signal_score(signal, tasks, last_at, now, half_life_s):
    recency = 10 * 0.5 ** (max(0.0, float(now) - last_at) / half_life_s)
    base = SEVERITY.get(signal.get('severity'), 1) * 10 + min(max(tasks, 0), 10)
    score = base + recency
    if signal['source'] == 'owner_request':
        # The owner asked, so it goes first; it is still a single item, never a brain-wide sweep.
        score += _OWNER_REQUEST_BONUS
    return score


def _usable_signal(signal):
    """(family, tasks, last_at) for a signal that may open work, or None to skip it."""
    if type(signal) is not dict or signal.get('source') not in SOURCES:
        # Emoji, agreement, usage or "nothing changed for a while" never start work.
        return None
    family = signal.get('family')
    if type(family) is not str or not _FAMILY.fullmatch(family):
        return None
    try:
        tasks = int(signal.get('independent_tasks') or 0)
        last_at = float(signal.get('last_at') or 0)
    except (TypeError, ValueError, OverflowError):
        # One malformed signal is skipped; it must not stop the others from being ranked.
        return None
    lonely_failure = signal['source'] == 'repeated_failure' and tasks < 2
    if lonely_failure or not math.isfinite(last_at):
        return None
    return family, tasks, last_at


def rank_needs(signals, *, now: float, half_life_s: float = 7 * 86400) -> list:
    """Turn accepted signals into an ordered list of needs. A signal looks like
    {family, source, severity, independent_tasks, last_at}. A repeated failure must span at least
    two independent tasks; anything from a source outside SOURCES is ignored."""
    if type(signals) is not list:
        raise ValueError('invalid_signals')
    best_score = {}
    seen_sources = {}
    for signal in signals:
        parsed = _usable_signal(signal)
        if parsed is None:
            continue
        family, tasks, last_at = parsed
        score = _signal_score(signal, tasks, last_at, now, half_life_s)
        best_score[family] = max(best_score.get(family, 0.0), score)
        seen_sources.setdefault(family, set()).add(signal['source'])
    needs = [
        {'family': family, 'score': round(score, 4), 'sources': sorted(seen_sources[family])}
        for family, score in best_score.items()
    ]
    return sorted(needs, key=lambda need: (-need['score'], need['family']))


def refinement_decision(
    steps: list, *, new_evidence: bool, owner_assigned: bool, holdout_consumed: bool
) -> dict:
    """May one more refinement step run for a family in this cycle?
    `steps` are the cycle's earlier steps, oldest first, each {"changed": bool} meaning the
    behaviour or the metric moved."""
    if holdout_consumed:
        return {'allowed': False, 'reason': 'holdout_consumed'}
    if len(steps) >= NO_PROGRESS_PAIRS:
        recent = steps[-NO_PROGRESS_PAIRS:]
        if not any(step.get('changed') for step in recent):
            return {'allowed': False, 'reason': 'no_progress'}
    if len(steps) >= MAX_STEPS and not new_evidence and not owner_assigned:
        return {'allowed': False, 'reason': 'refinement_limit'}
    return {'allowed': True, 'reason': ''}


def _scrub(text: str) -> str:
    from team_bundle import scrub

    return scrub(text)


# Personal data a procedure must never carry out of the brain: phone numbers, e-mail addresses
# and long opaque tokens.
_PRIVATE = re.compile(
    r'(?:\+?84|\b0)\d{9,10}\b|[\w.+-]+@[\w-]+(?:\.[\w-]+)+|\b[A-Fa-f0-9]{24,}\b|'
    r'\b(?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{32,}\b'
)


def _shareable(text: str) -> str:
    """Refuse instead of rewriting: the owner learns why, and a rewritten text could grow past
    its length limit."""
    if text != _scrub(text):
        raise ValueError('export_secret_detected')
    if _PRIVATE.search(text) is not None:
        raise ValueError('export_private_data_detected')
    return text


def _checked_procedure_text(text):
    import improvement_agent

    return _shareable(improvement_agent.validate_procedure(text))


def export_package(procedures: list, dependencies: dict, reports: list) -> dict:
    """Build a shareable package from items the owner picked. Any field outside the closed
    shapes raises."""
    exported = []
    for procedure in procedures:
        if type(procedure) is not dict or set(procedure) != _PROCEDURE_FIELDS:
            raise ValueError('invalid_export_procedure')
        exported.append(
            {
                'agent_slug': str(procedure['agent_slug']),
                'text': _checked_procedure_text(procedure['text']),
            }
        )
    if type(dependencies) is not dict:
        raise ValueError('invalid_export_dependencies')
    for name, version in dependencies.items():
        if type(name) is not str or type(version) is not str:
            raise ValueError('invalid_export_dependencies')
    summaries = []
    for report in reports:
        if type(report) is not dict or set(report) - set(_REPORT_FIELDS):
            raise ValueError('invalid_export_report')
        summaries.append({field: report[field] for field in _REPORT_FIELDS if field in report})
    # Every shape is closed except the dependency names, so those must not smuggle private data.
    for name in dependencies:
        lowered = name.lower()
        if any(word in lowered for word in _FORBIDDEN_EXPORT):
            raise ValueError('export_forbidden_field')
    body = {
        'format': _PACKAGE_FORMAT,
        'version': EXPORT_VERSION,
        'procedures': exported,
        'dependencies': dict(sorted(dependencies.items())),
        'reports': summaries,
    }
    return {**body, 'package_hash': IM._hash(body)}


def import_package(package) -> list:
    """Turn an untrusted package into untested candidates. Activations, grants, verdicts and
    scores are never carried over."""
    recognised = (
        type(package) is dict
        and package.get('format') == _PACKAGE_FORMAT
        and package.get('version') == EXPORT_VERSION
    )
    if not recognised:
        raise ValueError('invalid_import_package')
    body = {field: package[field] for field in _PACKAGE_FIELDS if field in package}
    if IM._hash(body) != package.get('package_hash'):
        raise ValueError('import_package_hash_mismatch')
    import skill_router

    procedures = package.get('procedures') or []
    if type(procedures) is not list or len(procedures) > _MAX_PACKAGE_PROCEDURES:
        raise ValueError('import_package_too_large')
    candidates = []
    for procedure in procedures:
        if type(procedure) is not dict or set(procedure) != _PROCEDURE_FIELDS:
            raise ValueError('invalid_import_procedure')
        slug = procedure['agent_slug']
        if type(slug) is not str or not skill_router.valid_file_slug(slug):
            raise ValueError('invalid_import_procedure')
        text = _checked_procedure_text(procedure['text'])
        candidates.append(
            {'kind': 'procedure', 'agent_slug': slug, 'text': text, 'evidence': 'untested'}
        )
    return candidates


class Governance:
    """Brain-wide view and pause of the live improvement pointers (spec 18.2 "tạm ngừng").

    A pause moves every live pointer to `suspended` with reason `owner_pause`, so the record can
    tell a governance pause apart from a single owner revert, and new work falls back to the
    baseline straight away. Bundles still being applied are failed first by compare-and-swap
    (their apply loop loses its heartbeat and rolls itself back); active bundles are suspended
    together with their members; active auto-scope grants are revoked so no canary reopens by
    itself afterwards. All of it is database state, so it survives restarts and other processes.
    The owner can still apply new improvements: a pause is not policy `off`."""

    _TABLES = {
        'bundle': 'improvement_bundle_activations',
        'skill': 'improvement_activations',
        'procedure': 'improvement_agent_overlays',
        'routing': 'improvement_routing_overlays',
    }

    def __init__(
        self,
        assets,
        *,
        activations=None,
        procedures=None,
        routing=None,
        bundles=None,
        canaries=None,
        clock: Callable[[], float] = time.time,
    ):
        self.assets = _concrete_assets(assets, 'concrete_governance_assets_required')
        self.store = assets.store
        self.clock = clock
        self.activations = activations
        self.procedures = procedures
        self.routing = routing
        self.bundles = bundles
        self.canaries = canaries

    def _table_names(self, connection) -> set:
        listed = connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        return {entry[0] for entry in listed}

    def reconcile(self, principal) -> None:
        """Record drift first, so the live list shows what the next turn would really serve."""
        wired = (self.bundles, self.activations, self.procedures, self.routing)
        for service in (candidate for candidate in wired if candidate is not None):
            try:
                service.reconcile(principal)
            except Exception as error:  # noqa: BLE001 - the view must answer regardless
                print(
                    f'[improvement governance] reconcile: {type(error).__name__}: {error}',
                    file=sys.stderr,
                )

    @staticmethod
    def _bundled_pointers(connection, brain_id) -> set:
        pairs = connection.execute(
            'SELECT m.kind,m.pointer_id FROM improvement_bundle_members m '
            'JOIN improvement_bundle_activations b ON b.id=m.bundle_id AND b.brain_id=m.brain_id '
            "WHERE m.brain_id=? AND b.state IN ('applying','active')",
            (brain_id,),
        )
        return {(pair['kind'], pair['pointer_id']) for pair in pairs}

    def live(self, principal) -> list:
        """Live pointers. A member of a live bundle shows up under its bundle, not by itself."""
        brain_id = IM._brain(principal)
        listed = []
        with _reader(self.store) as connection:
            present = self._table_names(connection)
            in_bundle = set()
            if 'improvement_bundle_members' in present:
                in_bundle = self._bundled_pointers(connection, brain_id)
            installed = [(kind, table) for kind, table in self._TABLES.items() if table in present]
            for kind, table in installed:
                states = "('applying','active')" if kind == 'bundle' else "('active')"
                rows = connection.execute(
                    f'SELECT id,generation,state FROM {table} WHERE brain_id=? AND state IN {states}',
                    (brain_id,),
                )
                listed.extend(
                    {
                        'kind': kind,
                        'pointer_id': row['id'],
                        'generation': row['generation'],
                        'state': row['state'],
                    }
                    for row in rows
                    if (kind, row['id']) not in in_bundle
                )
        return listed

    def grants(self, principal) -> list:
        known = [] if self.canaries is None else self.canaries.grants(principal)
        return [grant for grant in known if grant.get('status') == 'active']

    @staticmethod
    def _derived_key(event_key, *parts) -> str:
        # Derived keys have a fixed length, so any accepted outer key stays under the limit.
        return 'gov-' + IM._hash([event_key, *parts])[:48]

    def _suspend_pointer(self, principal, kind, pointer_id, generation) -> bool:
        brain_id = IM._brain(principal)
        if kind == 'skill':
            with _reader(self.store) as connection:
                activation = connection.execute(
                    'SELECT * FROM improvement_activations WHERE id=? AND brain_id=?',
                    (pointer_id, brain_id),
                ).fetchone()
            unchanged = (
                activation is not None
                and activation['state'] == 'active'
                and activation['generation'] == generation
            )
            if not unchanged:
                return False
            # The activation service also ends any canary still running for it.
            return self.activations._suspend(brain_id, activation, 'owner_pause')
        with _writer(self.store) as connection:
            updated = connection.execute(
                f'UPDATE {self._TABLES[kind]} '
                "SET state='suspended',reason='owner_pause',generation=generation+1,updated_at=? "
                "WHERE id=? AND brain_id=? AND state='active' AND generation=?",
                (self.clock(), pointer_id, brain_id, generation),
            )
            return bool(updated.rowcount)

    def _pause_bundle(self, principal, item) -> bool:
        """Fail a bundle still being applied, or suspend one that is active."""
        if item['state'] == 'applying':
            return self.bundles._fail(
                principal, item['pointer_id'], 'owner_pause', expected_generation=item['generation']
            )
        return self._suspend_pointer(principal, 'bundle', item['pointer_id'], item['generation'])

    def _pause_members(self, principal, brain_id, bundle_id):
        with _reader(self.store) as connection:
            stored = connection.execute(
                'SELECT manifest_json FROM improvement_bundle_activations WHERE id=? AND brain_id=?',
                (bundle_id, brain_id),
            ).fetchone()
            members = self.bundles._members(
                connection, brain_id, bundle_id, json.loads(stored['manifest_json'])
            )
        for kind, pointer_id in members:
            with _reader(self.store) as connection:
                member = connection.execute(
                    f'SELECT generation,state FROM {self._TABLES[kind]} WHERE id=? AND brain_id=?',
                    (pointer_id, brain_id),
                ).fetchone()
            if member is not None and member['state'] == 'active':
                self._suspend_pointer(principal, kind, pointer_id, member['generation'])

    def _revoke_grants(self, principal, event_key, skipped) -> list:
        withdrawn = []
        for grant in self.grants(principal):
            grant_id = grant['grant_id']
            try:
                self.canaries.revoke_grant(
                    principal,
                    grant_id,
                    expected_generation=grant['generation'],
                    event_key=self._derived_key(event_key, 'grant', grant_id),
                )
            except (IM.ConflictError, PermissionError, ValueError) as error:
                skipped.append({'kind': 'grant', 'pointer_id': grant_id, 'reason': str(error)})
            else:
                withdrawn.append(grant_id)
        return withdrawn

    def suspend_all(self, principal, *, event_key: str) -> dict:
        brain_id = IM._brain(principal)
        if type(event_key) is not str or not 8 <= len(event_key) <= 160:
            raise ValueError('invalid_event_key')
        paused = []
        skipped = []
        # First the bundles: in flight becomes failed, live becomes suspended, and their members
        # are paused along with them.
        bundles = [item for item in self.live(principal) if item['kind'] == 'bundle']
        for bundle in bundles:
            if self._pause_bundle(principal, bundle):
                self._pause_members(principal, brain_id, bundle['pointer_id'])
                paused.append(bundle)
            else:
                skipped.append({**bundle, 'reason': 'changed_meanwhile'})
        # Then whatever is still live, members of bundles that already finished included.
        for item in self.live(principal):
            if item['kind'] == 'bundle':
                skipped.append({**item, 'reason': 'bundle_started_meanwhile'})
            elif self._suspend_pointer(
                principal, item['kind'], item['pointer_id'], item['generation']
            ):
                paused.append(item)
            else:
                skipped.append({**item, 'reason': 'changed_meanwhile'})
        # Last, no canary may reopen by itself after a pause.
        revoked = self._revoke_grants(principal, event_key, skipped)
        # One audit event for the whole pause; each pointer row already says `owner_pause`.
        audit = {
            'paused': [[item['kind'], item['pointer_id']] for item in paused],
            'grants': revoked,
        }
        with _writer(self.store) as connection:
            self.assets._event(
                connection,
                principal,
                self._derived_key(event_key, 'summary', repr(self.clock())),
                'governance_pause',
                audit,
                {'paused': len(paused), 'grants': len(revoked)},
            )
        return {
            'suspended': paused,
            'revoked_grants': revoked,
            'skipped': skipped,
            'remaining': self.live(principal),
        }


def _valid_flags(*flags) -> bool:
    return all(type(flag) is bool for flag in flags)


class _SchemaLedger:
    """Shared plumbing of the two M8 ledgers: the concrete store, a clock, and the schema gate."""

    _MIN_SCHEMA = 17
    _WRONG_ASSETS = ''
    _UNAVAILABLE = ''

    def __init__(self, assets, *, clock: Callable[[], float] = time.time):
        self.assets = _concrete_assets(assets, self._WRONG_ASSETS)
        self.store = assets.store
        self.clock = clock

    def _schema_ready(self) -> bool:
        return IM._schema_version(self.store) >= self._MIN_SCHEMA

    def _read_rows(self, sql: str, params: tuple) -> list:
        """Rows of one read, or none at all while the schema is too old to hold the table."""
        if not self._schema_ready():
            return []
        with _reader(self.store) as connection:
            return connection.execute(sql, params).fetchall()

    def _require_schema(self) -> None:
        """Before a write: migrate if needed, then refuse when the tables are still missing."""
        IM.ensure(self.store)
        if not self._schema_ready():
            raise PermissionError(self._UNAVAILABLE)


class Refinements(_SchemaLedger):
    """Ledger of refinement steps: one row per step of a failure family in a cycle, each checked
    before it is written."""

    _WRONG_ASSETS = 'concrete_refinement_assets_required'
    _UNAVAILABLE = 'refinements_unavailable'

    def steps(self, principal, family: str, cycle: str) -> list:
        brain_id = IM._brain(principal)
        recorded = self._read_rows(
            'SELECT * FROM improvement_refinements '
            'WHERE brain_id=? AND family=? AND cycle=? ORDER BY step',
            (brain_id, family, cycle),
        )
        return [
            {
                'step': entry['step'],
                'changed': bool(entry['changed']),
                'evidence_ref': entry['evidence_ref'],
                'owner_assigned': bool(entry['owner_assigned']),
            }
            for entry in recorded
        ]

    @staticmethod
    def _is_new_evidence(connection, brain_id, evidence_ref, used_refs) -> bool:
        # Fresh evidence means a trial or comparison report of this brain not yet used in this
        # cycle. Free text never qualifies, so made-up references cannot dodge the two-step bound.
        if not evidence_ref:
            return False
        exists = any(
            connection.execute(
                f'SELECT 1 FROM {table} WHERE id=? AND brain_id=?', (evidence_ref, brain_id)
            ).fetchone()
            for table in ('improvement_trials', 'improvement_comparison_reports')
        )
        return exists and evidence_ref not in used_refs

    def record(
        self,
        principal,
        family: str,
        cycle: str,
        *,
        changed: bool,
        evidence_ref: str = '',
        owner_assigned: bool = False,
        holdout_consumed: bool = False,
        event_key: str,
    ) -> dict:
        """Write the next step only when `refinement_decision` permits it; a refusal writes
        nothing."""
        brain_id = IM._brain(principal)
        for name in (family, cycle):
            if type(name) is not str or not _FAMILY.fullmatch(name):
                raise ValueError('invalid_refinement')
        well_formed = (
            _valid_flags(changed, owner_assigned, holdout_consumed)
            and type(evidence_ref) is str
            and len(evidence_ref) <= 128
        )
        if not well_formed:
            raise ValueError('invalid_refinement')
        self._require_schema()
        payload = {
            'family': family,
            'cycle': cycle,
            'changed': changed,
            'evidence_ref': evidence_ref,
            'owner_assigned': owner_assigned,
            'holdout_consumed': holdout_consumed,
        }
        with _writer(self.store) as connection:
            earlier = self.assets._replay(connection, brain_id, event_key, 'refinement', payload)
            if earlier is not None:
                return earlier
            previous = connection.execute(
                'SELECT step,changed,evidence_ref FROM improvement_refinements '
                'WHERE brain_id=? AND family=? AND cycle=? ORDER BY step',
                (brain_id, family, cycle),
            ).fetchall()
            used_refs = {entry['evidence_ref'] for entry in previous}
            verdict = refinement_decision(
                [{'changed': bool(entry['changed'])} for entry in previous],
                new_evidence=self._is_new_evidence(connection, brain_id, evidence_ref, used_refs),
                owner_assigned=owner_assigned,
                holdout_consumed=holdout_consumed,
            )
            if not verdict['allowed']:
                raise PermissionError(verdict['reason'])
            step_number = len(previous) + 1
            connection.execute(
                'INSERT INTO improvement_refinements VALUES(?,?,?,?,?,?,?,?,?,?)',
                (
                    'irf_' + secrets.token_hex(16),
                    brain_id,
                    family,
                    cycle,
                    step_number,
                    int(changed),
                    evidence_ref,
                    int(owner_assigned),
                    principal.by,
                    self.clock(),
                ),
            )
            outcome = {'family': family, 'cycle': cycle, 'step': step_number}
            self.assets._event(connection, principal, event_key, 'refinement', payload, outcome)
            return outcome


def export_procedures(assets, principal, procedure_ids, *, version: str) -> dict:
    """Package the procedures the owner picked from this brain: texts read by the host, with no
    reports and no owner rules."""
    brain_id = IM._brain(principal)
    valid_selection = (
        type(procedure_ids) is list
        and 1 <= len(procedure_ids) <= 20
        and len(set(procedure_ids)) == len(procedure_ids)
    )
    if not valid_selection:
        raise ValueError('invalid_export_selection')
    for procedure_id in procedure_ids:
        if type(procedure_id) is not str or not _PROCEDURE_ID.fullmatch(procedure_id):
            raise ValueError('invalid_export_selection')
    if IM._schema_version(assets.store) < 14:
        raise PermissionError('export_unavailable')
    placeholders = ','.join('?' * len(procedure_ids))
    with _reader(assets.store) as connection:
        found = {
            entry['id']: entry
            for entry in connection.execute(
                'SELECT id,agent_slug,text FROM improvement_agent_procedures '
                f'WHERE brain_id=? AND id IN ({placeholders})',
                (brain_id, *procedure_ids),
            )
        }
    if set(found) != set(procedure_ids):
        raise PermissionError('export_procedure_unavailable')
    chosen = [
        {'agent_slug': found[procedure_id]['agent_slug'], 'text': found[procedure_id]['text']}
        for procedure_id in procedure_ids
    ]
    return export_package(chosen, {'naota': str(version)}, [])


class Imports(_SchemaLedger):
    """Keeps the items of an untrusted package as untested candidates; nothing gets applied or
    granted."""

    _WRONG_ASSETS = 'concrete_import_assets_required'
    _UNAVAILABLE = 'imports_unavailable'

    def stage(self, principal, package, *, event_key: str) -> list:
        brain_id = IM._brain(principal)
        candidates = import_package(package)
        self._require_schema()
        package_hash = package['package_hash']
        payload = {'package_hash': package_hash}
        with _writer(self.store) as connection:
            earlier = self.assets._replay(connection, brain_id, event_key, 'import', payload)
            if earlier is not None:
                return earlier['items']
            for position, candidate in enumerate(candidates):
                connection.execute(
                    'INSERT OR IGNORE INTO improvement_imports VALUES(?,?,?,?,?,?,?)',
                    (
                        'iim_' + secrets.token_hex(16),
                        brain_id,
                        package_hash,
                        position,
                        IM._json(candidate),
                        principal.by,
                        self.clock(),
                    ),
                )
            self.assets._event(
                connection, principal, event_key, 'import', payload, {'items': candidates}
            )
            return candidates

    def list(self, principal) -> list:
        brain_id = IM._brain(principal)
        stored = self._read_rows(
            'SELECT * FROM improvement_imports WHERE brain_id=? ORDER BY created_at DESC LIMIT 50',
            (brain_id,),
        )
        return [
            {
                **json.loads(entry['item_json']),
                'import_id': entry['id'],
                'package_hash': entry['package_hash'],
            }
            for entry in stored
        ]
