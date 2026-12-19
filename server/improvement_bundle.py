"""M6 agent-skill bundles: one owner-applied pointer covering a skill-body overlay plus a procedure
for the same assistant.

Its two members are the M2E skill activation (the assistant's chat) and the M5 procedure overlay.
Each still runs its own checks; the bundle adds the group rules (spec 14.3, 16.3):

- Checked before any write (A04): member keys and kinds are unique, dependencies stay inside the
  bundle and form no cycle, every member belongs to this brain and assistant, and the procedure
  only targets surfaces the skill overlay reaches (M2E serves it in the assistant's private chat
  only), so the procedure never points at steps the assistant cannot see.
- All or nothing when read (S02): while a bundle is being applied, every overlay of that assistant
  reads as canonical; a member is served only while its bundle is active and every member pointer
  is still active and on its ground. A per-kind revert or a drifted member takes the whole bundle
  down with it.
- Recovery: an apply cut off half way is undone through the members' deterministic event keys and
  the bundle is marked failed, so nothing half new is ever served.

Attribution (Q06, Q07) only reports on arms the owner already ran; it never runs a trial.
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

import improvement_store as IM

KINDS = ('skill', 'procedure')
SKILL_SURFACES = ('dm',)  # surfaces where the M2E skill overlay is served
RECOVER_AFTER_S = 120.0
_BUNDLE_SCHEMA = 15  # first store schema version with the bundle tables
_KEY = re.compile(r'[a-z][a-z0-9_-]{0,31}')
_CANDIDATE_ID = re.compile(r'[A-Za-z0-9_.:-]{1,128}')
_PROCEDURE_ID = re.compile(r'iap_[0-9a-f]{32}')
_BUNDLE_ID = re.compile(r'iba_[0-9a-f]{32}')
_MEMBER_FIELDS = {
    'skill': {'key', 'kind', 'candidate_id'},
    'procedure': {'key', 'kind', 'procedure_id', 'surfaces'},
}
_ARM_RESULTS = ('win', 'tie', 'loss', 'unknown')
_POINTER_TABLE = {'skill': 'improvement_activations', 'procedure': 'improvement_agent_overlays'}
_BUNDLE_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE name='improvement_bundle_activations'"


def _matches(pattern, value) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _clean_member(member, seen_keys, seen_kinds) -> dict:
    """One manifest member checked and normalised; raises ValueError."""
    if type(member) is not dict or not _matches(_KEY, member.get('key')):
        raise ValueError('invalid_bundle_member')
    kind = member.get('kind')
    # Anything that is not a skill is held to the procedure field set (and then fails KINDS).
    expected = _MEMBER_FIELDS['skill' if kind == 'skill' else 'procedure']
    if kind not in KINDS or set(member) != expected or member['key'] in seen_keys:
        raise ValueError('invalid_bundle_member')
    if kind in seen_kinds:
        raise ValueError('bundle_member_kind_repeated')
    seen_kinds.add(kind)
    if kind == 'skill':
        if not _matches(_CANDIDATE_ID, member['candidate_id']):
            raise ValueError('invalid_bundle_member')
        return member
    if not _matches(_PROCEDURE_ID, member['procedure_id']):
        raise ValueError('invalid_bundle_member')
    import improvement_agent

    surfaces = improvement_agent.surfaces(member['surfaces'])
    if not set(surfaces) <= set(SKILL_SURFACES):
        # The skill half is absent there, so the assistant would follow steps it cannot load.
        raise ValueError('bundle_surface_not_covered')
    return {**member, 'surfaces': surfaces}


def _check_dependencies(depends, members) -> None:
    if type(depends) is not dict:
        raise ValueError('invalid_bundle_dependencies')
    if not all(type(needs) is list for needs in depends.values()):
        raise ValueError('invalid_bundle_dependencies')
    for dependent, needs in depends.items():
        known = dependent in members and all(
            type(need) is str and need in members and need != dependent for need in needs
        )
        if not known or len(needs) != len(set(needs)):
            raise ValueError('bundle_dependency_unknown')


def _dependency_order(keys, depends) -> list:
    """Depth-first order with every dependency ahead of what needs it; a cycle raises."""
    order = []
    visiting, finished = set(), set()

    def place(node):
        if node in visiting:
            raise ValueError('bundle_dependency_cycle')
        if node not in finished:
            visiting.add(node)
            for prerequisite in sorted(depends.get(node, [])):
                place(prerequisite)
            visiting.discard(node)
            finished.add(node)
            order.append(node)

    for node in sorted(keys):
        place(node)
    return order


def validate(manifest) -> dict:
    """A closed manifest, normalised, with `order` listing dependencies first. Raises ValueError."""
    shaped = (
        type(manifest) is dict
        and set(manifest) <= {'agent', 'members', 'depends_on'}
        and 'members' in manifest
    )
    if not shaped:
        raise ValueError('invalid_bundle_manifest')
    listed = manifest['members']
    if type(listed) is not list or not 2 <= len(listed) <= len(KINDS):
        raise ValueError('bundle_needs_two_members')
    members, kinds = {}, set()
    for raw in listed:
        member = _clean_member(raw, members, kinds)
        members[member['key']] = member
    depends = manifest.get('depends_on', {})
    _check_dependencies(depends, members)
    order = _dependency_order(members, depends)
    keys = sorted(members)
    return {
        'members': [members[key] for key in keys],
        'depends_on': {key: sorted(needs) for key, needs in sorted(depends.items())},
        'order': order,
    }


def attribution(arms: dict) -> dict:
    """What may be claimed from the arms the owner ran; each arm is win|tie|loss|unknown against the
    baseline.

    Only baseline against combined is compared: the bundle counts as a whole and its parts are
    confounded (Q07). A combined result never borrows a single arm's pass (Q06): fine alone but
    broken together is reported as `conflict`."""
    if type(arms) is not dict or 'combined' not in arms:
        raise ValueError('invalid_bundle_arms')
    if not set(arms) <= {'agent_only', 'skill_only', 'combined'}:
        raise ValueError('invalid_bundle_arms')
    if not all(result in _ARM_RESULTS for result in arms.values()):
        raise ValueError('invalid_bundle_arms')
    combined = arms['combined']
    if 'agent_only' not in arms or 'skill_only' not in arms:
        return {
            'bundle': combined,
            'agent': 'confounded',
            'skill': 'confounded',
            'interaction': 'not_measured',
        }
    agent, skill = arms['agent_only'], arms['skill_only']
    single_won = 'win' in (agent, skill)
    if combined == 'unknown' or 'unknown' in (agent, skill):
        interaction = 'unknown'
    elif combined == 'win':
        interaction = 'consistent' if single_won else 'synergy'
    else:
        interaction = 'conflict' if single_won else 'consistent'
    return {'bundle': combined, 'agent': agent, 'skill': skill, 'interaction': interaction}


_PUBLIC_COLUMNS = (
    'agent_key',
    'agent_slug',
    'manifest_hash',
    'state',
    'reason',
    'generation',
    'created_at',
    'updated_at',
)


def _public(row, members) -> dict:
    view = {column: row[column] for column in _PUBLIC_COLUMNS}
    view['bundle_id'] = row['id']
    view['manifest'] = json.loads(row['manifest_json'])
    # No bundle has a qualification of its own yet (true combined/ablation arms need engine
    # runs), so the evidence is a manual trial.
    view['evidence_level'] = 'manual_trial'
    view['attribution'] = 'not_measured'
    view['members'] = [
        {'member_key': item['member_key'], 'kind': item['kind'], 'pointer_id': item['pointer_id']}
        for item in members
    ]
    return view


def _member_event_key(bundle_id, member_key) -> str:
    """The deterministic event key a member apply is logged under (used again on recovery)."""
    return f'bundle-{bundle_id}-{member_key}'


class Bundles:
    """Owner commands on bundle pointers; each member goes through its own service."""

    def __init__(self, assets, *, activations, procedures, clock=time.time):
        if type(assets) is not IM.ImprovementStore:
            raise TypeError('concrete_bundle_assets_required')
        self.assets = assets
        self.store = assets.store
        self.clock = clock
        self.activations = activations
        self.procedures = procedures

    def _available(self) -> bool:
        return IM._schema_version(self.store) >= _BUNDLE_SCHEMA

    def _read(self):
        """A plain connection, closed on exit."""
        return closing(self.store._conn())

    def _write(self):
        """One write transaction on the shared store."""
        return self.store._Tx(self.store)

    def _ready_brain(self, principal):
        """The principal's brain, or None while the store has no bundle tables yet."""
        brain = IM._brain(principal)
        return brain if self._available() else None

    def _row(self, connection, brain, bundle_id):
        bundle = connection.execute(
            'SELECT * FROM improvement_bundle_activations WHERE id=? AND brain_id=?',
            (bundle_id, brain),
        ).fetchone()
        if bundle is None:
            raise PermissionError('bundle_unavailable')
        members = connection.execute(
            'SELECT * FROM improvement_bundle_members'
            ' WHERE bundle_id=? AND brain_id=? ORDER BY member_key',
            (bundle_id, brain),
        ).fetchall()
        return bundle, members

    def member_of(self, principal, kind: str, pointer_id: str) -> str:
        """Id of the applying or active bundle holding this member pointer, else "". A member of a
        finished bundle can be reverted alone, so a bundle revert that stopped midway never leaves
        anything stuck."""
        brain = self._ready_brain(principal)
        if brain is None:
            return ''
        with self._read() as connection:
            found = connection.execute(
                'SELECT m.bundle_id'
                ' FROM improvement_bundle_members m'
                ' JOIN improvement_bundle_activations b'
                ' ON b.id=m.bundle_id AND b.brain_id=m.brain_id'
                ' WHERE m.brain_id=? AND m.kind=? AND m.pointer_id=?'
                " AND b.state IN ('applying','active')",
                (brain, kind, pointer_id),
            ).fetchone()
        return found['bundle_id'] if found else ''

    def list(self, principal, *, agent_key: str | None = None) -> list:
        brain = self._ready_brain(principal)
        if brain is None:
            return []
        sql = 'SELECT id FROM improvement_bundle_activations WHERE brain_id=?'
        params = [brain]
        if agent_key is not None:
            sql += ' AND agent_key=?'
            params.append(agent_key)
        sql += ' ORDER BY created_at DESC LIMIT 50'
        with self._read() as connection:
            bundle_ids = [found['id'] for found in connection.execute(sql, params)]
            return [_public(*self._row(connection, brain, bid)) for bid in bundle_ids]

    def _start(
        self, connection, principal, brain, agent_key, agent_slug, clean, manifest_hash
    ) -> str:
        """Check the members and the assistant inside the open transaction, then record the bundle
        as applying. Returns its new id."""
        if self.assets._policy(connection, brain)['mode'] == 'off':
            raise PermissionError('improvement_disabled')
        procedure_ids = [m['procedure_id'] for m in clean['members'] if m['kind'] == 'procedure']
        for procedure_id in procedure_ids:
            owner = connection.execute(
                'SELECT agent_key FROM improvement_agent_procedures WHERE id=? AND brain_id=?',
                (procedure_id, brain),
            ).fetchone()
            if owner is None or owner['agent_key'] != agent_key:
                raise PermissionError('bundle_member_unavailable')
        busy = connection.execute(
            'SELECT 1 FROM improvement_bundle_activations'
            ' WHERE brain_id=? AND agent_key=?'
            " AND state IN ('applying','active')",
            (brain, agent_key),
        ).fetchone()
        if busy:
            raise IM.ConflictError('bundle_busy')
        bundle_id = f'iba_{secrets.token_hex(16)}'
        started = self.clock()
        values = (
            bundle_id,
            brain,
            agent_key,
            agent_slug,
            IM._json(clean),
            manifest_hash,
            'applying',
            'owner_apply',
            1,
            principal.by,
            started,
            started,
        )
        placeholders = ','.join('?' * len(values))
        connection.execute(
            f'INSERT INTO improvement_bundle_activations VALUES({placeholders})', values
        )
        return bundle_id

    def apply(
        self, principal, agent_slug: str, manifest, *, owner_confirmed: bool, event_key: str
    ) -> dict:
        brain = IM._brain(principal)
        normalised = validate(manifest)
        named = manifest.get('agent', agent_slug) if type(manifest) is dict else agent_slug
        if named != agent_slug:
            raise ValueError('bundle_agent_mismatch')
        if owner_confirmed is not True:
            raise PermissionError('bundle_owner_confirmation_required')
        if not self._available():
            raise PermissionError('bundle_unavailable')
        agent_key = self.procedures.key(principal, agent_slug)
        if not agent_key:
            raise PermissionError('agent_unavailable')
        payload = {'agent': agent_slug, 'manifest': normalised}
        manifest_hash = IM._hash(payload)
        with self._write() as connection:
            earlier = self.assets._replay(connection, brain, event_key, 'bundle_apply', payload)
            if earlier is not None:
                return earlier
            bundle_id = self._start(
                connection, principal, brain, agent_key, agent_slug, normalised, manifest_hash
            )
        generation = 1
        # Members go in one by one through their own services, dependencies first, while the
        # assistant keeps reading canonical. Before each one the bundle proves it still owns the
        # apply (a CAS heartbeat), so a reconcile that took over wins.
        try:
            for member_key in normalised['order']:
                generation = self._heartbeat(bundle_id, generation)
                self._apply_member(principal, bundle_id, agent_slug, normalised, member_key)
            return self._finish_apply(principal, brain, bundle_id, generation, event_key, payload)
        except Exception:
            self._fail(principal, bundle_id, 'member_apply_failed', expected_generation=generation)
            self._revert_all(principal, bundle_id, 'rollback')
            raise

    def _finish_apply(self, principal, brain, bundle_id, generation, event_key, payload) -> dict:
        with self._write() as connection:
            activated = connection.execute(
                'UPDATE improvement_bundle_activations'
                " SET state='active', generation=generation+1, updated_at=?"
                " WHERE id=? AND state='applying' AND generation=?",
                (self.clock(), bundle_id, generation),
            ).rowcount
            if not activated:
                raise IM.ConflictError('bundle_apply_interrupted')
            view = _public(*self._row(connection, brain, bundle_id))
            self.assets._event(connection, principal, event_key, 'bundle_apply', payload, view)
            return view

    def _heartbeat(self, bundle_id, generation) -> int:
        with self._write() as connection:
            bumped = connection.execute(
                'UPDATE improvement_bundle_activations'
                ' SET generation=generation+1, updated_at=?'
                " WHERE id=? AND state='applying' AND generation=?",
                (self.clock(), bundle_id, generation),
            ).rowcount
            if not bumped:
                raise IM.ConflictError('bundle_apply_interrupted')
        return generation + 1

    def _apply_member(self, principal, bundle_id, agent_slug, clean, member_key):
        member = next(item for item in clean['members'] if item['key'] == member_key)
        event_key = _member_event_key(bundle_id, member_key)
        if member['kind'] == 'skill':
            applied = self.activations.apply(
                principal, member['candidate_id'], agent_slug, event_key=event_key
            )
            pointer_id = applied['activation_id']
        else:
            applied = self.procedures.apply(
                principal,
                member['procedure_id'],
                member['surfaces'],
                owner_confirmed=True,
                event_key=event_key,
            )
            pointer_id = applied['overlay_id']
        record = (bundle_id, IM._brain(principal), member_key, member['kind'], pointer_id)
        with self._write() as connection:
            connection.execute(
                'INSERT OR IGNORE INTO improvement_bundle_members VALUES(?,?,?,?,?)', record
            )

    def _pointer_from_event(self, connection, brain, bundle_id, member) -> str:
        logged = connection.execute(
            'SELECT result_json FROM improvement_events WHERE brain_id=? AND event_key=?',
            (brain, _member_event_key(bundle_id, member['key'])),
        ).fetchone()
        if logged is None:
            return ''
        outcome = json.loads(logged['result_json'])
        return str(outcome.get('activation_id') or outcome.get('overlay_id') or '')

    def _revert_member(self, principal, bundle_id, kind, pointer, reason) -> bool:
        """True once the pointer is no longer active."""
        table = _POINTER_TABLE['skill' if kind == 'skill' else 'procedure']
        with self._read() as connection:
            current = connection.execute(
                f'SELECT state,generation FROM {table} WHERE id=? AND brain_id=?',
                (pointer, IM._brain(principal)),
            ).fetchone()
        if current is None or current['state'] != 'active':
            return True
        generation = current['generation']
        owner = self.activations if kind == 'skill' else self.procedures
        try:
            owner.revert(
                principal,
                pointer,
                expected_generation=generation,
                event_key=f'bundle-{bundle_id}-{reason}-{pointer}-{generation}',
            )
        except (IM.ConflictError, PermissionError, ValueError, sqlite3.Error) as refusal:
            # Still active: the reconcile sweep tries again, and the per-kind revert is open again
            # because the bundle is finished.
            print(f'[improvement bundle] member {pointer}: {refusal}', file=sys.stderr)
            return False
        return True

    def _members(self, connection, brain, bundle_id, clean) -> list:
        """(kind, pointer) for every member that may exist: recorded ones, and ones only applied
        when a crash came before the record."""
        recorded = {}
        for item in connection.execute(
            'SELECT * FROM improvement_bundle_members WHERE bundle_id=? AND brain_id=?',
            (bundle_id, brain),
        ):
            recorded[item['member_key']] = item['pointer_id']
        found = []
        for member in clean['members']:
            pointer_id = recorded.get(member['key']) or self._pointer_from_event(
                connection, brain, bundle_id, member
            )
            if pointer_id:
                found.append((member['kind'], pointer_id))
        return found

    def _fail(
        self, principal, bundle_id, reason, *, expected_generation=None, older_than=None
    ) -> bool:
        """CAS applying -> failed. Only the winner reverts the members, so a live apply and a
        reconcile never both act."""
        sql = (
            'UPDATE improvement_bundle_activations'
            " SET state='failed', reason=?, generation=generation+1, updated_at=?"
            " WHERE id=? AND state='applying'"
        )
        params = [reason, self.clock(), bundle_id]
        optional = ((' AND generation=?', expected_generation), (' AND updated_at<=?', older_than))
        for clause, value in optional:
            if value is not None:
                sql += clause
                params.append(value)
        with self._write() as connection:
            return bool(connection.execute(sql, params).rowcount)

    def _revert_all(self, principal, bundle_id, reason) -> bool:
        brain = IM._brain(principal)
        pointers = []
        with self._read() as connection:
            stored = connection.execute(
                'SELECT manifest_json FROM improvement_bundle_activations WHERE id=? AND brain_id=?',
                (bundle_id, brain),
            ).fetchone()
            if stored:
                manifest = json.loads(stored['manifest_json'])
                pointers = self._members(connection, brain, bundle_id, manifest)
        # Every member is tried even after one fails.
        outcomes = [
            self._revert_member(principal, bundle_id, kind, pointer, reason)
            for kind, pointer in pointers
        ]
        return all(outcomes)

    def revert(
        self, principal, bundle_id: str, *, expected_generation: int, event_key: str
    ) -> dict:
        """The bundle leaves service first (one transaction); then each member pointer goes back."""
        brain = IM._brain(principal)
        good_generation = type(expected_generation) is int and expected_generation >= 1
        if not (_matches(_BUNDLE_ID, bundle_id) and good_generation):
            raise ValueError('invalid_bundle')
        if not self._available():
            raise PermissionError('bundle_unavailable')
        payload = {'bundle_id': bundle_id, 'expected_generation': expected_generation}
        with self._write() as connection:
            earlier = self.assets._replay(connection, brain, event_key, 'bundle_revert', payload)
            if earlier is not None:
                return earlier
            bundle, _unused = self._row(connection, brain, bundle_id)
            if bundle['generation'] != expected_generation:
                raise IM.ConflictError('stale_bundle')
            if bundle['state'] != 'active':
                raise IM.ConflictError('bundle_not_active')
            connection.execute(
                'UPDATE improvement_bundle_activations'
                " SET state='reverted', reason='owner_revert', generation=generation+1,"
                ' updated_at=? WHERE id=?',
                (self.clock(), bundle_id),
            )
            view = _public(*self._row(connection, brain, bundle_id))
            self.assets._event(connection, principal, event_key, 'bundle_revert', payload, view)
        self._revert_all(principal, bundle_id, 'revert')
        return view

    def _reconcile_members(self, principal) -> None:
        """Let each member service record its own drift first (skill bytes, edit authority, owner
        rules), so a drifted member shows up below."""
        for member_service in (self.activations, self.procedures):
            try:
                member_service.reconcile(principal)
            except Exception as error:  # noqa: BLE001 - the bundle check still reads the real files
                print(
                    f'[improvement bundle] member reconcile: {type(error).__name__}: {error}',
                    file=sys.stderr,
                )

    def _suspend(self, bundle, now) -> bool:
        with self._write() as connection:
            changed = connection.execute(
                'UPDATE improvement_bundle_activations'
                " SET state='suspended', reason='member_unavailable', generation=generation+1,"
                " updated_at=? WHERE id=? AND state='active' AND generation=?",
                (now, bundle['id'], bundle['generation']),
            ).rowcount
        return bool(changed)

    def reconcile(self, principal) -> list:
        """Suspend an active bundle one of whose members left service (drift included), roll back
        an apply that stopped half way, and sweep active member pointers a finished bundle left."""
        brain = self._ready_brain(principal)
        if brain is None:
            return []
        self._reconcile_members(principal)
        now = self.clock()
        with self._read() as connection:
            bundles = connection.execute(
                'SELECT * FROM improvement_bundle_activations WHERE brain_id=?', (brain,)
            ).fetchall()
        changes = []
        for bundle in bundles:
            if bundle['state'] == 'applying':
                change = self._roll_back_if_stale(principal, bundle, now)
            else:
                change = self._settle(principal, brain, bundle, now)
            if change:
                changes.append(change)
        return changes

    def _roll_back_if_stale(self, principal, bundle, now):
        """An apply idle for RECOVER_AFTER_S is failed and undone; a fresher one may still be
        running and is left alone."""
        stale = now - bundle['updated_at'] >= RECOVER_AFTER_S
        won = stale and self._fail(
            principal,
            bundle['id'],
            'interrupted',
            expected_generation=bundle['generation'],
            older_than=now - RECOVER_AFTER_S,
        )
        if not won:
            return None
        self._revert_all(principal, bundle['id'], 'rollback')
        return {'bundle_id': bundle['id'], 'reason': 'interrupted'}

    def _settle(self, principal, brain, bundle, now):
        """An active bundle with a member out of service is suspended; a finished one has its
        leftover active members swept back."""
        change = None
        if bundle['state'] == 'active':
            with self._read() as connection:
                healthy = _members_active(connection, brain, bundle['id'], Path(brain))
            if healthy or not self._suspend(bundle, now):
                return None
            change = {'bundle_id': bundle['id'], 'reason': 'member_unavailable'}
        self._revert_all(principal, bundle['id'], 'sweep' if change is None else 'suspend')
        return change


