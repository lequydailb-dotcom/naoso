"""Owner-applied skill overlays (M2E): one candidate, one assistant chat, resolved when read.

What the owner applies is the exact byte content of an authorized skill candidate, and it only
reaches one place: that assistant's own chat (`dm:<agent_key>`). The canonical SKILL.md on disk is
never rewritten. The table `improvement_activations` holds a pointer, and the content is the
candidate's encrypted blob addressed by hash, so a committed pointer never meets partial bytes.

`effective_skill_asset` hands out the overlay only while every condition still holds: the turn is
that assistant's dashboard chat, the caller is an in-process engine (CLI engines also load
`.claude/skills` by themselves, which an overlay cannot reach), the target is live, the owner's
exact-diff grant is active, and the canonical file still carries the bytes the candidate started
from. Anything else gets the canonical skill, and `reconcile` writes the suspension down later.
A skill that was disabled or deleted is never brought back through an overlay.

Evidence: `qualified` needs a final comparison that cleared the pinned numeric gate; everything
else is `manual_trial`, shown in the UI as an unproven manual try. A candidate that any
comparison rejected is refused outright.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import re
import secrets
import sqlite3
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Callable

import improvement_store as IM
from improvement_blobs import AssetUnavailable

SELECTOR_CONTEXT = 'dm'
SUSPEND_REASONS = (
    'canonical_changed',
    'source_unavailable',
    'authority_revoked',
    'target_retired',
    'candidate_rejected',
)

_AGENT_KEY_PATTERN = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}')
_ACTIVATION_ID = re.compile(r'iac_[0-9a-f]{32}')
_SKILL_PATH = re.compile(r'skills/([a-z0-9][a-z0-9_-]{0,127})/SKILL\.md')
_CANDIDATE_ID = re.compile(r'[A-Za-z0-9_.:-]{1,128}')

# Columns copied straight from an activation row into its public view.
_PUBLIC_COLUMNS = (
    'target_id',
    'candidate_id',
    'experiment_id',
    'canonical_ref',
    'base_hash',
    'content_hash',
    'scope_hash',
    'evidence_level',
    'state',
    'reason',
    'generation',
    'created_at',
    'updated_at',
)

_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?"

_ARM_REPORTS = (
    'SELECT r.id,r.report_hash,r.blob_hash,c.kind FROM improvement_comparison_reports r '
    'JOIN improvement_comparisons c ON c.id=r.comparison_id AND c.brain_id=r.brain_id '
    'WHERE r.brain_id=? AND c.experiment_id=? AND c.ordinal=? ORDER BY r.created_at,r.id'
)
_ARM_REPORT_HASHES = (
    'SELECT r.id,r.report_hash FROM improvement_comparison_reports r '
    'JOIN improvement_comparisons c ON c.id=r.comparison_id AND c.brain_id=r.brain_id '
    'JOIN improvement_experiment_arms a ON a.experiment_id=c.experiment_id AND a.brain_id=c.brain_id '
    'AND a.ordinal=c.ordinal WHERE r.brain_id=? AND a.candidate_id=? ORDER BY r.id'
)
_SELECTION = (
    'SELECT s.choice,a.candidate_id FROM improvement_experiment_selections s '
    'LEFT JOIN improvement_experiment_arms a ON a.experiment_id=s.experiment_id AND a.brain_id=s.brain_id '
    'AND a.ordinal=s.ordinal WHERE s.experiment_id=? AND s.brain_id=?'
)
_ACTIVE_GRANT = (
    'SELECT 1 FROM improvement_candidate_authorities a JOIN improvement_candidate_authority_grants g '
    'ON g.authority_id=a.id AND g.brain_id=a.brain_id WHERE a.brain_id=? AND a.candidate_id=? '
    "AND a.kind='exact_diff' AND g.status='active'"
)
_SUSPEND = (
    "UPDATE improvement_activations SET state='suspended',reason=?,generation=generation+1,"
    "updated_at=? WHERE id=? AND brain_id=? AND state='active' AND generation=?"
)
_LIVE_OVERLAY = (
    'SELECT a.*,t.identity FROM improvement_activations a JOIN improvement_targets t '
    'ON t.id=a.target_id AND t.brain_id=a.brain_id WHERE a.brain_id=? AND a.canonical_ref=? '
    "AND a.scope_hash=? AND t.status='live' AND a.state='active' AND EXISTS("
    'SELECT 1 FROM improvement_candidate_authorities c JOIN improvement_candidate_authority_grants g '
    'ON g.authority_id=c.id AND g.brain_id=c.brain_id WHERE c.brain_id=a.brain_id '
    "AND c.candidate_id=a.candidate_id AND c.kind='exact_diff' AND g.status='active')"
)
_EXPOSURE_INSERT = 'INSERT OR IGNORE INTO improvement_canary_exposures VALUES(?,?,?,?,?,?,?)'


def _skills():
    """skill_router, loaded on first use rather than at import time (it pulls in much more)."""
    import skill_router

    return skill_router


def selector(agent_key: str, agent_slug: str = '') -> dict:
    """The stored description of the chat an activation targets."""
    if type(agent_key) is not str or not _AGENT_KEY_PATTERN.fullmatch(agent_key):
        raise ValueError('invalid_activation_agent')
    slug_label = str(agent_slug or '')
    return dict(context=SELECTOR_CONTEXT, agent_key=agent_key, agent_slug=slug_label[:128])


def scope_hash(agent_key: str) -> str:
    """Hash of who the overlay is for. Only the assistant key counts, never the display slug."""
    checked = selector(agent_key)
    return IM._hash({'context': SELECTOR_CONTEXT, 'agent_key': checked['agent_key']})


def _passes_numeric_gate(row, summary) -> bool:
    if row['kind'] != 'final' or summary.get('mechanical_verdict') != 'eligible':
        return False
    pilot = summary.get('pilot') or {}
    return pilot.get('numeric_gate') is True


def apply_evidence(reports: list) -> tuple[str, dict]:
    """Decide the evidence level of one candidate arm from report summaries the host read.

    Raises PermissionError as soon as any report rejected the candidate."""
    summaries = []
    qualified = False
    for report in reports:
        summary = report['summary']
        verdict = summary.get('mechanical_verdict')
        summaries.append(
            {
                'report_id': report['report_id'],
                'kind': report['kind'],
                'mechanical_verdict': verdict,
                'complete': bool(summary.get('complete')),
            }
        )
        if verdict == 'rejected':
            raise PermissionError('candidate_rejected_by_evidence')
        if _passes_numeric_gate(report, summary):
            qualified = True
    # Whether the change is good for the business stays the owner's call; a gate never says so.
    evidence = {'reports': summaries, 'business_eligibility': 'unverified'}
    return ('qualified' if qualified else 'manual_trial'), evidence


def _table_present(db, name: str) -> bool:
    return db.execute(_TABLE_EXISTS, (name,)).fetchone() is not None


def _activation_table_exists(db) -> bool:
    return _table_present(db, 'improvement_activations')


def _canary_state(db, activation_id):
    """The canary row tied to an activation, or None (also when that table does not exist yet)."""
    if not _table_present(db, 'improvement_canaries'):
        return None
    found = db.execute(
        'SELECT allocation_pct,started_at,state,reason,generation FROM improvement_canaries '
        'WHERE activation_id=?',
        (activation_id,),
    ).fetchone()
    if found is None:
        return None
    return dict(found)


def _close_canary(db, brain_id, activation_id, reason, now):
    if not _table_present(db, 'improvement_canaries'):
        return
    db.execute(
        "UPDATE improvement_canaries SET state='ended',reason=?,generation=generation+1,"
        "updated_at=? WHERE activation_id=? AND brain_id=? AND state='canary'",
        (reason, now, activation_id, brain_id),
    )


def _activation_view(row) -> dict:
    view = dict(zip(_PUBLIC_COLUMNS, (row[column] for column in _PUBLIC_COLUMNS)))
    view.update(
        activation_id=row['id'],
        selector=json.loads(row['selector_json']),
        evidence=json.loads(row['evidence_json']),
    )
    return view


def _slug(canonical_ref: str) -> str:
    """Skill folder name of a supported target path; anything else is refused."""
    parsed = _SKILL_PATH.fullmatch(canonical_ref or '')
    if parsed is None:
        raise PermissionError('activation_target_unsupported')
    return parsed.group(1)


def _file_identity(root, canonical_ref: str) -> str:
    """Device and inode digest, the same one improvement_assets.capture_source records, so a file
    that was deleted and created again counts as a different target."""
    stat = Path(root, canonical_ref).stat()
    marker = ':' + str(stat.st_dev) + ':' + str(stat.st_ino)
    return hashlib.sha256(marker.encode('utf-8')).hexdigest()


def _source_gone(root, slug: str) -> bool:
    """True only for a lasting absence: a disabled marker, or no canonical file at all.

    A read that fails for a moment (an editor mid-save, a Windows lock) proves nothing."""
    skills = Path(root) / 'skills'
    if (skills / '.disabled' / slug / 'SKILL.md').is_file():
        return True
    return not (skills / slug / 'SKILL.md').exists()


def _read_only(db_path: Path):
    uri = db_path.resolve().as_uri() + '?mode=ro'
    return sqlite3.connect(uri, uri=True, timeout=5)


class Activations:
    """Owner commands on activation pointers. Each write checks state first (compare and set)
    and replays the stored answer when the same event key comes again."""

    def __init__(
        self,
        assets,
        *,
        agent_key: Callable[[str, str], str],
        clock: Callable[[], float] = time.time,
    ):
        if type(assets) is not IM.ImprovementStore:
            raise TypeError('concrete_activation_assets_required')
        self.assets = assets
        self.store = assets.store
        self.blobs = assets.blobs
        self.agent_key = agent_key
        self.clock = clock

    def _schema_ready(self) -> bool:
        return IM._schema_version(self.store) >= 11

    def _fetch_activation(self, db, activation_id):
        return db.execute(
            'SELECT * FROM improvement_activations WHERE id=?', (activation_id,)
        ).fetchone()

    # Reading

    def list(self, principal, *, target_id: str | None = None) -> list:
        brain_id = IM._brain(principal)
        if not self._schema_ready():
            return []
        by_target = target_id is not None
        params = [brain_id, str(target_id)] if by_target else [brain_id]
        sql = (
            'SELECT * FROM improvement_activations WHERE brain_id=?'
            + (' AND target_id=?' if by_target else '')
            + ' ORDER BY created_at DESC,id DESC LIMIT 200'
        )
        with closing(self.store._conn()) as db:
            found = db.execute(sql, params).fetchall()
            return [
                dict(_activation_view(row), canary=_canary_state(db, row['id'])) for row in found
            ]

    def _reports(self, db, brain_id, candidate) -> list:
        """Every published report of the candidate's arm, decrypted and checked against its hash."""
        arm_row = db.execute(
            'SELECT ordinal FROM improvement_experiment_arms WHERE brain_id=? AND candidate_id=?',
            (brain_id, candidate['id']),
        ).fetchone()
        if arm_row is None:
            return []
        params = (brain_id, candidate['experiment_id'], arm_row['ordinal'])
        loaded = []
        for ref in db.execute(_ARM_REPORTS, params).fetchall():
            report = json.loads(self.blobs.read(brain_id, ref['blob_hash']).decode('utf-8'))
            if ref['report_hash'] != IM._hash(report):
                raise AssetUnavailable('activation_report_changed')
            loaded.append(dict(report_id=ref['id'], kind=ref['kind'], summary=report['summary']))
        return loaded

    @staticmethod
    def _report_refs(db, brain_id, candidate) -> list:
        """(id, hash) pairs of the arm's reports: SQL only, cheap enough to repeat in a write."""
        found = db.execute(_ARM_REPORT_HASHES, (brain_id, candidate['id']))
        return list(map(tuple, found))

    @staticmethod
    def _selection_refuses(db, brain_id, candidate) -> bool:
        """True when the owner already settled the experiment on something else
        (keeping the base, or the other arm)."""
        chosen = db.execute(_SELECTION, (candidate['experiment_id'], brain_id)).fetchone()
        if chosen is None:
            return False
        return chosen['choice'] != 'candidate' or chosen['candidate_id'] != candidate['id']

    @staticmethod
    def _authority_active(db, brain_id, candidate_id) -> bool:
        return db.execute(_ACTIVE_GRANT, (brain_id, candidate_id)).fetchone() is not None

    # Writing

    def apply(
        self,
        principal,
        candidate_id: str,
        agent_slug: str,
        *,
        event_key: str,
        allocation_pct: int | None = None,
    ) -> dict:
        """Turn the candidate on for one assistant's chat.

        `allocation_pct` (1 to 99) makes it an M3 canary: that share of the assistant's chat
        sessions gets the candidate and the remaining sessions form the control group."""
        SR = _skills()
        brain_id = IM._brain(principal)
        if type(candidate_id) is not str or not _CANDIDATE_ID.fullmatch(candidate_id):
            raise ValueError('invalid_candidate')
        if not (type(agent_slug) is str and SR.valid_file_slug(agent_slug)):
            raise ValueError('invalid_activation_agent')
        canary = allocation_pct is not None
        if canary and not (type(allocation_pct) is int and 1 <= allocation_pct <= 99):
            raise ValueError('invalid_canary_allocation')
        payload = {'candidate_id': candidate_id, 'agent_slug': agent_slug}
        if canary:
            payload['allocation_pct'] = allocation_pct
        IM.ensure(self.store)

        # First pass, read only: everything that can be refused cheaply.
        with closing(self.store._conn()) as db:
            earlier = self.assets._replay(db, brain_id, event_key, 'activation_apply', payload)
            if earlier is not None:
                return earlier
            self._require_enabled(db, brain_id)
            candidate = db.execute(
                'SELECT * FROM improvement_skill_candidates WHERE id=? AND brain_id=?',
                (candidate_id, brain_id),
            ).fetchone()
            if candidate is None:
                raise PermissionError('candidate_unavailable')
            if candidate['base_hash'] == candidate['content_hash']:
                raise ValueError('keep_base_not_applicable')
            if not self._authority_active(db, brain_id, candidate_id):
                raise PermissionError('candidate_authority_required')
            target = self.assets._target(db, brain_id, candidate['target_id'])
            if target['kind'] != 'skill' or target['status'] != 'live':
                raise PermissionError('target_unavailable')
            if self._selection_refuses(db, brain_id, candidate):
                raise PermissionError('experiment_closed_on_other_choice')
            report_refs = self._report_refs(db, brain_id, candidate)
            level, evidence = apply_evidence(self._reports(db, brain_id, candidate))

        # The host resolver is asked only now, after the cheap refusals; it never invents an
        # identity for a slug that has no agent file.
        agent_key = str(self.agent_key(brain_id, agent_slug) or '')
        target_selector = selector(agent_key, agent_slug)
        scope_key = scope_hash(agent_key)
        slug = _slug(target['canonical_ref'])
        overlay_bytes = self.blobs.read(brain_id, candidate['content_hash'])
        disk_skill = SR.read_skill_asset(Path(brain_id), slug)
        if disk_skill is None or disk_skill.relative_path != target['canonical_ref']:
            raise PermissionError('skill_unavailable')
        base_moved = disk_skill.content_hash != candidate['base_hash']
        if base_moved or _file_identity(brain_id, target['canonical_ref']) != target['identity']:
            # The skill was edited or replaced after the candidate was made: it needs a rebase.
            raise IM.ConflictError('candidate_base_changed')
        if disk_skill.frontmatter_hash != SR._frontmatter_header(overlay_bytes[:16384])[1]:
            raise PermissionError('activation_surface_body_only')

        # Second pass inside the write transaction: confirm nothing moved, then commit.
        with self.store._Tx(self.store) as db:
            earlier = self.assets._replay(db, brain_id, event_key, 'activation_apply', payload)
            if earlier is not None:
                return earlier
            self._require_enabled(db, brain_id)
            fresh_target = self.assets._target(db, brain_id, candidate['target_id'])
            basis_kept = (
                fresh_target['status'] == 'live'
                and self._authority_active(db, brain_id, candidate_id)
                and self._report_refs(db, brain_id, candidate) == report_refs
                and not self._selection_refuses(db, brain_id, candidate)
            )
            if not basis_kept:
                raise IM.ConflictError('activation_basis_changed')
            # Look at the file one last time while holding the lock, so a stale pointer never lands.
            latest = SR.read_skill_asset(Path(brain_id), slug)
            if latest is None or latest.content_hash != candidate['base_hash']:
                raise IM.ConflictError('candidate_base_changed')
            occupied = db.execute(
                'SELECT id FROM improvement_activations WHERE brain_id=? AND target_id=? '
                "AND scope_hash=? AND state='active'",
                (brain_id, target['id'], scope_key),
            ).fetchone()
            if occupied is not None:
                raise IM.ConflictError('activation_scope_busy')
            stamp = self.clock()
            activation_id = 'iac_' + secrets.token_hex(16)
            values = [
                activation_id,
                brain_id,
                target['id'],
                candidate_id,
                candidate['experiment_id'],
                target['canonical_ref'],
                candidate['base_hash'],
                candidate['content_hash'],
                disk_skill.frontmatter_hash,
                IM._json(target_selector),
                scope_key,
                level,
                IM._json(evidence),
                'active',
                'owner_apply',
                1,
                principal.by,
                stamp,
                stamp,
            ]
            marks = ','.join('?' * len(values))
            db.execute(f'INSERT INTO improvement_activations VALUES({marks})', values)
            if canary:
                salt = secrets.token_hex(16)
                canary_row = (
                    activation_id,
                    brain_id,
                    allocation_pct,
                    salt,
                    stamp,
                    'canary',
                    'started',
                    1,
                    stamp,
                )
                db.execute('INSERT INTO improvement_canaries VALUES(?,?,?,?,?,?,?,?,?)', canary_row)
            stored = self._fetch_activation(db, activation_id)
            outcome = dict(_activation_view(stored), canary=_canary_state(db, activation_id))
            self.assets._event(db, principal, event_key, 'activation_apply', payload, outcome)
            return outcome

    def _require_enabled(self, db, brain_id) -> None:
        if self.assets._policy(db, brain_id)['mode'] == 'off':
            raise PermissionError('improvement_disabled')

    def revert(
        self, principal, activation_id: str, *, expected_generation: int, event_key: str
    ) -> dict:
        brain_id = IM._brain(principal)
        if type(activation_id) is not str or not _ACTIVATION_ID.fullmatch(activation_id):
            raise ValueError('invalid_activation')
        if not (type(expected_generation) is int and expected_generation >= 1):
            raise ValueError('invalid_activation_generation')
        if not self._schema_ready():
            raise PermissionError('activation_unavailable')
        payload = {'activation_id': activation_id, 'expected_generation': expected_generation}
        with self.store._Tx(self.store) as db:
            earlier = self.assets._replay(db, brain_id, event_key, 'activation_revert', payload)
            if earlier is not None:
                return earlier
            current = db.execute(
                'SELECT * FROM improvement_activations WHERE id=? AND brain_id=?',
                (activation_id, brain_id),
            ).fetchone()
            if current is None:
                raise PermissionError('activation_unavailable')
            if current['generation'] != expected_generation:
                raise IM.ConflictError('stale_activation')
            if current['state'] != 'active':
                raise IM.ConflictError('activation_not_active')
            # Only the pointer moves. The canonical file was never written, so whatever the
            # owner changed in it afterwards stays and nothing has to be replayed.
            stamp = time.time()
            db.execute(
                "UPDATE improvement_activations SET state='reverted',reason='owner_revert',"
                'generation=generation+1,updated_at=? WHERE id=? AND brain_id=?',
                (stamp, activation_id, brain_id),
            )
            _close_canary(db, brain_id, activation_id, 'owner_revert', stamp)
            outcome = _activation_view(self._fetch_activation(db, activation_id))
            self.assets._event(db, principal, event_key, 'activation_revert', payload, outcome)
            return outcome

    def _suspend(self, brain_id, row, reason) -> bool:
        with self.store._Tx(self.store) as db:
            stamp = time.time()
            params = (reason, stamp, row['id'], brain_id, row['generation'])
            updated = db.execute(_SUSPEND, params).rowcount > 0
            if updated:
                _close_canary(db, brain_id, row['id'], reason, stamp)
            return updated

    def _suspend_all(self, brain_id, found) -> list:
        """Suspend each (row, reason) pair and report the ones that really changed."""
        done = []
        for row, reason in found:
            if self._suspend(brain_id, row, reason):
                done.append({'activation_id': row['id'], 'reason': reason})
        return done

    def _drift_reason(self, db, brain_id, row, SR):
        """Why one active pointer should be suspended, or None to leave it for now."""
        slug = _slug(row['canonical_ref'])
        if row['target_status'] != 'live':
            return 'target_retired'
        if not self._authority_active(db, brain_id, row['candidate_id']):
            return 'authority_revoked'
        if _source_gone(brain_id, slug):
            return 'source_unavailable'
        candidate = {'id': row['candidate_id'], 'experiment_id': row['experiment_id']}
        try:
            apply_evidence(self._reports(db, brain_id, candidate))
        except PermissionError:
            return 'candidate_rejected'
        disk_skill = SR.read_skill_asset(Path(brain_id), slug)
        if disk_skill is None:
            return None  # a passing read failure says nothing about change or absence
        try:
            same_file = _file_identity(brain_id, row['canonical_ref']) == row['identity']
        except OSError:
            return None
        if disk_skill.content_hash != row['base_hash'] or not same_file:
            return 'canonical_changed'
        return None

    def reconcile(self, principal) -> list:
        """Write down the suspension of every pointer whose basis is gone for good.

        Reads already refuse such pointers; a read error now suspends nothing and the next
        reconcile looks again."""
        SR = _skills()
        brain_id = IM._brain(principal)
        if not self._schema_ready():
            return []
        found = []
        with closing(self.store._conn()) as db:
            active = db.execute(
                'SELECT a.*,t.status AS target_status,t.identity FROM improvement_activations a '
                'JOIN improvement_targets t ON t.id=a.target_id AND t.brain_id=a.brain_id '
                "WHERE a.brain_id=? AND a.state='active'",
                (brain_id,),
            ).fetchall()
            for row in active:
                reason = self._drift_reason(db, brain_id, row, SR)
                if reason is not None:
                    found.append((row, reason))
        return self._suspend_all(brain_id, found)

    def suspend_source(self, principal, slug: str, reason: str = 'source_unavailable') -> list:
        """Used by the skill toggle and delete routes. Disabling a skill drops its overlays right
        away, so switching the skill back on later does not bring them back."""
        brain_id = IM._brain(principal)
        if reason not in SUSPEND_REASONS or not self._schema_ready():
            return []
        canonical_ref = f'skills/{slug}/SKILL.md'
        with closing(self.store._conn()) as db:
            active = db.execute(
                'SELECT * FROM improvement_activations WHERE brain_id=? AND canonical_ref=? '
                "AND state='active'",
                (brain_id, canonical_ref),
            ).fetchall()
        return self._suspend_all(brain_id, [(row, reason) for row in active])


