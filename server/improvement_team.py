"""Team trials and recipe transfer, milestone M7 (spec 16.4, 15.3, 22 T01 and T02).

Two Team arms are only compared on pinned ground. A pin is the host's snapshot of what an arm runs
with: the team, its leader, leader mode and work mode, the acceptance criteria of the job when one
is named, the roster and roles, and for every member the hashes of the agent file and owner rules,
the procedure overlay served on the team surface, the content hash of each granted skill, and the
provider and model the team runner would really use (main-model fallback included). The member
prompt as a whole is not hashed, because it embeds self-learned lessons that grow during any arm.

Two pins are comparable when the only difference is the one declared change: a single member's
procedure overlay, or a single skill's content. A difference in roster, role, leader, mode,
contract, model or agent file makes it another experiment (T01), and a declared change that cannot
be seen is reported as such.

Team trial reports are stored apart from Team work. Nothing here depends on the team runner, its
messages, steps or acceptance writes, so recording a trial can neither accept production work nor
send output (T02). Lessons written while the arms run are not frozen here (there is no Team trial
runner yet), and the report says so.

A recipe moved to another assistant, team or engine arrives there as a new, untested candidate; its
verdict and evidence stay behind. Listing filters on the exact target and on an active, unexpired
source before anything is ranked.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from contextlib import closing
from typing import Callable

import improvement_store as IM

CHANGE_KINDS = ('procedure', 'skill')
TARGET_KINDS = ('agent', 'team', 'engine')
ARM_VERDICTS = ('win', 'tie', 'loss', 'unknown')
_REF_SHAPE = re.compile(r'[A-Za-z0-9_.:@/-]{1,160}')
_PIN_ID_SHAPE = re.compile(r'itp_[0-9a-f]{32}')
_SCALAR_MEMBER_FIELDS = (
    'slug',
    'agent_hash',
    'owner_rules_hash',
    'procedure',
    'provider',
    'model',
    'reasoning',
)
_REQUIRED_SCHEMA = 16
_TRANSFER_LIST_CAP = 3

_FIND_PIN_BY_HASH = 'SELECT id FROM improvement_team_pins WHERE brain_id=? AND manifest_hash=?'
_INSERT_PIN = 'INSERT INTO improvement_team_pins VALUES(?,?,?,?,?,?,?)'
_READ_PIN = 'SELECT manifest_json FROM improvement_team_pins WHERE id=? AND brain_id=?'
_LIST_TRIALS = (
    'SELECT t.* FROM improvement_team_trials t '
    'JOIN improvement_team_pins p ON p.id=t.baseline_pin_id AND p.brain_id=t.brain_id '
    'WHERE t.brain_id=? AND p.team_id=? '
    'ORDER BY t.created_at DESC LIMIT 50'
)
_INSERT_TRIAL = 'INSERT INTO improvement_team_trials VALUES(?,?,?,?,?,?,?,?,?)'
_READ_RECIPE = (
    'SELECT r.scope_hash,r.expires_at,s.status FROM improvement_recipes r '
    'JOIN improvement_recipe_states s ON s.recipe_id=r.id AND s.brain_id=r.brain_id '
    'WHERE r.id=? AND r.brain_id=?'
)
_FIND_TRANSFER = (
    'SELECT id FROM improvement_transfers WHERE brain_id=? AND recipe_id=? AND target_hash=?'
)
_INSERT_TRANSFER = 'INSERT INTO improvement_transfers VALUES(?,?,?,?,?,?,?,?)'
_LIST_TRANSFERS = (
    'SELECT t.id,t.recipe_id,t.created_at FROM improvement_transfers t '
    'JOIN improvement_recipes r ON r.id=t.recipe_id AND r.brain_id=t.brain_id '
    'JOIN improvement_recipe_states s ON s.recipe_id=r.id AND s.brain_id=r.brain_id '
    "WHERE t.brain_id=? AND t.target_hash=? AND s.status='active' AND r.expires_at>? "
    'ORDER BY t.created_at DESC LIMIT ?'
)


def _text(value) -> str:
    return str(value or '')


def _member_entry(member: dict, info: dict) -> dict:
    granted = info.get('skills') or {}
    if type(granted) is not dict:
        raise ValueError('invalid_member_skills')
    entry = {'agent_key': member['agent_key'], 'role': str(member.get('role') or 'member')}
    for field in _SCALAR_MEMBER_FIELDS:
        entry[field] = _text(info.get(field))
    entry['skills'] = {str(slug): _text(digest) for slug, digest in sorted(granted.items())}
    return entry


def pin_manifest(
    team: dict, members: list, member_info: Callable[[str], dict], contract: str
) -> dict:
    """The comparable ground of one Team arm, computed without side effects.

    `member_info(agent_key)` returns the host's view of a member with the member fields; a member
    it cannot describe makes the team impossible to pin.
    """
    roster = []
    for member in sorted(members, key=lambda entry: entry['agent_key']):
        info = member_info(member['agent_key'])
        if not info:
            raise PermissionError('team_member_unavailable')
        roster.append(_member_entry(member, info))
    if not roster:
        raise PermissionError('team_has_no_members')
    manifest = {'team_id': team['team_id']}
    for field in ('leader_key', 'leader_mode', 'work_mode'):
        manifest[field] = _text(team.get(field))
    manifest['contract'] = _text(contract)
    manifest['members'] = roster
    return manifest


def _checked_ref(value, kinds, error) -> dict:
    """A {'kind', 'ref'} pair with a known kind and a well-formed ref, copied; else ValueError."""
    well_formed = (
        type(value) is dict
        and set(value) == {'kind', 'ref'}
        and value['kind'] in kinds
        and type(value['ref']) is str
        and _REF_SHAPE.fullmatch(value['ref'])
    )
    if not well_formed:
        raise ValueError(error)
    return dict(value)


def validate_change(change) -> dict:
    return _checked_ref(change, CHANGE_KINDS, 'invalid_team_change')


def _topology(pin: dict) -> tuple:
    roles = [(entry['agent_key'], entry['role'], entry['slug']) for entry in pin['members']]
    head = tuple(pin[field] for field in ('team_id', 'leader_key', 'leader_mode', 'work_mode'))
    return head + (pin['contract'], roles)


def _fields(entry: dict, names: tuple) -> tuple:
    return tuple(entry[name] for name in names)


def _member_difference(before: dict, after: dict) -> str:
    """Which forbidden thing changed for one member, or '' when only allowed things did."""
    if _fields(before, ('provider', 'model', 'reasoning')) != _fields(
        after, ('provider', 'model', 'reasoning')
    ):
        return 'model_changed'
    if _fields(before, ('agent_hash', 'owner_rules_hash')) != _fields(
        after, ('agent_hash', 'owner_rules_hash')
    ):
        return 'agent_changed'
    if set(before['skills']) != set(after['skills']):
        return 'skill_grant_changed'
    return ''


def compare(baseline: dict, candidate: dict, change: dict) -> dict:
    """The T01 check over two pins of one team, without side effects."""
    change = validate_change(change)
    if _topology(baseline) != _topology(candidate):
        return {'comparable': False, 'reason': 'topology_changed'}
    changed_procedures, changed_skills = [], set()
    for before, after in zip(baseline['members'], candidate['members']):
        problem = _member_difference(before, after)
        if problem:
            return {'comparable': False, 'reason': problem, 'agent_key': before['agent_key']}
        if before['procedure'] != after['procedure']:
            changed_procedures.append(before['agent_key'])
        for slug, digest in before['skills'].items():
            if after['skills'][slug] != digest:
                changed_skills.add(slug)
    if not (changed_procedures or changed_skills):
        return {'comparable': False, 'reason': 'change_not_observed'}
    is_procedure = change['kind'] == 'procedure'
    wanted_procedures = [change['ref']] if is_procedure else []
    wanted_skills = set() if is_procedure else {change['ref']}
    if changed_procedures == wanted_procedures and changed_skills == wanted_skills:
        return {'comparable': True, 'reason': ''}
    return {
        'comparable': False,
        'reason': 'unexpected_change',
        'procedures': changed_procedures,
        'skills': sorted(changed_skills),
    }


def report(comparison: dict, change: dict, arms: dict) -> dict:
    """What this Team trial may claim, computed without side effects.

    `arms` is {"candidate": win, tie, loss or unknown}, judged against the baseline.
    """
    change = validate_change(change)
    arms_ok = type(arms) is dict and set(arms) == {'candidate'}
    if not arms_ok or arms['candidate'] not in ARM_VERDICTS:
        raise ValueError('invalid_team_arms')
    return {
        'verdict': arms['candidate'] if comparison.get('comparable') else 'incomparable',
        'comparison': comparison,
        'change': change,
        # The evidence covers this team and this change only (16.4): not the member on its own,
        # not other teams, and it is no production acceptance. No runner freezes the lessons
        # learned while the arms ran yet.
        'scope': 'team',
        'transfer': 'untested',
        'production_effects': [],
        'learning_frozen': False,
    }


def target(value) -> dict:
    return _checked_ref(value, TARGET_KINDS, 'invalid_transfer_target')


def _new_id(prefix: str) -> str:
    return prefix + secrets.token_hex(16)


def _schema_ready(store) -> bool:
    return IM._schema_version(store) >= _REQUIRED_SCHEMA


class TeamTrials:
    """Pins and Team trial reports kept in the improvement store; Team state comes from readers."""

    def __init__(
        self,
        assets,
        *,
        read_team: Callable,
        member_info: Callable,
        contract: Callable,
        clock: Callable[[], float] = time.time,
    ):
        """Wire the readers this service relies on.

        `read_team(brain, team_id)` gives (team, active members) of this brain or raises
        PermissionError; `member_info(brain, agent_key)` gives a member view; `contract(brain,
        team_id, task_id)` gives the job's acceptance digest ("" without a job) and raises
        PermissionError when the job belongs to another team.
        """
        if type(assets) is not IM.ImprovementStore:
            raise TypeError('concrete_team_assets_required')
        self.assets = assets
        self.store = assets.store
        self.clock = clock
        self.read_team = read_team
        self.member_info = member_info
        self.contract = contract

    def _manifest(self, home, team_id, task_id):
        team, members = self.read_team(home, team_id)
        if _text(team.get('brain_id')) != home:
            raise PermissionError('team_unavailable')
        contract = self.contract(home, team_id, task_id) if task_id else ''
        return pin_manifest(team, members, lambda key: self.member_info(home, key), contract)

    def pin(self, principal, team_id: str, *, task_id: str = '', event_key: str) -> dict:
        home = IM._brain(principal)
        if type(team_id) is not str or not _REF_SHAPE.fullmatch(team_id):
            raise ValueError('invalid_team')
        if type(task_id) is not str or task_id and not _REF_SHAPE.fullmatch(task_id):
            raise ValueError('invalid_team_task')
        if not _schema_ready(self.store):
            raise PermissionError('team_trials_unavailable')
        payload = {'team_id': team_id, 'task_id': task_id}
        # Replay first: a retry with the same key gets the first pin back, even if the ground has
        # moved since, and without any live read.
        with closing(self.store._conn()) as db:
            earlier = self.assets._replay(db, home, event_key, 'team_pin', payload)
        if earlier is not None:
            return earlier
        manifest = self._manifest(home, team_id, task_id)
        digest = IM._hash(manifest)
        with self.store._Tx(self.store) as db:
            earlier = self.assets._replay(db, home, event_key, 'team_pin', payload)
            if earlier is not None:
                return earlier
            found = db.execute(_FIND_PIN_BY_HASH, (home, digest)).fetchone()
            if found is not None:
                pin_id = found['id']
            else:
                pin_id = _new_id('itp_')
                stored = IM._json(manifest)
                row = (pin_id, home, team_id, stored, digest, principal.by, self.clock())
                db.execute(_INSERT_PIN, row)
            outcome = {'pin_id': pin_id, 'manifest_hash': digest, 'manifest': manifest}
            self.assets._event(db, principal, event_key, 'team_pin', payload, outcome)
            return outcome

    def trials(self, principal, team_id: str) -> list:
        home = IM._brain(principal)
        if not _schema_ready(self.store):
            return []
        with closing(self.store._conn()) as db:
            found = db.execute(_LIST_TRIALS, (home, team_id)).fetchall()
        listed = []
        for row in found:
            entry = json.loads(row['report_json'])
            entry['trial_id'] = row['id']
            for column in ('baseline_pin_id', 'candidate_pin_id', 'created_at'):
                entry[column] = row[column]
            listed.append(entry)
        return listed

    def _pin(self, connection, home, pin_id):
        found = connection.execute(_READ_PIN, (pin_id, home)).fetchone()
        if found is None:
            raise PermissionError('team_pin_unavailable')
        return json.loads(found['manifest_json'])

    def record(
        self,
        principal,
        baseline_pin_id: str,
        candidate_pin_id: str,
        change,
        arms,
        *,
        event_key: str,
    ) -> dict:
        """Store the comparison of two arms the owner ran; no message, step or acceptance moves."""
        home = IM._brain(principal)
        declared = validate_change(change)
        for pin_id in (baseline_pin_id, candidate_pin_id):
            if type(pin_id) is not str or not _PIN_ID_SHAPE.fullmatch(pin_id):
                raise ValueError('invalid_team_pin')
        if baseline_pin_id == candidate_pin_id:
            raise ValueError('team_trial_needs_two_pins')
        if not _schema_ready(self.store):
            raise PermissionError('team_trials_unavailable')
        payload = dict(
            baseline=baseline_pin_id, candidate=candidate_pin_id, change=declared, arms=arms
        )
        with self.store._Tx(self.store) as db:
            earlier = self.assets._replay(db, home, event_key, 'team_trial', payload)
            if earlier is not None:
                return earlier
            first = self._pin(db, home, baseline_pin_id)
            second = self._pin(db, home, candidate_pin_id)
            if first['team_id'] != second['team_id']:
                raise ValueError('team_trial_pins_of_different_teams')
            verdict = report(compare(first, second, declared), declared, arms)
            trial_id = _new_id('itt_')
            db.execute(
                _INSERT_TRIAL,
                (
                    trial_id,
                    home,
                    baseline_pin_id,
                    candidate_pin_id,
                    IM._json(declared),
                    IM._json(verdict),
                    verdict['verdict'],
                    principal.by,
                    self.clock(),
                ),
            )
            outcome = dict(verdict, trial_id=trial_id)
            self.assets._event(db, principal, event_key, 'team_trial', payload, outcome)
            return outcome


class RecipeTransfers:
    """A recipe proposed elsewhere is an untested candidate there (L02); lists filter scope first (L01)."""

    def __init__(self, assets, *, clock: Callable[[], float] = time.time):
        if type(assets) is not IM.ImprovementStore:
            raise TypeError('concrete_transfer_assets_required')
        self.assets = assets
        self.store = assets.store
        self.clock = clock

    def propose(self, principal, recipe_id: str, to, *, event_key: str) -> dict:
        home = IM._brain(principal)
        destination = target(to)
        if type(recipe_id) is not str or not _REF_SHAPE.fullmatch(recipe_id):
            raise ValueError('invalid_recipe')
        if not _schema_ready(self.store):
            raise PermissionError('recipe_transfers_unavailable')
        destination_hash = IM._hash(destination)
        payload = {'recipe_id': recipe_id, 'target': destination}
        with self.store._Tx(self.store) as db:
            earlier = self.assets._replay(db, home, event_key, 'recipe_transfer', payload)
            if earlier is not None:
                return earlier
            source = db.execute(_READ_RECIPE, (recipe_id, home)).fetchone()
            usable = source is not None and source['status'] == 'active'
            if not usable or source['expires_at'] <= self.clock():
                raise PermissionError('recipe_unavailable')
            found = db.execute(_FIND_TRANSFER, (home, recipe_id, destination_hash)).fetchone()
            if found is not None:
                transfer_id = found['id']
            else:
                transfer_id = _new_id('irt_')
                db.execute(
                    _INSERT_TRANSFER,
                    (
                        transfer_id,
                        home,
                        recipe_id,
                        source['scope_hash'],
                        IM._json(destination),
                        destination_hash,
                        principal.by,
                        self.clock(),
                    ),
                )
            outcome = dict(
                transfer_id=transfer_id,
                recipe_id=recipe_id,
                target=destination,
                evidence='untested',
            )
            self.assets._event(db, principal, event_key, 'recipe_transfer', payload, outcome)
            return outcome

    def for_target(self, principal, to, *, limit: int = 3) -> list:
        """Candidates for exactly this target whose source recipe is active and unexpired (15.3).

        At most `limit` of them, and never more than three.
        """
        home = IM._brain(principal)
        destination = target(to)
        if not _schema_ready(self.store):
            return []
        cap = max(0, min(int(limit), _TRANSFER_LIST_CAP))
        query = (home, IM._hash(destination), self.clock(), cap)
        with closing(self.store._conn()) as db:
            found = db.execute(_LIST_TRANSFERS, query).fetchall()
        return [
            dict(
                transfer_id=row['id'],
                recipe_id=row['recipe_id'],
                target=destination,
                evidence='untested',
            )
            for row in found
        ]