_SKILL_MEMBER_SQL = (
    'SELECT a.state, a.canonical_ref, a.base_hash, a.frontmatter_hash, t.identity, t.status'
    ' FROM improvement_activations a'
    ' JOIN improvement_targets t ON t.id=a.target_id AND t.brain_id=a.brain_id'
    ' WHERE a.id=? AND a.brain_id=?'
    ' AND EXISTS('
    'SELECT 1 FROM improvement_candidate_authorities c'
    ' JOIN improvement_candidate_authority_grants g'
    ' ON g.authority_id=c.id AND g.brain_id=c.brain_id'
    ' WHERE c.brain_id=a.brain_id AND c.candidate_id=a.candidate_id'
    " AND c.kind='exact_diff' AND g.status='active')"
)


def _skill_member_live(connection, brain, pointer_id, root) -> bool:
    found = connection.execute(_SKILL_MEMBER_SQL, (pointer_id, brain)).fetchone()
    if found is None or found['state'] != 'active' or found['status'] != 'live':
        return False
    if root is None:
        return True
    import improvement_activation
    import skill_router

    ref = found['canonical_ref']
    canonical = skill_router.read_skill_asset(Path(root), ref.split('/')[1])
    return (
        canonical is not None
        and canonical.content_hash == found['base_hash']
        and canonical.frontmatter_hash == found['frontmatter_hash']
        and improvement_activation._file_identity(root, ref) == found['identity']
    )