# Resolution at read time

_SOURCES: list = [None]
_CLI_TRANSPORT: contextvars.ContextVar[bool] = contextvars.ContextVar(
    'improvement_activation_cli', default=False
)


def configure(database, blobs) -> None:
    """Tell the resolver which runtime database and blob store to use. None disables overlays."""
    _SOURCES[0] = (Path(database), blobs) if database is not None else None


@contextmanager
def cli_transport():
    """Wrap hub calls made by CLI engines. They load skills on their own, so no overlay applies."""
    marker = _CLI_TRANSPORT.set(True)
    try:
        yield
    finally:
        _CLI_TRANSPORT.reset(marker)


def _chat_turn() -> tuple[str, str, int]:
    """Assistant key, session id and message id of the current dashboard chat turn.

    Team and Kanban work started from a chat does not inherit that chat's assistant."""
    import turn_context

    chat = turn_context.current() or {}
    in_chat = chat.get('kenh') == 'dashboard' and not chat.get('team_gate') and not chat.get('job')
    if not in_chat:
        return '', '', 0
    agent_key = (chat.get('agent') or {}).get('key') or ''
    return str(agent_key), str(chat.get('session_id') or ''), int(chat.get('message_id') or 0)


def _same_database(db, db_path) -> bool:
    attached = db.execute('PRAGMA database_list').fetchall()
    if not attached or not attached[0][2]:
        return False
    return Path(attached[0][2]).resolve() == Path(db_path).resolve()


