"""Retained source authority in concrete form; synthetic fixtures never query a provider."""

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

import improvement_store as improvement_store_mod
from improvement_assets import capture_source
import test_improvement_trial_service as fixture_module


@contextmanager
def after_return(callback, action, *, occurrence=1):
    """Change real scratch authority once slow I/O is done, without replacing its owner."""
    previous = sys.getprofile()
    calls = 0

    def settings(frame, event, result):
        nonlocal calls
        if event == 'return' and frame.f_code is callback.__code__:
            calls += 1
            if calls == occurrence:
                action()
        if previous is not None:
            previous(frame, event, result)

    sys.setprofile(settings)
    try:
        yield
    finally:
        sys.setprofile(previous)


class RecipeSourceTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture_module.DashboardServiceTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.owner = self.f.f.owner
        self.host = self.f.factory(source_selections=self.f.selections)
        self.meta = self.f.create(self.host)
        with closing(self.f.assets.store._conn()) as conn:
            db_row = self.host._row(
                conn, improvement_store_mod._brain(self.owner), self.meta['experiment_id']
            )
            self.binding = self.host._decode(db_row)

    def revise(self):
        file_path = self.f.f.brain / 'skills/custom/SKILL.md'
        file_path.write_bytes(
            file_path.read_bytes().replace(
                b'PRIVATE MUTABLE TARGET BODY', b'REVISED MUTABLE TARGET BODY'
            )
        )
        origin, unparsed = capture_source(
            self.f.f.brain, 'skill', 'custom', pack_state_dir=self.f.f.state / 'packs-state'
        )
        outcome = self.f.assets.capture(
            self.owner,
            origin,
            unparsed,
            expected_generation=self.f.target['generation'],
            event_key='recipe-source-revision',
        )
        # A normally warmed mirror has to notice the changed skill inventory.
        sync = self.f.host.system_sync
        sync._MIRROR_SIG[str(self.f.f.brain)] = sync._mirror_signature(self.f.f.brain / 'skills')
        return outcome

    def capture(self, observer=None, **named):
        return (observer or self.observer()).capture(
            self.owner,
            self.meta['context_id'],
            expected_generation=named.get('expected_generation', self.meta['generation']),
        )

    def sql_write(self, statement, arguments=()):
        with closing(self.f.assets.store._conn()) as conn:
            conn.execute(statement, arguments)
            conn.commit()

    def revoke(self):
        self.host.revoke(
            self.owner,
            self.meta['experiment_id'],
            expected_generation=self.meta['generation'],
            event_key='recipe-source-revoke',
        )

    def observer(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_recipe_sources'),
            'Concrete RecipeSources observer is missing after legitimate revision',
        )
        from improvement_recipe_sources import RecipeSources

        return RecipeSources(self.host)

    def test_legitimate_current_revision_is_observed_while_execution_stays_exact(self):
        revised = self.revise()
        self.assertEqual(revised['target_id'], self.f.target['target_id'])
        self.assertGreater(revised['generation'], self.f.target['generation'])
        with self.assertRaises(improvement_store_mod.ConflictError):
            self.host._snapshot_observe(self.owner, self.binding)
        watcher = self.observer()
        frozen_copy = watcher.capture(
            self.owner, self.meta['context_id'], expected_generation=self.meta['generation']
        )
        self.assertEqual(frozen_copy['binding'], self.binding)
        self.assertEqual(frozen_copy['current_targets'][0]['source_hash'], revised['source_hash'])
        self.assertNotEqual(frozen_copy['current_capture'], self.binding['capture'])
        self.assertEqual(frozen_copy['fixture_inventory'], self.binding['fixture_inventory'])
        watcher.check(self.owner, frozen_copy)

    def test_snapshot_is_exact_private_and_read_only(self):
        watcher = self.observer()
        with closing(self.f.assets.store._conn()) as conn:
            earlier = list(conn.iterdump())
        paths = sorted(str(file_path) for file_path in self.f.f.root.rglob('*'))
        frozen_copy = self.capture(watcher)
        self.assertEqual(
            set(frozen_copy),
            {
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
            },
        )
        self.assertEqual(set(frozen_copy['sql']), {'context', 'grant', 'policy', 'targets'})
        self.assertEqual(
            frozen_copy['authority_hash'],
            improvement_store_mod._hash(
                {
                    lookup_key: item_value
                    for lookup_key, item_value in frozen_copy.items()
                    if lookup_key != 'authority_hash'
                }
            ),
        )
        watcher.check(self.owner, frozen_copy)
        self.assertEqual(paths, sorted(str(file_path) for file_path in self.f.f.root.rglob('*')))
        with closing(self.f.assets.store._conn()) as conn:
            self.assertEqual(earlier, list(conn.iterdump()))
            self.assertEqual(conn.execute('SELECT count(*) FROM agent_calls').fetchone()[0], 0)
        altered = copy.deepcopy(frozen_copy)
        altered['language'] = 'en'
        with self.assertRaises(improvement_store_mod.ConflictError):
            watcher.check(self.owner, altered)
        altered['authority_hash'] = improvement_store_mod._hash(
            {
                lookup_key: item_value
                for lookup_key, item_value in altered.items()
                if lookup_key != 'authority_hash'
            }
        )
        with self.assertRaises(improvement_store_mod.ConflictError):
            watcher.check(self.owner, altered)

    def test_unrelated_current_discovery_is_fresh_and_old_execution_stays_exact(self):
        watcher = self.observer()
        initial = self.capture(watcher)
        self.f.f.write(
            self.f.f.brain,
            'agents/new-helper.md',
            '---\nname: New helper\nrole: Fresh discovery metadata\n---\nPRIVATE AGENT BODY\n',
        )
        present = self.capture(watcher)
        self.assertNotEqual(present['current_capture'], initial['current_capture'])
        self.assertEqual(present['binding'], self.binding)
        self.assertEqual(present['owner_rule_hash'], initial['owner_rule_hash'])
        self.assertIn('New helper', str(present['current_capture']))
        self.assertNotIn(
            'PRIVATE AGENT BODY', present['current_capture']['baseline_context']['content']
        )
        watcher.check(self.owner, present)
        with self.assertRaises(improvement_store_mod.ConflictError):
            watcher.check(self.owner, initial)
        with self.assertRaises(ValueError):
            self.host._snapshot_observe(self.owner, self.binding)

    def test_current_suggest_policy_can_advance_without_authorizing_old_execution(self):
        self.f.assets.set_policy(self.owner, 'off', expected_version=0, event_key='source-off')
        self.f.assets.set_policy(
            self.owner, 'suggest', expected_version=1, event_key='source-suggest'
        )
        frozen_copy = self.capture()
        self.assertEqual(frozen_copy['sql']['policy']['version'], 2)
        self.assertEqual(frozen_copy['binding']['grant']['policy_version'], 0)
        with (
            closing(self.f.assets.store._conn()) as conn,
            self.assertRaises(improvement_store_mod.ConflictError),
        ):
            self.host._snapshot_binding(conn, self.owner, self.meta['experiment_id'], self.f.ref)

    def test_alien_owner_brain_and_stale_generation_decline_before_binding_reads(self):
        watcher = self.observer()
        with after_return(self.host.blobs.read, lambda: self.fail('binding must remain unread')):
            for holder in (
                Principal('agent', 'agent-1', str(self.f.f.brain)),
                Principal('owner', 'owner-2', str(self.f.f.root / 'foreign')),
            ):
                with self.subTest(owner=holder), self.assertRaises(PermissionError):
                    watcher.capture(
                        holder, self.meta['context_id'], expected_generation=self.meta['generation']
                    )
            with self.assertRaises(improvement_store_mod.ConflictError):
                self.capture(watcher, expected_generation=self.meta['generation'] + 1)

    def test_source_grant_withdrawal_and_policy_off_decline_before_binding_reads(self):
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()
        self.f.assets.set_policy(self.owner, 'off', expected_version=0, event_key='source-off')
        with after_return(self.host.blobs.read, lambda: self.fail('binding must remain unread')):
            with self.assertRaises(RecipeSourceUnavailable):
                self.capture(watcher)
        self.f.assets.set_policy(
            self.owner, 'suggest', expected_version=1, event_key='source-suggest'
        )
        self.revoke()
        with after_return(self.host.blobs.read, lambda: self.fail('binding must remain unread')):
            with self.assertRaises(improvement_store_mod.ConflictError):
                self.capture(watcher)
            with self.assertRaises(RecipeSourceUnavailable):
                self.capture(watcher, expected_generation=self.meta['generation'] + 1)

    def test_future_schema_declines_before_binding_reads(self):
        watcher = self.observer()
        self.sql_write(
            'UPDATE improvement_schema SET version=? WHERE id=1',
            (improvement_store_mod.SCHEMA_VERSION + 1,),
        )
        with after_return(self.host.blobs.read, lambda: self.fail('binding must remain unread')):
            with self.assertRaises(improvement_store_mod.SchemaError):
                self.capture(watcher)

    def test_garbled_current_schema_declines_before_binding_reads(self):
        watcher = self.observer()
        self.sql_write('DROP TRIGGER improvement_recipe_states_delete')
        with after_return(self.host.blobs.read, lambda: self.fail('binding must remain unread')):
            with self.assertRaises(improvement_store_mod.ConflictError):
                self.capture(watcher)

    def test_sql_target_retirement_declines_before_binding_reads(self):
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()
        self.f.assets.retire(
            self.owner,
            self.f.target['target_id'],
            expected_generation=self.f.target['generation'],
            event_key='recipe-source-retire',
        )
        with after_return(self.host.blobs.read, lambda: self.fail('binding must remain unread')):
            with self.assertRaises(RecipeSourceUnavailable):
                self.capture(watcher)

    def test_tardy_protected_edit_after_binding_read_is_offline(self):
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()
        with after_return(
            HostContextRecords._decode,
            lambda: self.f.f.write(self.f.f.state, 'user_profile.md', 'Changed actual owner rule.'),
        ):
            with self.assertRaises(RecipeSourceUnavailable):
                self.capture(watcher)

    def test_tardy_sample_edit_after_current_grab_is_offline(self):
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()
        with after_return(
            self.host.context_capture._collector.recipe_capture,
            lambda: self.f.input.write_bytes(b'{"input":"changed fixture"}'),
        ):
            with self.assertRaises(RecipeSourceUnavailable):
                self.capture(watcher)

    def test_tardy_protected_edit_after_sample_read_is_offline(self):
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()
        with after_return(
            type(self.host.fixture_observer).__call__,
            lambda: self.f.f.write(self.f.f.state, 'user_profile.md', 'Late actual owner rule.'),
        ):
            with self.assertRaises(RecipeSourceUnavailable):
                self.capture(watcher)

    def test_tardy_selected_engine_edit_after_sample_read_is_offline(self):
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()

        def mutate():
            self.f.f.settings['model']['main']['model'] = 'opus'
            self.f.f.save_settings()

        with after_return(type(self.host.fixture_observer).__call__, mutate):
            with self.assertRaises(RecipeSourceUnavailable):
                self.capture(watcher)

    def test_last_sql_source_grant_fence_follows_last_target_callback(self):
        watcher = self.observer()
        # The target observer runs once before binding I/O, then once for each fresh pass.
        with after_return(self.host.target_observer, self.revoke, occurrence=3):
            with self.assertRaises(improvement_store_mod.ConflictError):
                self.capture(watcher)

    def test_last_sql_target_fence_follows_last_target_callback(self):
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()

        def retire():
            self.f.assets.retire(
                self.owner,
                self.f.target['target_id'],
                expected_generation=self.f.target['generation'],
                event_key='late-source-retire',
            )

        with after_return(self.host.target_observer, retire, occurrence=3):
            with self.assertRaises(RecipeSourceUnavailable):
                self.capture(watcher)

    def test_last_schema_fence_follows_last_target_callback(self):
        watcher = self.observer()
        with after_return(
            self.host.target_observer,
            lambda: self.sql_write(
                'UPDATE improvement_schema SET version=? WHERE id=1',
                (improvement_store_mod.SCHEMA_VERSION + 1,),
            ),
            occurrence=3,
        ):
            with self.assertRaises(improvement_store_mod.SchemaError):
                self.capture(watcher)

    def test_actual_target_body_change_without_current_revision_is_offline(self):
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()
        file_path = self.f.f.brain / 'skills/custom/SKILL.md'
        file_path.write_bytes(file_path.read_bytes() + b'\nUncaptured source change.\n')
        with self.assertRaises(RecipeSourceUnavailable):
            self.capture(watcher)

    def test_actual_sample_file_mode_change_revokes_original_inventory(self):
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()
        style = self.f.input.stat().st_mode
        self.addCleanup(self.f.input.chmod, style)
        self.f.input.chmod(style & ~0o222)
        with self.assertRaises(RecipeSourceUnavailable):
            self.capture(watcher)

    @unittest.skipIf(
        os.name == 'nt', 'Windows directory chmod does not exercise directory permissions'
    )
    def test_actual_root_mode_change_revokes_original_authority(self):
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()
        file_path = self.f.f.brain
        style = file_path.stat().st_mode
        self.addCleanup(file_path.chmod, style)
        file_path.chmod(style ^ 0o020)
        with self.assertRaises(RecipeSourceUnavailable):
            self.capture(watcher)

    def test_protected_file_replacement_with_same_text_revokes_authority(self):
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()
        file_path = self.f.f.state / 'user_profile.md'
        substitute = file_path.with_name('replacement.md')
        substitute.write_bytes(file_path.read_bytes())
        substitute.replace(file_path)
        with self.assertRaises(RecipeSourceUnavailable):
            self.capture(watcher)

    def test_retained_dependencies_deviation_remains_integrity_error(self):
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()
        kept = self.host.context_capture
        for obj, label, item_value in (
            (self.host, 'selected_engine', lambda: self.binding['engine_config']),
            (self.host, 'target_observer', lambda *positional: self.binding['targets']),
            (kept, '_check', lambda: None),
            (kept, '_collector', object()),
            (kept._collector, '_scan', lambda *positional: None),
            (
                self.host,
                'fixture_observer',
                lambda *positional, **named: self.binding['fixture_inventory'],
            ),
        ):
            with self.subTest(name=label), patch.object(obj, label, item_value):
                with self.assertRaises(improvement_store_mod.ConflictError) as trapped:
                    self.capture(watcher)
                self.assertNotIsInstance(trapped.exception, RecipeSourceUnavailable)
        with patch.object(self.f.host.sessions, '_store', None):
            with self.assertRaisesRegex(ValueError, 'trial_service_source_lifetime_changed'):
                self.capture(watcher)

    def test_retained_replacement_during_binding_read_remains_integrity_error(self):
        watcher = self.observer()
        with after_return(
            HostContextRecords._decode,
            lambda: setattr(self.host.context_capture, '_check', lambda: None),
        ):
            with self.assertRaises(improvement_store_mod.ConflictError):
                self.capture(watcher)

    def test_tampered_past_ciphertext_is_integrity_error(self):
        from improvement_recipe_sources import RecipeSourceUnavailable
        from cryptography.fernet import InvalidToken

        watcher = self.observer()
        with closing(self.f.assets.store._conn()) as conn:
            ctx = self.host._row(
                conn, improvement_store_mod._brain(self.owner), self.meta['experiment_id']
            )
            checksum = json.loads(ctx['blob_hashes_json'])[0]
        file_path = self.host.blobs._path(improvement_store_mod._brain(self.owner), checksum)
        file_path.write_bytes(b'enc:invalid-ciphertext')
        with self.assertRaises((AssetUnavailable, InvalidToken)) as trapped:
            self.capture(watcher)
        self.assertNotIsInstance(trapped.exception, RecipeSourceUnavailable)

    def test_actual_source_module_replacement_is_integrity_error(self):
        watcher = self.observer()
        with patch.dict(sys.modules, {'improvement_trial_dashboard': object()}):
            with self.assertRaises(improvement_store_mod.ConflictError):
                self.capture(watcher)

    def test_sql_only_state_uses_current_revision_and_never_reads_sources(self):
        self.revise()
        watcher = self.observer()
        with after_return(self.host.blobs.read, lambda: self.fail('SQL state cannot decrypt')):
            with closing(self.f.assets.store._conn()) as conn:
                condition = watcher._state(
                    conn, self.owner, self.meta['context_id'], self.meta['generation']
                )
        self.assertEqual(condition['targets'][0]['generation'], 2)
        self.assertEqual(
            condition['context']['target_generations_json'],
            improvement_store_mod._json({self.f.target['target_id']: 1}),
        )

    def test_unsupported_host_is_refused_without_any_source_io(self):
        from improvement_recipe_sources import RecipeSources
        from improvement_trial_host import HostContextStore

        with self.assertRaises(TypeError):
            RecipeSources(object())
        dummy = HostContextStore(
            self.f.assets,
            context_capture=lambda *positional: self.binding['capture'],
            selected_engine=lambda: self.binding['engine_config'],
            target_observer=lambda *positional: self.binding['targets'],
            fixture_observer=self.host.fixture_observer,
        )
        with self.assertRaises(TypeError):
            RecipeSources(dummy)

    def test_borrowed_collector_may_not_legitimize_caller_engine_or_target_provider(self):
        from improvement_recipe_sources import RecipeSources
        from improvement_trial_host import HostContextStore

        dummy = HostContextStore(
            self.f.assets,
            context_capture=self.host.context_capture,
            selected_engine=lambda: self.binding['engine_config'],
            target_observer=self.host.target_observer,
            fixture_observer=self.host.fixture_observer,
        )
        with self.assertRaises(TypeError):
            RecipeSources(dummy)
        dummy = HostContextStore(
            self.f.assets,
            context_capture=self.host.context_capture,
            selected_engine=self.host.selected_engine,
            target_observer=lambda *positional: self.binding['targets'],
            fixture_observer=self.host.fixture_observer,
        )
        with self.assertRaises(TypeError):
            RecipeSources(dummy)

    def test_actual_current_target_permissions_are_pinned_in_private_snapshot(self):
        from improvement_trial_file_sources import _authority

        watcher = self.observer()
        file_path = self.f.f.brain / 'skills/custom/SKILL.md'
        earlier = self.capture(watcher)
        style = file_path.stat().st_mode
        self.addCleanup(file_path.chmod, style)
        file_path.chmod(style & ~0o222)
        later = self.capture(watcher)
        self.assertTrue(
            'target_authorities' in earlier, 'Current target native authority must be retained'
        )
        self.assertNotEqual(earlier['target_authorities'], later['target_authorities'])
        self.assertEqual(
            later['target_authorities'],
            [
                {
                    'target_id': self.f.target['target_id'],
                    'authority': _authority(self.f.f.brain, 'skills/custom/SKILL.md'),
                }
            ],
        )
        with self.assertRaises(improvement_store_mod.ConflictError):
            watcher.check(self.owner, earlier)

    def test_actual_target_mode_change_during_target_callback_is_offline(self):
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()
        file_path = self.f.f.brain / 'skills/custom/SKILL.md'
        style = file_path.stat().st_mode
        self.addCleanup(file_path.chmod, style)
        with after_return(self.host.target_observer, lambda: file_path.chmod(style & ~0o222)):
            with self.assertRaises(RecipeSourceUnavailable):
                self.capture(watcher)

    def test_dashboard_recipe_grab_turns_down_forged_volatile_locator(self):
        from improvement_trial_semantics import capture_semantics

        locked = copy.deepcopy(self.binding['capture'])
        log_entry = next(
            entry for entry in locked['sources'] if entry['ref'] == 'dashboard:volatile'
        )
        log_entry['locator'] = {'policy': 'caller-current-clock'}
        locked = capture_semantics(
            surface=locked['surface'],
            sources=locked['sources'],
            content=locked['baseline_context']['content'],
            complete_plan=True,
        )
        with self.assertRaises(ValueError):
            self.host.context_capture.recipe_capture(
                self.owner, locked['surface'], self.binding['targets'], frozen_capture=locked
            )

    def test_actual_target_permissions_changed_after_binding_read_are_offline(self):
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()
        file_path = self.f.f.brain / 'skills/custom/SKILL.md'
        style = file_path.stat().st_mode
        self.addCleanup(file_path.chmod, style)
        with after_return(HostContextRecords._decode, lambda: file_path.chmod(style & ~0o222)):
            with self.assertRaises(RecipeSourceUnavailable):
                self.capture(watcher)

    def test_actual_target_permission_change_after_last_engine_read_is_offline(self):
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()
        file_path = self.f.f.brain / 'skills/custom/SKILL.md'
        style = file_path.stat().st_mode
        self.addCleanup(file_path.chmod, style)
        with after_return(
            self.host.selected_engine, lambda: file_path.chmod(style & ~0o222), occurrence=3
        ):
            with self.assertRaises(RecipeSourceUnavailable):
                self.capture(watcher)

    def test_actual_target_parent_replacement_during_callback_is_offline(self):
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()
        ancestor = self.f.f.brain / 'skills/custom'
        tombstone = ancestor.with_name('old-custom')
        self.assertTrue(ancestor.resolve().is_relative_to(self.f.f.root.resolve()))

        def replace_parent():
            ancestor.rename(tombstone)
            ancestor.mkdir()
            (tombstone / 'SKILL.md').rename(ancestor / 'SKILL.md')
            tombstone.rmdir()

        with after_return(self.host.target_observer, replace_parent):
            with self.assertRaises(RecipeSourceUnavailable):
                self.capture(watcher)

    def test_injected_target_acl_projection_deviation_is_offline(self):
        import improvement_trial_file_sources as files
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()
        pristine = files._acl_hash
        file_path = self.f.f.brain / 'skills/custom/SKILL.md'
        altered = []

        def acl(observed):
            return 'e' * 64 if altered and observed == file_path else pristine(observed)

        # Fault injection checks the fence on the native ACL projection, not a native ACL change.
        with (
            patch.object(files, '_acl_hash', acl),
            after_return(self.host.selected_engine, lambda: altered.append(True), occurrence=3),
        ):
            with self.assertRaises(RecipeSourceUnavailable):
                self.capture(watcher)

    def test_same_brain_different_actor_is_rejected_by_authenticated_binding(self):
        from improvement_recipe_sources import RecipeSourceUnavailable

        watcher = self.observer()
        decoded = []
        counterpart = Principal('owner', 'other-owner', str(self.f.f.brain))
        with after_return(HostContextRecords._decode, lambda: decoded.append(True)):
            with self.assertRaises(AssetUnavailable) as trapped:
                watcher.capture(
                    counterpart,
                    self.meta['context_id'],
                    expected_generation=self.meta['generation'],
                )
        self.assertEqual(decoded, [True])
        self.assertNotIsInstance(trapped.exception, RecipeSourceUnavailable)

    def test_retained_goal_store_connection_callback_deviation_is_integrity_error(self):
        watcher = self.observer()
        pristine = self.f.assets.store._conn
        with patch.object(self.f.assets.store, '_conn', lambda: pristine()):
            with self.assertRaises(improvement_store_mod.ConflictError):
                self.capture(watcher)

    def test_owner_rule_hash_validates_finished_v2_and_retains_archive_order(self):
        from improvement_recipe_sources import owner_rule_hash

        capture = self.binding['capture']
        wanted = improvement_store_mod._hash(
            [
                {
                    lookup_key: origin[lookup_key]
                    for lookup_key in (
                        'kind',
                        'ref',
                        'locator',
                        'required',
                        'present',
                        'hash',
                        'projection_hash',
                    )
                }
                for origin in capture['sources']
                if origin['role'] == 'protected'
            ]
        )
        self.assertEqual(owner_rule_hash(capture), wanted)
        unknown = copy.deepcopy(capture)
        unknown['baseline_context']['coverage'] = 'unknown'
        with self.assertRaises(PermissionError):
            owner_rule_hash(unknown)
        malformed = copy.deepcopy(capture)
        malformed['version'] = 1
        with self.assertRaises(ValueError):
            owner_rule_hash(malformed)


if __name__ == '__main__':
    unittest.main()
