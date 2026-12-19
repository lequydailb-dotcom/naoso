"""Owner-facing view of archived recipes: metadata and the revocable state, nothing more.

No recipe body, source text or native artefact is reachable from here.
"""

from __future__ import annotations

import time
from contextlib import closing

import improvement_store as IM
from improvement_experiments import _generation, _identifier
from improvement_trial_records import _brain

# Recipe columns copied as-is into every public description.
_EXPOSED_COLUMNS = (
    'manifest_hash',
    'experiment_id',
    'context_id',
    'target_id',
    'base_revision_id',
    'candidate_id',
    'comparison_report_id',
    'scope_hash',
    'engine_config_hash',
    'owner_rule_hash',
    'target_protected_hash',
    'language',
    'verdict',
    'checked_at',
    'expires_at',
    'created_at',
)
# A successor must serve exactly the same slot as the recipe it replaces.
_SAME_SLOT_COLUMNS = (
    'target_id',
    'scope_hash',
    'engine_config_hash',
    'language',
    'owner_rule_hash',
)
_FINAL_STATUSES = ('revoked', 'expired', 'superseded', 'erased')
# Schema versions that carry the recipe tables (9 introduced them).
_RECIPE_SCHEMAS = frozenset(range(9, 18))

_STATE_SQL = 'SELECT * FROM improvement_recipe_states WHERE recipe_id=? AND brain_id=?'
_GRANT_SQL = 'SELECT * FROM improvement_trial_context_grants WHERE context_id=? AND brain_id=?'
_ADVANCE_SQL = (
    'UPDATE improvement_recipe_states SET status=?,generation=generation+1,reason=?,'
    'successor_id=?,changed_at=? WHERE recipe_id=? AND brain_id=? AND generation=?'
)


def _unavailability(row, status, source_status):
    """Why the recipe cannot be used right now, or None when it can."""
    if status == 'unavailable':
        return 'source_revoked'
    if status in _FINAL_STATUSES:
        return status
    if row['expires_at'] <= time.time():
        return 'expired'
    if source_status != 'active':
        return 'source_revoked'
    return None


class RecipeRecords:
    def __init__(self, assets):
        if type(assets) is not IM.ImprovementStore:
            raise TypeError('concrete_recipe_assets_required')
        self.assets = assets
        self.store = assets.store

    def _schema_ready(self):
        return IM._schema_version(self.store) in _RECIPE_SCHEMAS

    @staticmethod
    def _fetch_recipe(connection, brain, recipe_id):
        found = connection.execute(
            'SELECT * FROM improvement_recipes WHERE id=? AND brain_id=?', (recipe_id, brain)
        ).fetchone()
        if found is None:
            raise PermissionError('recipe_unavailable')
        return found

    @staticmethod
    def _describe(connection, row):
        owner = row['brain_id']
        state = connection.execute(_STATE_SQL, (row['id'], owner)).fetchone()
        grant = connection.execute(_GRANT_SQL, (row['context_id'], owner)).fetchone()
        complete = state is not None and grant is not None
        status = state['status'] if complete else 'unavailable'
        source_status = grant['status'] if complete else 'unavailable'
        description = {'recipe_id': row['id']}
        description.update((column, row[column]) for column in _EXPOSED_COLUMNS)
        description['record_status'] = status
        for field in ('generation', 'reason', 'successor_id'):
            description[field] = state[field] if state is not None else None
        description['source_grant_status'] = source_status
        description['unavailability_reason'] = _unavailability(row, status, source_status)
        description['authority_status'] = 'not_checked'
        description['business_proof'] = False
        return description

    def get(self, principal, recipe_id):
        brain = _brain(principal)
        _identifier(recipe_id)
        if not self._schema_ready():
            raise PermissionError('recipe_unavailable')
        with closing(self.store._conn()) as connection:
            recipe = self._fetch_recipe(connection, brain, recipe_id)
            return self._describe(connection, recipe)

    def list(self, principal, *, cursor=None, limit=50):
        brain = _brain(principal)
        valid_limit = type(limit) is int and 1 <= limit <= 100
        if not valid_limit:
            raise ValueError('invalid_recipe_limit')
        if cursor is not None:
            _identifier(cursor)
        if not self._schema_ready():
            return {'items': [], 'next_cursor': None}
        with closing(self.store._conn()) as connection:
            # One extra row tells whether another page exists.
            page = connection.execute(
                'SELECT * FROM improvement_recipes WHERE brain_id=? AND id>? ORDER BY id LIMIT ?',
                (brain, cursor or '', limit + 1),
            ).fetchall()
            items = [self._describe(connection, recipe) for recipe in page[:limit]]
        has_more = len(page) > limit
        return {'items': items, 'next_cursor': items[-1]['recipe_id'] if has_more else None}

    @classmethod
    def _check_successor(cls, connection, brain, recipe, recipe_id, successor_id):
        successor = cls._fetch_recipe(connection, brain, successor_id)
        view = cls._describe(connection, successor)
        usable = (
            successor_id != recipe_id
            and view['record_status'] == 'active'
            and view['unavailability_reason'] is None
            and all(recipe[column] == successor[column] for column in _SAME_SLOT_COLUMNS)
        )
        if not usable:
            raise PermissionError('recipe_successor_unavailable')

    def _change_state(self, principal, recipe_id, successor_id, expected_generation, event_key):
        from resonance_store import GoalStore

        brain = _brain(principal)
        _identifier(recipe_id)
        _generation(expected_generation)
        replacing = successor_id is not None
        if replacing:
            _identifier(successor_id)
        if type(self.store) is not GoalStore or not self._schema_ready():
            raise PermissionError('recipe_writer_unavailable')
        operation = 'recipe_supersede' if replacing else 'recipe_revoke'
        payload = {'recipe_id': recipe_id, 'expected_generation': expected_generation}
        if replacing:
            payload['successor_id'] = successor_id
        with self.store._Tx(self.store) as connection:
            earlier = self.assets._replay(connection, brain, event_key, operation, payload)
            if earlier is not None:
                return earlier
            recipe = self._fetch_recipe(connection, brain, recipe_id)
            state = connection.execute(_STATE_SQL, (recipe_id, brain)).fetchone()
            fresh = (
                state is not None
                and state['generation'] == expected_generation
                and state['status'] == 'active'
            )
            if not fresh:
                raise IM.ConflictError('recipe_generation_stale')
            if replacing:
                self._check_successor(connection, brain, recipe, recipe_id, successor_id)
            new_status, why = (
                ('superseded', 'superseded') if replacing else ('revoked', 'owner_revoked')
            )
            changed_at = max(time.time(), recipe['created_at'])
            connection.execute(
                _ADVANCE_SQL,
                (new_status, why, successor_id, changed_at, recipe_id, brain, expected_generation),
            )
            outcome = {
                'recipe_id': recipe_id,
                'generation': expected_generation + 1,
                'status': new_status,
                'authority_status': 'not_checked',
                'business_proof': False,
            }
            if replacing:
                outcome['successor_id'] = successor_id
            self.assets._event(connection, principal, event_key, operation, payload, outcome)
            return outcome

    def revoke(self, principal, recipe_id, *, expected_generation, event_key):
        return self._change_state(principal, recipe_id, None, expected_generation, event_key)

    def supersede(self, principal, recipe_id, successor_id, *, expected_generation, event_key):
        return self._change_state(
            principal, recipe_id, successor_id, expected_generation, event_key
        )