def _log_exposure(
    db_path, brain_id, activation_id, session_id, message_id, chosen, content_hash, db=None
) -> bool:
    """Store one exposure row per chat message, for either arm; reading the same message twice
    adds nothing.

    A caller already inside a write transaction on this database must pass that connection,
    because a second writer would just block on the same lock and drop the row. The return value
    says whether the row is saved (or will be, with the caller's commit); the candidate is served
    only when it is."""
    exposure = (activation_id, brain_id, session_id, message_id, chosen, content_hash, time.time())
    if db is not None:
        if not _same_database(db, db_path):
            return False
        db.execute(_EXPOSURE_INSERT, exposure)
        return True
    with closing(sqlite3.connect(db_path, timeout=1)) as writer:
        writer.execute('PRAGMA foreign_keys=ON')
        writer.execute(_EXPOSURE_INSERT, exposure)
        writer.commit()
    return True


def _salt_for(db_path, activation_id) -> str:
    with closing(_read_only(db_path)) as reader:
        found = reader.execute(
            'SELECT salt FROM improvement_canaries WHERE activation_id=?', (activation_id,)
        ).fetchone()
        return found[0]


def _lookup_pointer(root, db_path, brain_id, canonical_ref, agent_key):
    """(row, canary) of the live pointer for this scope, or (None, None).

    A pointer that belongs to a bundle counts only when its whole bundle may serve (M6)."""
    reader = _read_only(db_path)
    reader.row_factory = sqlite3.Row
    with closing(reader):
        if not _activation_table_exists(reader):
            return None, None
        params = (brain_id, canonical_ref, scope_hash(agent_key))
        row = reader.execute(_LIVE_OVERLAY, params).fetchone()
        if row is None:
            return None, None
        import improvement_bundle

        if not improvement_bundle.allows(reader, root, brain_id, agent_key, 'skill', row['id']):
            return None, None
        return row, _canary_state(reader, row['id'])


