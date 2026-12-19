"""Where a historical recipe may still read its sources from, checked fresh each time.

Running a recipe again needs two separate things: permission to execute (the grant) and proof that the sources
it was built from are still the owner's current ones. This module only does the second. Every answer comes from
the concrete dashboard collectors wired up by `dashboard_host`, never from callbacks a caller hands in.
"""

from __future__ import annotations

import inspect
import json
import re
import sys
import types
from contextlib import closing

import improvement_cases as IC
import improvement_store as IM
from improvement_blobs import AssetUnavailable
from improvement_blobs import RevisionBlobs
from improvement_claude import ClaudeTrialAdapter
from improvement_operation_schema import assert_installed
from improvement_trial_dashboard import DashboardContextCapture
from improvement_trial_file_sources import BrainFileFixtures
from improvement_trial_file_sources import _authority as native_authority
from improvement_trial_file_sources import _root as brain_root
from improvement_trial_host import TARGET_FIELDS
from improvement_trial_host import HostContextStore
from improvement_trial_records import HostContextRecords
from improvement_trial_records import _brain as owner_brain
from improvement_trial_semantics import validate_capture
from improvement_trial_service import _RetainedDashboard
from improvement_trial_service import dashboard_host
from improvement_trial_sources import validate_inventory
from resonance_store import GoalStore

# Refusal codes. Callers and tests match on these exact strings.
_NEED_COMPLETE_CAPTURE = 'recipe_complete_semantic_capture_required'
_NEED_CONCRETE = 'concrete_recipe_sources_required'
_DEPENDENCIES_CHANGED = 'recipe_source_dependencies_changed'
_TARGET_MAP_CORRUPT = 'recipe_context_targets_corrupt'
_BAD_CONTEXT_ID = 'invalid_recipe_context'
_BAD_GENERATION = 'invalid_recipe_context_generation'
_NO_CONTEXT = 'recipe_context_unavailable'
_NO_GRANT = 'recipe_source_grant_unavailable'
_STALE_GENERATION = 'recipe_context_generation_stale'
_NEED_SUGGEST_MODE = 'recipe_suggest_required'
_NO_TARGET = 'recipe_source_target_unavailable'
_OUTSIDE_FAILED = 'recipe_external_source_unavailable'
_ROOT_MOVED = 'recipe_target_root_changed'
_TARGETS_MOVED = 'recipe_current_target_changed'
_ENGINE_UNSUPPORTED = 'recipe_engine_unavailable'
_LIFETIME_UNSUPPORTED = 'recipe_source_lifetime_unsupported'
_MEMBERSHIP_CORRUPT = 'recipe_context_membership_corrupt'
_ORIGINAL_TARGET_MOVED = 'recipe_original_target_changed'
_ENGINE_SWITCHED = 'recipe_engine_changed'
_RULES_CHANGED = 'recipe_owner_rules_changed'
_FIXTURES_CHANGED = 'recipe_fixture_inventory_changed'
_SOURCES_FLICKER = 'recipe_current_source_changed'
_SQL_CHANGED = 'recipe_source_sql_changed'
_SNAPSHOT_CORRUPT = 'recipe_source_snapshot_corrupt'
_SNAPSHOT_STALE = 'recipe_source_snapshot_changed'

# Only skill targets are recipe sources, and only their SKILL.md file.
_SKILL_FILE = re.compile(r'skills/[a-z0-9][a-z0-9_-]{0,127}/SKILL\.md\Z')

# Fields of a protected source that make up the owner's rules; anything else may change freely.
_RULE_KEYS = ('kind', 'ref', 'locator', 'required', 'present', 'hash', 'projection_hash')

# Modules whose identity is pinned when the observer is built: swapping one later is tampering.
_PINNED_MODULES = (
    'improvement_trial_service',
    'improvement_trial_dashboard',
    'improvement_trial_host',
    'improvement_trial_records',
    'improvement_trial_file_sources',
)