def _procedure_member_live(connection, brain, pointer_id) -> bool:
    found = connection.execute(
        'SELECT state FROM improvement_agent_overlays WHERE id=? AND brain_id=?',
        (pointer_id, brain),
    ).fetchone()
    return found is not None and found['state'] == 'active'


def _member_live(connection, brain, member, root) -> bool:
    if member['kind'] == 'skill':
        return _skill_member_live(connection, brain, member['pointer_id'], root)
    return _procedure_member_live(connection, brain, member['pointer_id'])


def _members_active(connection, brain, bundle_id, root=None) -> bool:
    """Every member pointer is active and, given `root`, still servable on the same grounds its
    own resolver uses."""
    members = connection.execute(
        'SELECT kind,pointer_id FROM improvement_bundle_members WHERE bundle_id=? AND brain_id=?',
        (bundle_id, brain),
    ).fetchall()
    # An empty bundle is never servable; otherwise stop at the first member that is not.
    return bool(members) and all(_member_live(connection, brain, item, root) for item in members)


def membership(connection, brain: str, kind: str, pointer_id: str):
    """The bundle row holding this pointer, or None (read-only connection)."""
    if connection.execute(_BUNDLE_TABLE_EXISTS).fetchone() is None:
        return None
    return connection.execute(
        'SELECT b.id, b.state'
        ' FROM improvement_bundle_members m'
        ' JOIN improvement_bundle_activations b'
        ' ON b.id=m.bundle_id AND b.brain_id=m.brain_id'
        ' WHERE m.brain_id=? AND m.kind=? AND m.pointer_id=?',
        (brain, kind, pointer_id),
    ).fetchone()