def _canary_serves(db_path, brain_id, row, canary, disk_skill, writer, session_id, message_id):
    """Pick this session's arm and log the exposure. True only for the canary arm, once logged."""
    from improvement_canary import arm

    if message_id <= 0 or not session_id:
        return False  # nothing to judge later: stay on the control arm and log nothing
    chosen = arm(canary['allocation_pct'], _salt_for(db_path, row['id']), session_id)
    served_hash = row['content_hash'] if chosen == 'canary' else disk_skill.content_hash
    try:
        logged = _log_exposure(
            db_path,
            brain_id,
            row['id'],
            session_id,
            message_id,
            chosen,
            served_hash,
            db=writer,
        )
    except sqlite3.Error as exc:
        print(f'[improvement canary] exposure not recorded: {exc}', file=sys.stderr)
        logged = False
    # A canary message sees the candidate only together with its exposure row.
    return chosen == 'canary' and logged


def _resolve_overlay(root, slug, disk_skill, db=None):
    """The overlay asset this turn may see, or None for the canonical skill."""
    configured = _SOURCES[0]
    if configured is None or _CLI_TRANSPORT.get():
        return None
    agent_key, session_id, message_id = _chat_turn()
    if not agent_key or not _AGENT_KEY_PATTERN.fullmatch(agent_key):
        return None
    db_path, blob_store = configured
    if not db_path.is_file():
        return None
    brain_id = str(Path(root).resolve(strict=True))
    canonical_ref = f'skills/{slug}/SKILL.md'
    if disk_skill.relative_path != canonical_ref:
        return None
    row, canary = _lookup_pointer(root, db_path, brain_id, canonical_ref, agent_key)
    if row is None:
        return None
    unchanged = (
        row['base_hash'] == disk_skill.content_hash
        and row['frontmatter_hash'] == disk_skill.frontmatter_hash
        and _file_identity(root, canonical_ref) == row['identity']
    )
    if not unchanged:
        return None
    if canary is not None and canary['state'] != 'promoted':
        if canary['state'] != 'canary':
            return None
        if not _canary_serves(
            db_path, brain_id, row, canary, disk_skill, db, session_id, message_id
        ):
            return None
    content = blob_store.read(brain_id, row['content_hash'])
    SR = _skills()
    return SR.SkillAsset(
        disk_skill.slug,
        disk_skill.relative_path,
        content,
        row['content_hash'],
        disk_skill.frontmatter_hash,
    )


def effective_skill_asset(root, slug, *, connection=None):
    """The skill this turn should read: the scope's active overlay if one applies, else the
    canonical file. `connection` is the caller's open write transaction on the runtime
    database, when it has one."""
    SR = _skills()
    disk_skill = SR.read_skill_asset(root, slug)
    if disk_skill is None:
        return None
    try:
        overlay = _resolve_overlay(root, slug, disk_skill, connection)
    except (OSError, ValueError, sqlite3.Error, AssetUnavailable, RuntimeError) as exc:
        # A pointer that cannot be read falls back to the canonical skill, never below baseline.
        print(f'[improvement activation] {type(exc).__name__}: {exc}', file=sys.stderr)
        return disk_skill
    return overlay or disk_skill