_BINDING_FIELDS = frozenset(
    ('capture', 'engine_config', 'targets', 'fixture_inventory', 'scope', 'grant')
)
_SCOPE_FIELDS = frozenset(
    (
        'version',
        'brain_id',
        'experiment_id',
        'surface',
        'target_ids',
        'source_plan_hash',
        'source_refs',
    )
)
_GRANT_FIELDS = frozenset(
    (
        'version',
        'scope_hash',
        'sources',
        'targets',
        'engine_config_hash',
        'baseline_context_hash',
        'policy_version',
        'actor',
        'fixture_inventory',
    )
)
_SNAPSHOT_BODY = (
    'version',
    'context_id',
    'context_generation',
    'binding_hash',
    'source_scope_hash',
    'engine_config_hash',
    'language',
    'owner_rule_hash',
    'binding',
    'current_capture',
    'current_targets',
    'target_authorities',
    'fixture_inventory',
    'sql',
)
_SNAPSHOT_FIELDS = frozenset(_SNAPSHOT_BODY + ('authority_hash',))
_MAX_TARGETS = 20


class RecipeSourceUnavailable(AssetUnavailable):
    """The original sources can no longer be vouched for by the outside world."""


def _require_complete(capture):
    if capture['baseline_context']['coverage'] != 'complete':
        raise PermissionError(_NEED_COMPLETE_CAPTURE)


def owner_rule_hash(capture):
    """Hash of the owner's protected rules inside a complete semantic capture."""
    checked = validate_capture(capture)
    _require_complete(checked)
    protected = [entry for entry in checked['sources'] if entry['role'] == 'protected']
    return IM._hash([{key: entry[key] for key in _RULE_KEYS} for entry in protected])


def _callable_identity(value):
    """(bound instance, function, code) of a callable, so a rebound method or patched body is noticed."""
    target = getattr(value, '__func__', value)
    return (getattr(value, '__self__', None), target, getattr(target, '__code__', None))


def _is_concrete_host(host) -> bool:
    # Order matters: the type of `host` is confirmed before any of its attributes is touched.
    if type(host) is not HostContextStore:
        return False
    assets = host.assets
    if (
        type(assets) is not IM.ImprovementStore
        or type(host.store) is not GoalStore
        or type(host.blobs) is not RevisionBlobs
        or assets.store is not host.store
        or assets.blobs is not host.blobs
    ):
        return False
    retained = host.context_capture
    return (
        type(retained) is _RetainedDashboard
        and type(retained._collector) is DashboardContextCapture
        and type(host.fixture_observer) is BrainFileFixtures
    )


def _refuse():
    raise TypeError(_NEED_CONCRETE)


