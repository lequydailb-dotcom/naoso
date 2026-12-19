"""RecipeSources keeps the exact retained source authority of a trial context.

A legitimate current revision may be observed, but old execution stays pinned to its
binding. Any late edit, revoke, schema change or swapped dependency must refuse.
The fixtures are synthetic and never call a model provider.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import importlib.util
import json
import os
import sys
import unittest
from contextlib import closing, contextmanager
from unittest.mock import patch

from improvement_blobs import AssetUnavailable
from improvement_trial_records import HostContextRecords
from resonance_store import Principal

import improvement_store as IM
from improvement_assets import capture_source
import test_improvement_trial_service as fixtures

SKILL_FILE = 'skills/custom/SKILL.md'
SNAPSHOT_FIELDS = {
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
    'authority_hash',
}
OWNER_RULE_KEYS = ('kind', 'ref', 'locator', 'required', 'present', 'hash', 'projection_hash')
# The target observer runs once before binding I/O, then once per fresh pass,
# so its third return is the last one before publication.
LAST_TARGET_PASS = 3


@contextmanager
def after_return(callback, action, *, occurrence=1):
    """Run `action` right after `callback` returns for the n-th time.

    This edits the real scratch authority after slow I/O, without swapping the
    object that owns it.
    """
    outer_profile = sys.getprofile()
    returns = [0]

    def profile(frame, event, result):
        if event == 'return' and frame.f_code is callback.__code__:
            returns[0] += 1
            if returns[0] == occurrence:
                action()
        if outer_profile is not None:
            outer_profile(frame, event, result)

    sys.setprofile(profile)
    try:
        yield
    finally:
        sys.setprofile(outer_profile)


def _without_hash(snapshot):
    return {key: value for key, value in snapshot.items() if key != 'authority_hash'}


def _unavailable():
    from improvement_recipe_sources import RecipeSourceUnavailable

    return RecipeSourceUnavailable


class RecipeSourceTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.DashboardServiceTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.owner = self.f.f.owner
        self.host = self.f.factory(source_selections=self.f.selections)
        self.meta = self.f.create(self.host)
        with closing(self.f.assets.store._conn()) as db:
            context = self.host._row(db, IM._brain(self.owner), self.meta['experiment_id'])
            self.binding = self.host._decode(context)

    def observer(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_recipe_sources'),
            'Concrete RecipeSources observer is missing after legitimate revision',
        )
        from improvement_recipe_sources import RecipeSources

        return RecipeSources(self.host)

    def capture(self, observer=None, **kwargs):
        source_observer = observer if observer is not None else self.observer()
        generation = kwargs.get('expected_generation', self.meta['generation'])
        return source_observer.capture(
            self.owner, self.meta['context_id'], expected_generation=generation
        )

    def revise(self):
        """Make a real owner revision of the target skill and capture it."""
        skill = self.f.f.brain / SKILL_FILE
        revised = skill.read_bytes().replace(
            b'PRIVATE MUTABLE TARGET BODY', b'REVISED MUTABLE TARGET BODY'
        )
        skill.write_bytes(revised)
        source, raw = capture_source(
            self.f.f.brain, 'skill', 'custom', pack_state_dir=self.f.f.state / 'packs-state'
        )
        result = self.f.assets.capture(
            self.owner,
            source,
            raw,
            expected_generation=self.f.target['generation'],
            event_key='recipe-source-revision',
        )
        # The normal warmed mirror has to see the changed skill inventory too.
        sync = self.f.host.system_sync
        skills_dir = self.f.f.brain / 'skills'
        sync._MIRROR_SIG[str(self.f.f.brain)] = sync._mirror_signature(skills_dir)
        return result

    def sql_write(self, statement, arguments=()):
        with closing(self.f.assets.store._conn()) as db:
            db.execute(statement, arguments)
            db.commit()

    def revoke(self):
        self.host.revoke(
            self.owner,
            self.meta['experiment_id'],
            expected_generation=self.meta['generation'],
            event_key='recipe-source-revoke',
        )

    def _binding_stays_unread(self):
        return after_return(self.host.blobs.read, lambda: self.fail('binding must remain unread'))

    def _future_schema(self):
        self.sql_write(
            'UPDATE improvement_schema SET version=? WHERE id=1', (IM.SCHEMA_VERSION + 1,)
        )

    def _retire_target(self, event_key):
        self.f.assets.retire(
            self.owner,
            self.f.target['target_id'],
            expected_generation=self.f.target['generation'],
            event_key=event_key,
        )

    def _edit_owner_rule(self, text):
        self.f.f.write(self.f.f.state, 'user_profile.md', text)

    def _skill_read_only(self):
        """Return a callable that drops the skill's write bits; cleanup restores the mode."""
        skill = self.f.f.brain / SKILL_FILE
        original_mode = skill.stat().st_mode
        self.addCleanup(skill.chmod, original_mode)
        return lambda: skill.chmod(original_mode & ~0o222)

    def test_legitimate_current_revision_is_observed_while_execution_stays_exact(self):
        revised = self.revise()
        self.assertEqual(revised['target_id'], self.f.target['target_id'])
        self.assertGreater(revised['generation'], self.f.target['generation'])
        with self.assertRaises(IM.ConflictError):
            self.host._snapshot_observe(self.owner, self.binding)
        recipe_sources = self.observer()
        snapshot = self.capture(recipe_sources)
        self.assertEqual(snapshot['binding'], self.binding)
        self.assertEqual(snapshot['current_targets'][0]['source_hash'], revised['source_hash'])
        self.assertNotEqual(snapshot['current_capture'], self.binding['capture'])
        self.assertEqual(snapshot['fixture_inventory'], self.binding['fixture_inventory'])
        recipe_sources.check(self.owner, snapshot)

    def test_snapshot_is_exact_private_and_read_only(self):
        recipe_sources = self.observer()
        with closing(self.f.assets.store._conn()) as db:
            dump_before = list(db.iterdump())
        files_before = sorted(str(path) for path in self.f.f.root.rglob('*'))
        snapshot = self.capture(recipe_sources)
        self.assertEqual(set(snapshot), SNAPSHOT_FIELDS)
        self.assertEqual(set(snapshot['sql']), {'context', 'grant', 'policy', 'targets'})
        self.assertEqual(snapshot['authority_hash'], IM._hash(_without_hash(snapshot)))
        recipe_sources.check(self.owner, snapshot)
        self.assertEqual(files_before, sorted(str(path) for path in self.f.f.root.rglob('*')))
        with closing(self.f.assets.store._conn()) as db:
            self.assertEqual(dump_before, list(db.iterdump()))
            calls = db.execute('SELECT count(*) FROM agent_calls').fetchone()[0]
            self.assertEqual(calls, 0)
        # A changed field fails, and so does a changed field with a recomputed hash.
        tampered = copy.deepcopy(snapshot)
        tampered['language'] = 'en'
        with self.assertRaises(IM.ConflictError):
            recipe_sources.check(self.owner, tampered)
        tampered['authority_hash'] = IM._hash(_without_hash(tampered))
        with self.assertRaises(IM.ConflictError):
            recipe_sources.check(self.owner, tampered)

    def test_unrelated_current_discovery_is_fresh_and_old_execution_stays_exact(self):
        recipe_sources = self.observer()
        earlier = self.capture(recipe_sources)
        new_agent = (
            '---\nname: New helper\nrole: Fresh discovery metadata\n---\nPRIVATE AGENT BODY\n'
        )
        self.f.f.write(self.f.f.brain, 'agents/new-helper.md', new_agent)
        latest = self.capture(recipe_sources)
        self.assertNotEqual(latest['current_capture'], earlier['current_capture'])
        self.assertEqual(latest['binding'], self.binding)
        self.assertEqual(latest['owner_rule_hash'], earlier['owner_rule_hash'])
        self.assertIn('New helper', str(latest['current_capture']))
        baseline_text = latest['current_capture']['baseline_context']['content']
        self.assertNotIn('PRIVATE AGENT BODY', baseline_text)
        recipe_sources.check(self.owner, latest)
        with self.assertRaises(IM.ConflictError):
            recipe_sources.check(self.owner, earlier)
        with self.assertRaises(ValueError):
            self.host._snapshot_observe(self.owner, self.binding)

    def test_current_suggest_policy_can_advance_without_authorizing_old_execution(self):
        self.f.assets.set_policy(self.owner, 'off', expected_version=0, event_key='source-off')
        self.f.assets.set_policy(
            self.owner, 'suggest', expected_version=1, event_key='source-suggest'
        )
        snapshot = self.capture()
        self.assertEqual(snapshot['sql']['policy']['version'], 2)
        self.assertEqual(snapshot['binding']['grant']['policy_version'], 0)
        with closing(self.f.assets.store._conn()) as db, self.assertRaises(IM.ConflictError):
            self.host._snapshot_binding(db, self.owner, self.meta['experiment_id'], self.f.ref)

    def test_foreign_owner_brain_and_stale_generation_refuse_before_binding_reads(self):
        recipe_sources = self.observer()
        foreign_principals = (
            Principal('agent', 'agent-1', str(self.f.f.brain)),
            Principal('owner', 'owner-2', str(self.f.f.root / 'foreign')),
        )
        with self._binding_stays_unread():
            for principal in foreign_principals:
                with self.subTest(owner=principal), self.assertRaises(PermissionError):
                    recipe_sources.capture(
                        principal,
                        self.meta['context_id'],
                        expected_generation=self.meta['generation'],
                    )
            with self.assertRaises(IM.ConflictError):
                self.capture(recipe_sources, expected_generation=self.meta['generation'] + 1)

    def test_source_grant_revocation_and_policy_off_refuse_before_binding_reads(self):
        unavailable = _unavailable()
        recipe_sources = self.observer()
        self.f.assets.set_policy(self.owner, 'off', expected_version=0, event_key='source-off')
        with self._binding_stays_unread(), self.assertRaises(unavailable):
            self.capture(recipe_sources)
        self.f.assets.set_policy(
            self.owner, 'suggest', expected_version=1, event_key='source-suggest'
        )
        self.revoke()
        with self._binding_stays_unread():
            with self.assertRaises(IM.ConflictError):
                self.capture(recipe_sources)
            with self.assertRaises(unavailable):
                self.capture(recipe_sources, expected_generation=self.meta['generation'] + 1)

    def test_future_schema_refuses_before_binding_reads(self):
        recipe_sources = self.observer()
        self._future_schema()
        with self._binding_stays_unread(), self.assertRaises(IM.SchemaError):
            self.capture(recipe_sources)

    def test_malformed_current_schema_refuses_before_binding_reads(self):
        recipe_sources = self.observer()
        self.sql_write('DROP TRIGGER improvement_recipe_states_delete')
        with self._binding_stays_unread(), self.assertRaises(IM.ConflictError):
            self.capture(recipe_sources)

    def test_sql_target_retirement_refuses_before_binding_reads(self):
        unavailable = _unavailable()
        recipe_sources = self.observer()
        self._retire_target('recipe-source-retire')
        with self._binding_stays_unread(), self.assertRaises(unavailable):
            self.capture(recipe_sources)

    def test_late_protected_edit_after_binding_read_is_unavailable(self):
        unavailable = _unavailable()
        recipe_sources = self.observer()

        def changed_rule():
            self._edit_owner_rule('Changed actual owner rule.')

        with after_return(HostContextRecords._decode, changed_rule), self.assertRaises(unavailable):
            self.capture(recipe_sources)

    def test_late_fixture_edit_after_current_capture_is_unavailable(self):
        unavailable = _unavailable()
        recipe_sources = self.observer()
        recipe_capture = self.host.context_capture._collector.recipe_capture

        def change_fixture():
            self.f.input.write_bytes(b'{"input":"changed fixture"}')

        with after_return(recipe_capture, change_fixture), self.assertRaises(unavailable):
            self.capture(recipe_sources)

    def test_late_protected_edit_after_fixture_read_is_unavailable(self):
        unavailable = _unavailable()
        recipe_sources = self.observer()
        fixture_read = type(self.host.fixture_observer).__call__

        def late_rule():
            self._edit_owner_rule('Late actual owner rule.')

        with after_return(fixture_read, late_rule), self.assertRaises(unavailable):
            self.capture(recipe_sources)

    def test_late_selected_engine_edit_after_fixture_read_is_unavailable(self):
        unavailable = _unavailable()
        recipe_sources = self.observer()
        fixture_read = type(self.host.fixture_observer).__call__

        def switch_main_model():
            self.f.f.settings['model']['main']['model'] = 'opus'
            self.f.f.save_settings()

        with after_return(fixture_read, switch_main_model), self.assertRaises(unavailable):
            self.capture(recipe_sources)

    def test_final_sql_source_grant_fence_follows_last_target_callback(self):
        recipe_sources = self.observer()
        with (
            after_return(self.host.target_observer, self.revoke, occurrence=LAST_TARGET_PASS),
            self.assertRaises(IM.ConflictError),
        ):
            self.capture(recipe_sources)

    def test_final_sql_target_fence_follows_last_target_callback(self):
        unavailable = _unavailable()
        recipe_sources = self.observer()

        def retire_late():
            self._retire_target('late-source-retire')

        with (
            after_return(self.host.target_observer, retire_late, occurrence=LAST_TARGET_PASS),
            self.assertRaises(unavailable),
        ):
            self.capture(recipe_sources)

    def test_final_schema_fence_follows_last_target_callback(self):
        recipe_sources = self.observer()
        with (
            after_return(
                self.host.target_observer, self._future_schema, occurrence=LAST_TARGET_PASS
            ),
            self.assertRaises(IM.SchemaError),
        ):
            self.capture(recipe_sources)

    def test_actual_target_body_change_without_current_revision_is_unavailable(self):
        unavailable = _unavailable()
        recipe_sources = self.observer()
        skill = self.f.f.brain / SKILL_FILE
        skill.write_bytes(skill.read_bytes() + b'\nUncaptured source change.\n')
        with self.assertRaises(unavailable):
            self.capture(recipe_sources)

    def test_actual_fixture_file_mode_change_revokes_original_inventory(self):
        unavailable = _unavailable()
        recipe_sources = self.observer()
        fixture_mode = self.f.input.stat().st_mode
        self.addCleanup(self.f.input.chmod, fixture_mode)
        self.f.input.chmod(fixture_mode & ~0o222)
        with self.assertRaises(unavailable):
            self.capture(recipe_sources)

    @unittest.skipIf(
        os.name == 'nt', 'Windows directory chmod does not exercise directory permissions'
    )
    def test_actual_root_mode_change_revokes_original_authority(self):
        unavailable = _unavailable()
        recipe_sources = self.observer()
        brain = self.f.f.brain
        brain_mode = brain.stat().st_mode
        self.addCleanup(brain.chmod, brain_mode)
        brain.chmod(brain_mode ^ 0o020)
        with self.assertRaises(unavailable):
            self.capture(recipe_sources)

    def test_protected_file_replacement_with_same_text_revokes_authority(self):
        unavailable = _unavailable()
        recipe_sources = self.observer()
        profile = self.f.f.state / 'user_profile.md'
        twin = profile.with_name('replacement.md')
        twin.write_bytes(profile.read_bytes())
        # Same bytes, new file identity.
        twin.replace(profile)
        with self.assertRaises(unavailable):
            self.capture(recipe_sources)

    def test_retained_dependencies_drift_remains_integrity_error(self):
        unavailable = _unavailable()
        recipe_sources = self.observer()
        retained = self.host.context_capture
        swaps = (
            (self.host, 'selected_engine', lambda: self.binding['engine_config']),
            (self.host, 'target_observer', lambda *args: self.binding['targets']),
            (retained, '_check', lambda: None),
            (retained, '_collector', object()),
            (retained._collector, '_scan', lambda *args: None),
            (
                self.host,
                'fixture_observer',
                lambda *args, **kwargs: self.binding['fixture_inventory'],
            ),
        )
        for holder, attribute, replacement in swaps:
            with self.subTest(name=attribute), patch.object(holder, attribute, replacement):
                with self.assertRaises(IM.ConflictError) as caught:
                    self.capture(recipe_sources)
                self.assertNotIsInstance(caught.exception, unavailable)
        with (
            patch.object(self.f.host.sessions, '_store', None),
            self.assertRaisesRegex(ValueError, 'trial_service_source_lifetime_changed'),
        ):
            self.capture(recipe_sources)

    def test_retained_replacement_during_binding_read_remains_integrity_error(self):
        recipe_sources = self.observer()

        def swap_check():
            setattr(self.host.context_capture, '_check', lambda: None)

        with (
            after_return(HostContextRecords._decode, swap_check),
            self.assertRaises(IM.ConflictError),
        ):
            self.capture(recipe_sources)

    def test_corrupt_historical_ciphertext_is_integrity_error(self):
        from cryptography.fernet import InvalidToken

        unavailable = _unavailable()
        recipe_sources = self.observer()
        brain = IM._brain(self.owner)
        with closing(self.f.assets.store._conn()) as db:
            context = self.host._row(db, brain, self.meta['experiment_id'])
            first_blob = json.loads(context['blob_hashes_json'])[0]
        self.host.blobs._path(brain, first_blob).write_bytes(b'enc:invalid-ciphertext')
        with self.assertRaises((AssetUnavailable, InvalidToken)) as caught:
            self.capture(recipe_sources)
        self.assertNotIsInstance(caught.exception, unavailable)

    def test_actual_source_module_replacement_is_integrity_error(self):
        recipe_sources = self.observer()
        with (
            patch.dict(sys.modules, {'improvement_trial_dashboard': object()}),
            self.assertRaises(IM.ConflictError),
        ):
            self.capture(recipe_sources)

    def test_sql_only_state_uses_current_revision_and_never_reads_sources(self):
        self.revise()
        recipe_sources = self.observer()
        no_decrypt = after_return(
            self.host.blobs.read, lambda: self.fail('SQL state cannot decrypt')
        )
        with no_decrypt, closing(self.f.assets.store._conn()) as db:
            state = recipe_sources._state(
                db, self.owner, self.meta['context_id'], self.meta['generation']
            )
        self.assertEqual(state['targets'][0]['generation'], 2)
        pinned_generations = IM._json({self.f.target['target_id']: 1})
        self.assertEqual(state['context']['target_generations_json'], pinned_generations)

    def test_unsupported_host_is_refused_without_any_source_io(self):
        from improvement_recipe_sources import RecipeSources
        from improvement_trial_host import HostContextStore

        with self.assertRaises(TypeError):
            RecipeSources(object())
        replayed_capture = HostContextStore(
            self.f.assets,
            context_capture=lambda *args: self.binding['capture'],
            selected_engine=lambda: self.binding['engine_config'],
            target_observer=lambda *args: self.binding['targets'],
            fixture_observer=self.host.fixture_observer,
        )
        with self.assertRaises(TypeError):
            RecipeSources(replayed_capture)

    def test_borrowed_collector_cannot_legitimize_caller_engine_or_target_provider(self):
        from improvement_recipe_sources import RecipeSources
        from improvement_trial_host import HostContextStore

        caller_engine = HostContextStore(
            self.f.assets,
            context_capture=self.host.context_capture,
            selected_engine=lambda: self.binding['engine_config'],
            target_observer=self.host.target_observer,
            fixture_observer=self.host.fixture_observer,
        )
        with self.assertRaises(TypeError):
            RecipeSources(caller_engine)
        caller_targets = HostContextStore(
            self.f.assets,
            context_capture=self.host.context_capture,
            selected_engine=self.host.selected_engine,
            target_observer=lambda *args: self.binding['targets'],
            fixture_observer=self.host.fixture_observer,
        )
        with self.assertRaises(TypeError):
            RecipeSources(caller_targets)

    def test_actual_current_target_permissions_are_pinned_in_private_snapshot(self):
        from improvement_trial_file_sources import _authority

        recipe_sources = self.observer()
        writable = self.capture(recipe_sources)
        lock_skill = self._skill_read_only()
        lock_skill()
        read_only = self.capture(recipe_sources)
        self.assertTrue(
            'target_authorities' in writable, 'Current target native authority must be retained'
        )
        self.assertNotEqual(writable['target_authorities'], read_only['target_authorities'])
        expected_authority = {
            'target_id': self.f.target['target_id'],
            'authority': _authority(self.f.f.brain, SKILL_FILE),
        }
        self.assertEqual(read_only['target_authorities'], [expected_authority])
        with self.assertRaises(IM.ConflictError):
            recipe_sources.check(self.owner, writable)

    def test_actual_target_mode_change_during_target_callback_is_unavailable(self):
        unavailable = _unavailable()
        recipe_sources = self.observer()
        lock_skill = self._skill_read_only()
        with after_return(self.host.target_observer, lock_skill), self.assertRaises(unavailable):
            self.capture(recipe_sources)

    def test_dashboard_recipe_capture_rejects_forged_volatile_locator(self):
        from improvement_trial_semantics import capture_semantics

        forged = copy.deepcopy(self.binding['capture'])
        volatile = next(item for item in forged['sources'] if item['ref'] == 'dashboard:volatile')
        volatile['locator'] = {'policy': 'caller-current-clock'}
        resealed = capture_semantics(
            surface=forged['surface'],
            sources=forged['sources'],
            content=forged['baseline_context']['content'],
            complete_plan=True,
        )
        with self.assertRaises(ValueError):
            self.host.context_capture.recipe_capture(
                self.owner, resealed['surface'], self.binding['targets'], frozen_capture=resealed
            )

    def test_actual_target_permissions_changed_after_binding_read_are_unavailable(self):
        unavailable = _unavailable()
        recipe_sources = self.observer()
        lock_skill = self._skill_read_only()
        with after_return(HostContextRecords._decode, lock_skill), self.assertRaises(unavailable):
            self.capture(recipe_sources)

    def test_actual_target_permission_change_after_last_engine_read_is_unavailable(self):
        unavailable = _unavailable()
        recipe_sources = self.observer()
        lock_skill = self._skill_read_only()
        with (
            after_return(self.host.selected_engine, lock_skill, occurrence=3),
            self.assertRaises(unavailable),
        ):
            self.capture(recipe_sources)

    def test_actual_target_parent_replacement_during_callback_is_unavailable(self):
        unavailable = _unavailable()
        recipe_sources = self.observer()
        folder = self.f.f.brain / 'skills/custom'
        moved_aside = folder.with_name('old-custom')
        self.assertTrue(folder.resolve().is_relative_to(self.f.f.root.resolve()))

        def swap_folder():
            # Same file inside a brand new directory.
            folder.rename(moved_aside)
            folder.mkdir()
            (moved_aside / 'SKILL.md').rename(folder / 'SKILL.md')
            moved_aside.rmdir()

        with after_return(self.host.target_observer, swap_folder), self.assertRaises(unavailable):
            self.capture(recipe_sources)

    def test_injected_target_acl_projection_drift_is_unavailable(self):
        import improvement_trial_file_sources as files

        unavailable = _unavailable()
        recipe_sources = self.observer()
        real_acl_hash = files._acl_hash
        skill = self.f.f.brain / SKILL_FILE
        drifted = []

        def acl_hash(observed):
            if drifted and observed == skill:
                return 'e' * 64
            return real_acl_hash(observed)

        # Fault injection targets the ACL projection fence, not a real native ACL edit.
        with (
            patch.object(files, '_acl_hash', acl_hash),
            after_return(self.host.selected_engine, lambda: drifted.append(True), occurrence=3),
            self.assertRaises(unavailable),
        ):
            self.capture(recipe_sources)

    def test_same_brain_different_actor_is_rejected_by_authenticated_binding(self):
        unavailable = _unavailable()
        recipe_sources = self.observer()
        decodes = []
        same_brain_other_actor = Principal('owner', 'other-owner', str(self.f.f.brain))
        with (
            after_return(HostContextRecords._decode, lambda: decodes.append(True)),
            self.assertRaises(AssetUnavailable) as caught,
        ):
            recipe_sources.capture(
                same_brain_other_actor,
                self.meta['context_id'],
                expected_generation=self.meta['generation'],
            )
        self.assertEqual(decodes, [True])
        self.assertNotIsInstance(caught.exception, unavailable)

    def test_retained_goal_store_connection_callback_drift_is_integrity_error(self):
        recipe_sources = self.observer()
        real_conn = self.f.assets.store._conn

        def wrapped_conn():
            return real_conn()

        with (
            patch.object(self.f.assets.store, '_conn', wrapped_conn),
            self.assertRaises(IM.ConflictError),
        ):
            self.capture(recipe_sources)

    def test_owner_rule_hash_validates_complete_v2_and_preserves_archive_order(self):
        from improvement_recipe_sources import owner_rule_hash

        capture = self.binding['capture']
        protected = [source for source in capture['sources'] if source['role'] == 'protected']
        expected = IM._hash([{key: source[key] for key in OWNER_RULE_KEYS} for source in protected])
        self.assertEqual(owner_rule_hash(capture), expected)
        coverage_unknown = copy.deepcopy(capture)
        coverage_unknown['baseline_context']['coverage'] = 'unknown'
        with self.assertRaises(PermissionError):
            owner_rule_hash(coverage_unknown)
        version_one = copy.deepcopy(capture)
        version_one['version'] = 1
        with self.assertRaises(ValueError):
            owner_rule_hash(version_one)


if __name__ == '__main__':
    unittest.main()