def allows(
    connection,
    root,
    brain: str,
    agent_key: str,
    kind: str,
    pointer_id: str,
    *,
    skill_served: bool = True,
) -> bool:
    """The read-time gate the skill and procedure resolvers share (read-only connection).

    `skill_served`: for a procedure member, whether this turn can read the bundle's skill overlay
    at all (the assistant's dashboard chat on an in-process API engine). Anywhere else a bundled
    procedure would arrive without its skill, so it stays canonical as well."""
    try:
        if connection.execute(_BUNDLE_TABLE_EXISTS).fetchone() is None:
            return True
        applying = connection.execute(
            'SELECT 1 FROM improvement_bundle_activations'
            " WHERE brain_id=? AND agent_key=? AND state='applying'",
            (brain, agent_key),
        ).fetchone()
        if applying:
            # A bundle is being applied or rolled back: nothing half new is served.
            return False
        holder = membership(connection, brain, kind, pointer_id)
        if holder is None:
            return True
        servable = holder['state'] == 'active' and (skill_served or kind != 'procedure')
        return servable and _members_active(connection, brain, holder['id'], root)
    except (OSError, ValueError, sqlite3.Error) as failure:
        print(f'[improvement bundle] {type(failure).__name__}: {failure}', file=sys.stderr)
        return False