class RecipeSources:
    def __init__(self, host: HostContextStore):
        if not _is_concrete_host(host):
            _refuse()
        self.host = host
        self.store = host.store
        retained = host.context_capture
        collector = retained._collector
        fixtures = host.fixture_observer
        self._require_factory_callbacks(host, retained, collector)
        self._pin(host, retained, collector, fixtures)
        self._confirm_dependencies()

    @staticmethod
    def _require_factory_callbacks(host, retained, collector):
        # A concrete collector must not lend its authority to a callback the caller wrote: every callback has to be
        # the exact closure `dashboard_host` builds, closed over this very host's assets and main object.
        built_by_factory = {}
        for constant in dashboard_host.__code__.co_consts:
            if isinstance(constant, types.CodeType):
                built_by_factory[constant.co_name] = constant
        for function, expected_name in (
            (retained._check, 'current_sources'),
            (host.selected_engine, 'selected_engine'),
            (host.target_observer, 'targets'),
        ):
            if type(function) is not types.FunctionType:
                _refuse()
            if function.__code__ is not built_by_factory[expected_name]:
                _refuse()
        engine_vars = inspect.getclosurevars(host.selected_engine).nonlocals
        target_vars = inspect.getclosurevars(host.target_observer).nonlocals
        check_vars = inspect.getclosurevars(retained._check).nonlocals
        wired_correctly = (
            engine_vars.get('current_sources') is retained._check
            and target_vars.get('current_sources') is retained._check
            and target_vars.get('assets') is host.assets
            and check_vars.get('assets') is host.assets
            and engine_vars.get('main') is collector.host
            and check_vars.get('main') is collector.host
        )
        if not wired_correctly:
            _refuse()

    def _pin(self, host, retained, collector, fixtures):
        """Record everything the answers depend on, so later drift is caught instead of trusted."""
        self._pinned_modules = {name: sys.modules[name] for name in _PINNED_MODULES}
        members = [(self, 'host', host), (self, 'store', host.store)]
        for name in (
            'assets',
            'store',
            'blobs',
            'context_capture',
            'selected_engine',
            'target_observer',
            'fixture_observer',
        ):
            members.append((host, name, getattr(host, name)))
        members.extend(
            [
                (host.assets, 'store', host.store),
                (host.assets, 'blobs', host.blobs),
                (retained, '_collector', collector),
                (retained, '_check', retained._check),
                (host.blobs, 'encrypt', host.blobs.encrypt),
                (host.blobs, 'decrypt', host.blobs.decrypt),
            ]
        )
        for name in ('host', 'sql', 'plugins'):
            members.append((collector, name, getattr(collector, name)))
        self._pinned_members = members
        paths = [(host.store, 'path', host.store.path), (host.blobs, 'root', host.blobs.root)]
        for name in ('project_root', 'state_root', 'native_user_root'):
            paths.append((collector, name, getattr(collector, name)))
        self._pinned_paths = paths
        watched = (
            (host, ('_decode', 'selected_engine', 'target_observer')),
            (host.store, ('_conn',)),
            (host.blobs, ('read',)),
            (retained, ('_check', '__call__', 'revalidate', 'recipe_capture')),
            (collector, ('__call__', 'revalidate', 'recipe_capture', '_capture', '_scan')),
            (fixtures, ('__call__', '_capture', 'capture')),
        )
        self._pinned_callables = [
            (owner, name, _callable_identity(getattr(owner, name)))
            for owner, names in watched
            for name in names
        ]

    def _drifted(self) -> bool:
        for name, module in self._pinned_modules.items():
            if sys.modules.get(name) is not module:
                return True
        for owner, name, value in self._pinned_members:
            if getattr(owner, name, None) is not value:
                return True
        for owner, name, value in self._pinned_paths:
            if getattr(owner, name, None) != value:
                return True
        for owner, name, identity in self._pinned_callables:
            if _callable_identity(getattr(owner, name, None)) != identity:
                return True
        return False

    def _confirm_dependencies(self):
        if self._drifted():
            raise IM.ConflictError(_DEPENDENCIES_CHANGED)
        self.host.context_capture._check()

    @staticmethod
    def _require_generations(generations):
        if type(generations) is not dict or not 1 <= len(generations) <= _MAX_TARGETS:
            raise AssetUnavailable(_TARGET_MAP_CORRUPT)
        for target_id, generation in generations.items():
            if (
                type(target_id) is not str
                or not IC._ID.fullmatch(target_id)
                or type(generation) is not int
                or generation < 1
            ):
                raise AssetUnavailable(_TARGET_MAP_CORRUPT)

    def _state(self, connection, principal, context_id, expected_generation):
        """Fences that need nothing but SQL, so a destination owner can run them inside its own transaction."""
        brain = owner_brain(principal)
        if type(context_id) is not str or not IC._ID.fullmatch(context_id):
            raise ValueError(_BAD_CONTEXT_ID)
        if type(expected_generation) is not int or expected_generation < 1:
            raise ValueError(_BAD_GENERATION)
        assert_installed(connection)
        keys = (context_id, brain)
        context_row = connection.execute(
            'SELECT * FROM improvement_trial_contexts WHERE id=? AND brain_id=?', keys
        ).fetchone()
        if context_row is None:
            raise PermissionError(_NO_CONTEXT)
        context = dict(context_row)
        grant_row = connection.execute(
            'SELECT * FROM improvement_trial_context_grants WHERE context_id=? AND brain_id=?', keys
        ).fetchone()
        if grant_row is None:
            raise RecipeSourceUnavailable(_NO_GRANT)
        grant = dict(grant_row)
        if grant['generation'] != expected_generation:
            raise IM.ConflictError(_STALE_GENERATION)
        if grant['status'] != 'active':
            raise RecipeSourceUnavailable(_NO_GRANT)
        stored_policy = connection.execute(
            'SELECT * FROM improvement_policies WHERE brain_id=?', (brain,)
        ).fetchone()
        if stored_policy is None:
            policy = self.host.assets._policy(connection, brain)
        else:
            policy = dict(stored_policy)
        if policy['mode'] != 'suggest':
            raise RecipeSourceUnavailable(_NEED_SUGGEST_MODE)
        generations = json.loads(context['target_generations_json'])
        self._require_generations(generations)
        slots = ','.join('?' * len(generations))
        query = (
            f'SELECT * FROM improvement_targets WHERE brain_id=? AND id IN ({slots})'
            " AND status='live' AND kind='skill'"
            " AND ownership IN ('user_protected','user_managed') ORDER BY id"
        )
        targets = [dict(row) for row in connection.execute(query, (brain, *sorted(generations)))]
        if len(targets) != len(generations):
            raise RecipeSourceUnavailable(_NO_TARGET)
        if not all(_SKILL_FILE.fullmatch(row['canonical_ref']) for row in targets):
            raise RecipeSourceUnavailable(_NO_TARGET)
        for row in targets:
            revision = connection.execute(
                'SELECT * FROM improvement_revisions WHERE id=? AND target_id=? AND brain_id=?',
                (row['current_revision_id'], row['id'], brain),
            ).fetchone()
            if revision is None or revision['content_hash'] != row['source_hash']:
                raise RecipeSourceUnavailable(_NO_TARGET)
        return {'context': context, 'grant': grant, 'policy': policy, 'targets': targets}

    def _call_outside(self, function, *args, **kwargs):
        """Run one outside observation between two dependency checks; any refusal it raises means unavailable."""
        self._confirm_dependencies()
        try:
            answer = function(*args, **kwargs)
        except (ValueError, PermissionError, OSError, IM.ConflictError, AssetUnavailable) as error:
            self._confirm_dependencies()
            raise RecipeSourceUnavailable(_OUTSIDE_FAILED) from error
        self._confirm_dependencies()
        return IC._frozen(answer)

    @staticmethod
    def _native_authorities(principal, targets):
        root = brain_root(principal)
        authorities = []
        for target in targets:
            authority = native_authority(root, target['canonical_ref'])
            authorities.append({'target_id': target['id'], 'authority': authority})
        # The brain root moving while we looked would make the authorities above meaningless.
        if brain_root(principal) != root:
            raise PermissionError(_ROOT_MOVED)
        return authorities

    def _current_targets(self, principal, sql):
        expected = [{field: row[field] for field in TARGET_FIELDS} for row in sql['targets']]
        ids = [row['id'] for row in expected]
        authorities_before = self._call_outside(self._native_authorities, principal, expected)
        observed = self._call_outside(self.host.target_observer, principal, ids)
        authorities_after = self._call_outside(self._native_authorities, principal, expected)
        if observed != expected or authorities_after != authorities_before:
            raise RecipeSourceUnavailable(_TARGETS_MOVED)
        return observed, authorities_before

    def _current_engine(self):
        config = self._call_outside(self.host.selected_engine)
        # Constructing the adapter validates the shape; nothing native is executed.
        ClaudeTrialAdapter(config)
        if config['provider'] != 'anthropic-cli' or config['engine_id'] != 'claude-sdk':
            raise RecipeSourceUnavailable(_ENGINE_UNSUPPORTED)
        return config

    @staticmethod
    def _require_supported_refs(refs, inventory, raw_inventory):
        # Only brain files that must match their current version can be re-read later.
        if type(refs) is not list or not refs:
            raise PermissionError(_LIFETIME_UNSUPPORTED)
        if any(type(ref) is not str for ref in refs) or refs != sorted(set(refs)):
            raise PermissionError(_LIFETIME_UNSUPPORTED)
        if len(inventory) != len(refs) or raw_inventory != inventory:
            raise PermissionError(_LIFETIME_UNSUPPORTED)
        if {entry['source_ref'] for entry in inventory} != set(refs):
            raise PermissionError(_LIFETIME_UNSUPPORTED)
        for entry in inventory:
            if entry['freshness_policy'] != 'require_current_version':
                raise PermissionError(_LIFETIME_UNSUPPORTED)
            if not entry['source_ref'].startswith('brain-file:'):
                raise PermissionError(_LIFETIME_UNSUPPORTED)

    @staticmethod
    def _membership_intact(principal, context, capture, generations, refs, inventory, binding):
        scope, grant, targets = binding['scope'], binding['grant'], binding['targets']
        wanted_scope = {
            'version': 1,
            'brain_id': owner_brain(principal),
            'experiment_id': context['experiment_id'],
            'surface': capture['surface'],
            'target_ids': sorted(generations),
            'source_plan_hash': capture['plan_hash'],
            'source_refs': refs,
        }
        if scope != wanted_scope or type(scope['version']) is not int:
            return False
        if type(grant['version']) is not int or grant['version'] != 1:
            return False
        if targets != sorted(targets, key=lambda target: target['id']):
            return False
        if {target['id']: target['generation'] for target in targets} != generations:
            return False
        wanted_grant = {
            'version': 1,
            'scope_hash': context['scope_hash'],
            'sources': capture['sources'],
            'targets': targets,
            'engine_config_hash': context['engine_config_hash'],
            'baseline_context_hash': context['context_hash'],
            'policy_version': context['policy_version'],
            'actor': principal.by,
            'fixture_inventory': inventory,
        }
        if grant != wanted_grant:
            return False
        request = {
            'experiment_id': context['experiment_id'],
            'surface': capture['surface'],
            'target_ids': scope['target_ids'],
            'source_refs': refs,
        }
        return context['request_hash'] == IM._hash(request)

    def _authenticate_binding(self, principal, sql, binding):
        """Prove the stored binding really belongs to this context. Whether its revisions are still current is a
        separate question, answered elsewhere."""
        IC._fields(binding, _BINDING_FIELDS)
        capture = validate_capture(binding['capture'])
        language = capture['surface'].get('language')
        if language not in ('vi', 'en'):
            raise PermissionError(_NEED_COMPLETE_CAPTURE)
        _require_complete(capture)
        context = sql['context']
        IC._fields(binding['scope'], _SCOPE_FIELDS)
        IC._fields(binding['grant'], _GRANT_FIELDS)
        generations = json.loads(context['target_generations_json'])
        refs = binding['scope']['source_refs']
        inventory = validate_inventory(binding['fixture_inventory'])
        self._require_supported_refs(refs, inventory, binding['fixture_inventory'])
        stored_targets = binding['targets']
        if type(stored_targets) is not list or len(stored_targets) != len(generations):
            raise AssetUnavailable(_MEMBERSHIP_CORRUPT)
        for target in stored_targets:
            IC._fields(target, TARGET_FIELDS)
        if not self._membership_intact(
            principal, context, capture, generations, refs, inventory, binding
        ):
            raise AssetUnavailable(_MEMBERSHIP_CORRUPT)
        for original, current in zip(stored_targets, sql['targets']):
            for field in ('id', 'kind', 'canonical_ref', 'ownership'):
                if original[field] != current[field]:
                    raise RecipeSourceUnavailable(_ORIGINAL_TARGET_MOVED)
        return capture, inventory, owner_rule_hash(capture), language

    def _read_sql(self, principal, context_id, expected_generation):
        with closing(self.store._conn()) as connection:
            return self._state(connection, principal, context_id, expected_generation)

    def capture(self, principal, context_id, *, expected_generation):
        self._confirm_dependencies()
        sql = self._read_sql(principal, context_id, expected_generation)
        targets, target_authorities = self._current_targets(principal, sql)
        engine = self._current_engine()
        binding = HostContextRecords._decode(self.host, sql['context'])
        self._confirm_dependencies()
        original, inventory, rules, language = self._authenticate_binding(principal, sql, binding)
        if engine != binding['engine_config']:
            raise RecipeSourceUnavailable(_ENGINE_SWITCHED)

        def look_again():
            # One full observation: semantic capture, fixtures, then engine and targets once more.
            fresh = self._call_outside(
                self.host.context_capture.recipe_capture,
                principal,
                original['surface'],
                targets,
                frozen_capture=original,
            )
            if owner_rule_hash(fresh) != rules:
                raise RecipeSourceUnavailable(_RULES_CHANGED)
            observed_fixtures = self._call_outside(
                self.host.fixture_observer,
                principal,
                binding['scope']['source_refs'],
                frozen_inventory=inventory,
            )
            if observed_fixtures != inventory:
                raise RecipeSourceUnavailable(_FIXTURES_CHANGED)
            if self._current_engine() != engine:
                raise RecipeSourceUnavailable(_SOURCES_FLICKER)
            if self._current_targets(principal, sql) != (targets, target_authorities):
                raise RecipeSourceUnavailable(_SOURCES_FLICKER)
            return fresh

        # Two identical observations in a row: a source that flickers between them is not stable enough to trust.
        first = look_again()
        if look_again() != first:
            raise RecipeSourceUnavailable(_SOURCES_FLICKER)
        self._confirm_dependencies()
        if self._read_sql(principal, context_id, expected_generation) != sql:
            raise RecipeSourceUnavailable(_SQL_CHANGED)
        context = sql['context']
        body = {
            'version': 1,
            'context_id': context_id,
            'context_generation': expected_generation,
            'binding_hash': context['binding_hash'],
            'source_scope_hash': context['scope_hash'],
            'engine_config_hash': context['engine_config_hash'],
            'language': language,
            'owner_rule_hash': rules,
            'binding': binding,
            'current_capture': first,
            'current_targets': targets,
            'target_authorities': target_authorities,
            'fixture_inventory': inventory,
            'sql': sql,
        }
        body['authority_hash'] = IM._hash({key: body[key] for key in _SNAPSHOT_BODY})
        return body

    def check(self, principal, snapshot):
        """Re-capture now and insist the result equals `snapshot` exactly."""
        frozen = IC._frozen(snapshot)
        if not self._snapshot_well_formed(frozen):
            raise IM.ConflictError(_SNAPSHOT_CORRUPT)
        again = self.capture(
            principal, frozen['context_id'], expected_generation=frozen['context_generation']
        )
        if again != frozen:
            raise IM.ConflictError(_SNAPSHOT_STALE)

    @staticmethod
    def _snapshot_well_formed(frozen) -> bool:
        if type(frozen) is not dict or set(frozen) != _SNAPSHOT_FIELDS:
            return False
        if type(frozen['version']) is not int or frozen['version'] != 1:
            return False
        body = {key: value for key, value in frozen.items() if key != 'authority_hash'}
        return frozen['authority_hash'] == IM._hash(body)
