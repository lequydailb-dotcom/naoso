"""Canary rollout of an improved skill (M3): partial share, owner verdicts,
monitoring, promotion and grants that open canaries automatically.

A canary is an M2E activation that only reaches part of the traffic. Every
assistant chat session is hashed with the canary salt into a bucket from 0 to
99; buckets under the allocation get the candidate, the rest keep the
canonical skill, so one conversation never switches arms.

Only explicit owner verdicts ("Đạt" / "Chưa đạt") on recorded exposures of
either arm are counted. Emoji reactions express a mood, not acceptance, and are
ignored. Observation is enough after 7 days AND 10 canary verdicts; before that
the canary reports insufficient_observation and time alone never promotes it.
Failing verdicts in two separate canary sessions suspend the activation at once
(the canonical skill is the earlier compatible version).

Tests may drive these rules with a fake clock; that checks the logic only and
never stands in for a real observation window.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import time
from contextlib import closing
from typing import Callable

import improvement_store as IM
from improvement_activation import Activations, apply_evidence, scope_hash, selector

MIN_DAYS = 7
MIN_CANARY_VERDICTS = 10
FAIL_SESSIONS_TO_SUSPEND = 2
DEFAULT_ALLOCATION = 10

_ACTIVATION_ID = re.compile(r'iac_[0-9a-f]{32}')
_GRANT_ID = re.compile(r'ias_[0-9a-f]{32}')
_REPORT_ID = re.compile(r'icr_[0-9a-f]{32}')
_DAY_SECONDS = 86400
# Auto-scope grants arrived with schema version 12.
_GRANTS_SCHEMA = 12

_CANARY_FIELDS = ('activation_id', 'allocation_pct', 'started_at', 'state', 'reason', 'generation')
_GRANT_FIELDS = (
    'target_id',
    'scope_hash',
    'surface',
    'allocation_pct',
    'status',
    'generation',
    'granted_at',
    'revoked_at',
)

_CANARY_WITH_ACTIVATION = (
    'SELECT c.*, a.state AS activation_state, a.generation AS activation_generation'
    ' FROM improvement_canaries AS c'
    ' JOIN improvement_activations AS a'
    ' ON a.id = c.activation_id AND a.brain_id = c.brain_id'
    ' WHERE c.activation_id = ? AND c.brain_id = ?'
)
_ARMS_SEEN = 'SELECT arm FROM improvement_canary_exposures WHERE activation_id = ? AND brain_id = ?'
_VERDICTS_WITH_ARM = (
    'SELECT v.session_id, v.message_id, v.verdict, e.arm'
    ' FROM improvement_canary_verdicts AS v'
    ' JOIN improvement_canary_exposures AS e'
    ' ON e.activation_id = v.activation_id AND e.session_id = v.session_id'
    ' AND e.message_id = v.message_id'
    ' WHERE v.activation_id = ? AND v.brain_id = ?'
)
_RECENT_EXPOSURES = (
    'SELECT e.session_id, e.message_id, e.arm, e.at, v.verdict'
    ' FROM improvement_canary_exposures AS e'
    ' LEFT JOIN improvement_canary_verdicts AS v'
    ' ON v.activation_id = e.activation_id AND v.session_id = e.session_id'
    ' AND v.message_id = e.message_id'
    ' WHERE e.activation_id = ? AND e.brain_id = ?'
    ' ORDER BY (v.verdict IS NULL) DESC, e.at DESC LIMIT 100'
)
_REPORT_WITH_COMPARISON = (
    'SELECT r.report_hash, r.blob_hash, c.kind, c.ordinal, c.experiment_id'
    ' FROM improvement_comparison_reports AS r'
    ' JOIN improvement_comparisons AS c ON c.id = r.comparison_id AND c.brain_id = r.brain_id'
    ' WHERE r.id = ? AND r.brain_id = ?'
)
_FINAL_REPORT_ARM = (
    'SELECT r.id, c.experiment_id, c.ordinal, c.kind'
    ' FROM improvement_comparison_reports AS r'
    ' JOIN improvement_comparisons AS c ON c.id = r.comparison_id AND c.brain_id = r.brain_id'
    ' WHERE r.id = ? AND r.brain_id = ?'
)
_ACTIVE_GRANTS = (
    'SELECT * FROM improvement_auto_scopes'
    " WHERE brain_id = ? AND target_id = ? AND status = 'active'"
)


def bucket(salt: str, session_id: str) -> int:
    digest = hashlib.sha256((salt + ':' + session_id).encode('utf-8')).digest()
    return int.from_bytes(digest[:4], 'big') % 100


def arm(allocation_pct: int, salt: str, session_id: str) -> str:
    if not session_id:
        return 'control'
    return 'canary' if bucket(salt, session_id) < allocation_pct else 'control'


def allocation(value) -> int:
    valid = type(value) is int and 1 <= value <= 99
    if not valid:
        raise ValueError('invalid_canary_allocation')
    return value


def observation(exposures: list, verdicts: list, *, started_at: float, now: float) -> dict:
    """Count exposures and verdicts per arm; a verdict row carries session_id,
    message_id, arm and verdict. Pure function."""
    tally = {'canary': {'exposures': 0, 'pass': 0, 'fail': 0}}
    tally['control'] = {'exposures': 0, 'pass': 0, 'fail': 0}
    for seen in exposures:
        tally[seen['arm']]['exposures'] += 1
    failing = set()
    for vote in verdicts:
        side, outcome = vote['arm'], vote['verdict']
        tally[side][outcome] += 1
        if side == 'canary' and outcome == 'fail':
            failing.add(vote['session_id'])
    elapsed = max(0.0, (now - started_at) / _DAY_SECONDS)
    canary_votes = tally['canary']['pass'] + tally['canary']['fail']
    enough = elapsed >= MIN_DAYS and canary_votes >= MIN_CANARY_VERDICTS
    return {
        'days': round(elapsed, 3),
        'arms': tally,
        'canary_fail_sessions': len(failing),
        'sufficient': enough,
        'required': {'days': MIN_DAYS, 'canary_verdicts': MIN_CANARY_VERDICTS},
    }


def wilson(successes: int, trials: int, z: float = 1.96):
    """Wilson score interval for a success share, rounded to 4 places."""
    if trials <= 0:
        return None
    share = successes / trials
    z2 = z * z
    scale = 1 + z2 / trials
    middle = (share + z2 / (2 * trials)) / scale
    spread = z * math.sqrt(share * (1 - share) / trials + z2 / (4 * trials * trials)) / scale
    low = max(0.0, middle - spread)
    high = min(1.0, middle + spread)
    return [round(low, 4), round(high, 4)]


def _conclusion_label(summary: dict, kind: str, decisive: int) -> str:
    if summary.get('mechanical_verdict') == 'rejected':
        return 'worse'
    if kind == 'final' and (summary.get('pilot') or {}).get('numeric_gate') is True:
        return 'improved_in_scope'
    if summary.get('complete') and decisive == 0:
        return 'equivalent'
    return 'insufficient_evidence'


def pilot_conclusion(summary: dict, kind: str) -> dict:
    """What one comparison summary honestly says for this business (spec 24.3)."""
    section = 'qualification' if kind == 'final' else 'tuning'
    counts = summary.get('outcomes', {}).get(section, {})
    won = counts.get('win', 0)
    lost = counts.get('loss', 0)
    decisive = won + lost
    return {
        'conclusion': _conclusion_label(summary, kind, decisive),
        'kind': kind,
        'discordant': decisive,
        'wins': won,
        'losses': lost,
        'ties': counts.get('tie', 0),
        'unknown': counts.get('unknown', 0),
        'win_rate_interval': wilson(won, decisive),
        'p_value': (summary.get('statistics') or {}).get('p_value'),
        'business_eligibility': 'unverified',
    }


def _read_report(assets, brain, blob_hash) -> dict:
    return json.loads(assets.blobs.read(brain, blob_hash).decode('utf-8'))


class Canaries:
    def __init__(self, activations: Activations, *, clock: Callable[[], float] = time.time):
        if type(activations) is not Activations:
            raise TypeError('concrete_activations_required')
        self.activations = activations
        self.assets = activations.assets
        self.store = activations.store
        self.clock = clock

    # Reading ----------------------------------------------------------------

    def _row(self, connection, brain, activation_id):
        well_formed = type(activation_id) is str and _ACTIVATION_ID.fullmatch(activation_id)
        if not well_formed:
            raise ValueError('invalid_activation')
        found = connection.execute(_CANARY_WITH_ACTIVATION, (activation_id, brain)).fetchone()
        if found is None:
            raise PermissionError('canary_unavailable')
        return found

    def _observe(self, connection, brain, row) -> dict:
        key = (row['activation_id'], brain)
        seen = [dict(r) for r in connection.execute(_ARMS_SEEN, key).fetchall()]
        votes = [dict(r) for r in connection.execute(_VERDICTS_WITH_ARM, key).fetchall()]
        return observation(seen, votes, started_at=row['started_at'], now=self.clock())

    def _replayed(self, connection, brain, event_key, kind, payload):
        return self.assets._replay(connection, brain, event_key, kind, payload)

    def summary(self, principal, activation_id: str) -> dict:
        brain = IM._brain(principal)
        with closing(self.store._conn()) as connection:
            current = self._row(connection, brain, activation_id)
            out = {name: current[name] for name in _CANARY_FIELDS}
            out['activation_state'] = current['activation_state']
            out['observation'] = self._observe(connection, brain, current)
            recent = connection.execute(_RECENT_EXPOSURES, (activation_id, brain))
            out['exposures'] = [dict(r) for r in recent]
        return out

    def pilot_report(self, principal, report_id: str) -> dict:
        """The honest per-business conclusion of one published comparison report (spec 24.3)."""
        brain = IM._brain(principal)
        if type(report_id) is not str or _REPORT_ID.fullmatch(report_id) is None:
            raise ValueError('invalid_report')
        with closing(self.store._conn()) as connection:
            meta = connection.execute(_REPORT_WITH_COMPARISON, (report_id, brain)).fetchone()
        if meta is None:
            raise PermissionError('report_unavailable')
        document = _read_report(self.assets, brain, meta['blob_hash'])
        if IM._hash(document) != meta['report_hash']:
            raise IM.ConflictError('report_changed')
        verdict_part = pilot_conclusion(document['summary'], meta['kind'])
        out = {
            'report_id': report_id,
            'experiment_id': meta['experiment_id'],
            'ordinal': meta['ordinal'],
        }
        out.update(verdict_part)
        out['evidence_class'] = document['summary'].get('evidence_class')
        return out

    # Owner verdicts and monitoring -------------------------------------------

    @staticmethod
    def _check_verdict_input(session_id, message_id, verdict, reason) -> None:
        good_verdict = verdict in ('pass', 'fail')
        good_message = type(message_id) is int and message_id > 0
        good_session = type(session_id) is str and 0 < len(session_id) <= 200
        good_reason = type(reason) is str and len(reason) <= 500
        if not (good_verdict and good_message and good_session and good_reason):
            raise ValueError('invalid_canary_verdict')

    def _suspend(self, connection, brain, activation_id) -> None:
        """Pull the candidate immediately after a regression."""
        stamp = self.clock()
        connection.execute(
            'UPDATE improvement_activations'
            " SET state = 'suspended', reason = 'canary_regression',"
            ' generation = generation + 1, updated_at = ?'
            " WHERE id = ? AND brain_id = ? AND state = 'active'",
            (stamp, activation_id, brain),
        )
        connection.execute(
            'UPDATE improvement_canaries'
            " SET state = 'ended', reason = 'canary_regression',"
            ' generation = generation + 1, updated_at = ?'
            ' WHERE activation_id = ? AND brain_id = ?',
            (stamp, activation_id, brain),
        )

    def verdict(
        self,
        principal,
        activation_id: str,
        session_id: str,
        message_id: int,
        verdict: str,
        *,
        reason: str = '',
        event_key: str,
    ) -> dict:
        brain = IM._brain(principal)
        self._check_verdict_input(session_id, message_id, verdict, reason)
        request = {
            'activation_id': activation_id,
            'session_id': session_id,
            'message_id': message_id,
            'verdict': verdict,
            'reason': reason,
        }
        with self.store._Tx(self.store) as connection:
            earlier = self._replayed(connection, brain, event_key, 'canary_verdict', request)
            if earlier is not None:
                return earlier
            current = self._row(connection, brain, activation_id)
            running = current['state'] == 'canary' and current['activation_state'] == 'active'
            if not running:
                raise IM.ConflictError('canary_not_running')
            message_key = (activation_id, session_id, message_id)
            shown = connection.execute(
                'SELECT arm FROM improvement_canary_exposures'
                ' WHERE activation_id = ? AND brain_id = ? AND session_id = ? AND message_id = ?',
                (activation_id, brain, session_id, message_id),
            ).fetchone()
            if shown is None:
                raise PermissionError('canary_exposure_unavailable')
            already = connection.execute(
                'SELECT 1 FROM improvement_canary_verdicts'
                ' WHERE activation_id = ? AND session_id = ? AND message_id = ?',
                message_key,
            ).fetchone()
            if already:
                raise IM.ConflictError('canary_verdict_recorded')
            connection.execute(
                'INSERT INTO improvement_canary_verdicts VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    activation_id,
                    brain,
                    session_id,
                    message_id,
                    verdict,
                    reason,
                    principal.by,
                    self.clock(),
                ),
            )
            counted = self._observe(connection, brain, current)
            # The row was checked as running above, so only the failing
            # session count decides: two separate sessions stop the candidate.
            stop_now = counted['canary_fail_sessions'] >= FAIL_SESSIONS_TO_SUSPEND
            if stop_now:
                self._suspend(connection, brain, activation_id)
            outcome = {
                'activation_id': activation_id,
                'arm': shown['arm'],
                'verdict': verdict,
                'suspended': stop_now,
                'observation': counted,
            }
            self.assets._event(connection, principal, event_key, 'canary_verdict', request, outcome)
            return outcome

    # Promotion ----------------------------------------------------------------

    def promote(
        self, principal, activation_id: str, *, expected_generation: int, event_key: str
    ) -> dict:
        from pathlib import Path

        import skill_router as SR
        from improvement_activation import _file_identity, _slug

        brain = IM._brain(principal)
        if type(expected_generation) is not int or expected_generation < 1:
            raise ValueError('invalid_canary_generation')
        request = {'activation_id': activation_id, 'expected_generation': expected_generation}
        acts = self.activations

        # First pass, read only: collect the evidence the promotion rests on.
        with closing(self.store._conn()) as connection:
            earlier = self._replayed(connection, brain, event_key, 'canary_promote', request)
            if earlier is not None:
                return earlier
            self._row(connection, brain, activation_id)
            record = connection.execute(
                'SELECT * FROM improvement_activations WHERE id = ?', (activation_id,)
            ).fetchone()
            candidate = {'id': record['candidate_id'], 'experiment_id': record['experiment_id']}
            evidence_refs = acts._report_refs(connection, brain, candidate)
            apply_evidence(acts._reports(connection, brain, candidate))
        skill_slug = _slug(record['canonical_ref'])
        before = SR.read_skill_asset(Path(brain), skill_slug)

        # Second pass, in a transaction: confirm nothing moved, then promote.
        with self.store._Tx(self.store) as connection:
            earlier = self._replayed(connection, brain, event_key, 'canary_promote', request)
            if earlier is not None:
                return earlier
            current = self._row(connection, brain, activation_id)
            if current['generation'] != expected_generation:
                raise IM.ConflictError('stale_canary')
            if current['state'] != 'canary' or current['activation_state'] != 'active':
                raise IM.ConflictError('canary_not_running')
            counted = self._observe(connection, brain, current)
            if not counted['sufficient']:
                raise PermissionError('canary_insufficient_observation')
            target = self.assets._target(connection, brain, record['target_id'])
            after = SR.read_skill_asset(Path(brain), skill_slug)
            base_hash = record['base_hash']
            still_valid = (
                acts._authority_active(connection, brain, record['candidate_id'])
                and acts._report_refs(connection, brain, candidate) == evidence_refs
                and not acts._selection_refuses(connection, brain, candidate)
                and target['status'] == 'live'
                and before is not None
                and after is not None
                and before.content_hash == base_hash
                and after.content_hash == base_hash
                and _file_identity(brain, record['canonical_ref']) == target['identity']
            )
            if not still_valid:
                raise IM.ConflictError('activation_basis_changed')
            connection.execute(
                'UPDATE improvement_canaries'
                " SET state = 'promoted', reason = 'owner_promote',"
                ' generation = generation + 1, updated_at = ?'
                ' WHERE activation_id = ? AND brain_id = ?',
                (self.clock(), activation_id, brain),
            )
            outcome = {
                'activation_id': activation_id,
                'state': 'promoted',
                'generation': expected_generation + 1,
                'observation': counted,
            }
            self.assets._event(connection, principal, event_key, 'canary_promote', request, outcome)
            return outcome

    # Grants that open canaries automatically -----------------------------------

    def _grants_supported(self) -> bool:
        return IM._schema_version(self.store) >= _GRANTS_SCHEMA

    def grants(self, principal, *, target_id: str | None = None) -> list:
        brain = IM._brain(principal)
        if not self._grants_supported():
            return []
        sql = 'SELECT * FROM improvement_auto_scopes WHERE brain_id = ?'
        params = [brain]
        if target_id is not None:
            sql += ' AND target_id = ?'
            params.append(target_id)
        sql += ' ORDER BY granted_at DESC LIMIT 100'
        with closing(self.store._conn()) as connection:
            found = connection.execute(sql, params).fetchall()
        listing = []
        for entry in found:
            item = {name: entry[name] for name in _GRANT_FIELDS}
            item['grant_id'] = entry['id']
            item['selector'] = json.loads(entry['selector_json'])
            listing.append(item)
        return listing

    def grant(
        self, principal, target_id: str, agent_slug: str, allocation_pct: int, *, event_key: str
    ) -> dict:
        import skill_router as SR

        brain = IM._brain(principal)
        allocation(allocation_pct)
        if type(agent_slug) is not str or not SR.valid_file_slug(agent_slug):
            raise ValueError('invalid_activation_agent')
        request = {
            'target_id': target_id,
            'agent_slug': agent_slug,
            'allocation_pct': allocation_pct,
        }
        IM.ensure(self.store)
        with closing(self.store._conn()) as connection:
            earlier = self._replayed(connection, brain, event_key, 'auto_scope_grant', request)
            if earlier is not None:
                return earlier
            target = self.assets._target(connection, brain, target_id)
            if target['kind'] != 'skill' or target['status'] != 'live':
                raise PermissionError('target_unavailable')
        identity = str(self.activations.agent_key(brain, agent_slug) or '')
        picked = selector(identity, agent_slug)
        scope = scope_hash(identity)
        with self.store._Tx(self.store) as connection:
            earlier = self._replayed(connection, brain, event_key, 'auto_scope_grant', request)
            if earlier is not None:
                return earlier
            duplicate = connection.execute(
                'SELECT 1 FROM improvement_auto_scopes'
                " WHERE brain_id = ? AND target_id = ? AND scope_hash = ? AND status = 'active'",
                (brain, target_id, scope),
            ).fetchone()
            if duplicate:
                raise IM.ConflictError('auto_scope_exists')
            new_id = 'ias_' + secrets.token_hex(16)
            stored = (
                new_id,
                brain,
                target_id,
                scope,
                IM._json(picked),
                'skill_body',
                allocation_pct,
                'active',
                1,
                principal.by,
                self.clock(),
                None,
            )
            connection.execute(
                'INSERT INTO improvement_auto_scopes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                stored,
            )
            outcome = {
                'grant_id': new_id,
                'target_id': target_id,
                'scope_hash': scope,
                'selector': picked,
                'allocation_pct': allocation_pct,
                'status': 'active',
                'generation': 1,
            }
            self.assets._event(
                connection, principal, event_key, 'auto_scope_grant', request, outcome
            )
            return outcome

    def revoke_grant(
        self, principal, grant_id: str, *, expected_generation: int, event_key: str
    ) -> dict:
        brain = IM._brain(principal)
        well_formed = type(grant_id) is str and _GRANT_ID.fullmatch(grant_id) is not None
        if not well_formed or expected_generation != 1:
            raise ValueError('invalid_auto_scope')
        request = {'grant_id': grant_id, 'expected_generation': expected_generation}
        with self.store._Tx(self.store) as connection:
            earlier = self._replayed(connection, brain, event_key, 'auto_scope_revoke', request)
            if earlier is not None:
                return earlier
            touched = connection.execute(
                'UPDATE improvement_auto_scopes'
                " SET status = 'revoked', generation = 2, revoked_at = ?"
                " WHERE id = ? AND brain_id = ? AND status = 'active'",
                (self.clock(), grant_id, brain),
            ).rowcount
            if not touched:
                raise IM.ConflictError('auto_scope_not_active')
            # Revoking stops future automatic canaries; ones already opened by
            # this grant keep running (spec 18.2).
            outcome = {'grant_id': grant_id, 'status': 'revoked', 'generation': 2}
            self.assets._event(
                connection, principal, event_key, 'auto_scope_revoke', request, outcome
            )
            return outcome

    def auto_apply_for_report(self, principal, report_id: str) -> list:
        """Once a final report is out, open a canary in every granted scope, but
        only when the candidate qualified."""
        brain = IM._brain(principal)
        if not self._grants_supported():
            return []
        with closing(self.store._conn()) as connection:
            meta = connection.execute(_FINAL_REPORT_ARM, (report_id, brain)).fetchone()
            if meta is None or meta['kind'] != 'final':
                return []
            if not self._report_qualifies(brain, report_id):
                return []
            winner = connection.execute(
                'SELECT candidate_id FROM improvement_experiment_arms'
                ' WHERE experiment_id = ? AND brain_id = ? AND ordinal = ?',
                (meta['experiment_id'], brain, meta['ordinal']),
            ).fetchone()
            if winner is None:
                return []
            candidate = connection.execute(
                'SELECT * FROM improvement_skill_candidates WHERE id = ? AND brain_id = ?',
                (winner['candidate_id'], brain),
            ).fetchone()
            try:
                level, _detail = apply_evidence(
                    self.activations._reports(connection, brain, candidate)
                )
            except PermissionError:
                return []
            if level != 'qualified':
                return []
        return self.open_granted(principal, candidate)

    def _report_qualifies(self, brain, report_id) -> bool:
        """The report just published must itself be an eligible final that
        passed the numeric gate."""
        with closing(self.store._conn()) as connection:
            meta = connection.execute(
                'SELECT report_hash, blob_hash FROM improvement_comparison_reports'
                ' WHERE id = ? AND brain_id = ?',
                (report_id, brain),
            ).fetchone()
        if meta is None:
            return False
        document = _read_report(self.assets, brain, meta['blob_hash'])
        if IM._hash(document) != meta['report_hash']:
            return False
        summary = document.get('summary') or {}
        if summary.get('mechanical_verdict') != 'eligible':
            return False
        return (summary.get('pilot') or {}).get('numeric_gate') is True

    def open_granted(self, principal, candidate) -> list:
        """Open the granted canaries of one qualified candidate (the caller has
        already checked its evidence)."""
        brain = IM._brain(principal)
        with closing(self.store._conn()) as connection:
            scopes = connection.execute(_ACTIVE_GRANTS, (brain, candidate['target_id'])).fetchall()
        results = []
        for scope in scopes:
            agent = json.loads(scope['selector_json']).get('agent_slug') or ''
            try:
                identity = str(self.activations.agent_key(brain, agent) or '')
                if scope_hash(identity) != scope['scope_hash']:
                    raise IM.ConflictError('auto_scope_identity_changed')
                applied = self.activations.apply(
                    principal,
                    candidate['id'],
                    agent,
                    event_key='auto-canary:%s:%s' % (scope['id'], candidate['id']),
                    allocation_pct=scope['allocation_pct'],
                )
            except (PermissionError, ValueError, IM.ConflictError) as problem:
                results.append({'grant_id': scope['id'], 'skipped': str(problem)})
            else:
                results.append(applied)
        return results
