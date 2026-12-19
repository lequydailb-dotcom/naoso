"""M2E manual activation: one assistant scope the owner picks, revert only moves a pointer, drift suspends."""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import shutil
import sqlite3
import unittest
import unittest.mock
from contextlib import closing, contextmanager
from pathlib import Path

import improvement_activation as IA
import improvement_store as IM
import skill_router as SR
import test_improvement_comparison_plans as fixtures
import turn_context

AGENTS = {'ke-toan': 'agent-ke-toan-1', 'ban-hang': 'agent-ban-hang-1'}
ACCOUNTANT = 'ke-toan'
SALES = 'ban-hang'
LATER_TABLES = (
    'improvement_imports',
    'improvement_refinements',
    'improvement_transfers',
    'improvement_team_trials',
    'improvement_team_pins',
    'improvement_bundle_members',
    'improvement_bundle_activations',
    'improvement_agent_overlays',
    'improvement_agent_procedures',
    'improvement_routing_overlays',
    'improvement_routing_candidates',
)
CANARY_TABLES = (
    'improvement_canaries',
    'improvement_canary_exposures',
    'improvement_canary_verdicts',
    'improvement_auto_scopes',
)
HAS_ACTIVATIONS = "SELECT 1 FROM sqlite_master WHERE name='improvement_activations'"


def summary(verdict, *, numeric_gate=False, complete=True):
    return {
        'mechanical_verdict': verdict,
        'complete': complete,
        'pilot': {'numeric_gate': numeric_gate},
    }


def report(report_id, kind, verdict, **options):
    return {'report_id': report_id, 'kind': kind, 'summary': summary(verdict, **options)}


def agent_ref(slug):
    return {'key': AGENTS[slug], 'slug': slug}


@contextmanager
def bound_turn(turn):
    token = turn_context.bind(turn)
    try:
        yield
    finally:
        turn_context.reset(token)


class ApplyEvidenceTests(unittest.TestCase):
    def test_no_report_is_a_manual_trial(self):
        self.assertEqual(IA.apply_evidence([])[0], 'manual_trial')

    def test_rejected_report_blocks_apply(self):
        with self.assertRaisesRegex(PermissionError, 'rejected'):
            IA.apply_evidence([report('r1', 'tuning', 'rejected')])

    def test_tuning_eligible_is_not_qualified(self):
        level, evidence = IA.apply_evidence([report('r1', 'tuning', 'eligible')])
        self.assertEqual(level, 'manual_trial')
        self.assertEqual(evidence['business_eligibility'], 'unverified')

    def test_final_numeric_gate_is_qualified_but_business_unverified(self):
        level, evidence = IA.apply_evidence(
            [
                report('r1', 'tuning', 'eligible'),
                report('r2', 'final', 'eligible', numeric_gate=True),
            ]
        )
        self.assertEqual(level, 'qualified')
        self.assertEqual(evidence['business_eligibility'], 'unverified')
        self.assertEqual([entry['report_id'] for entry in evidence['reports']], ['r1', 'r2'])

    def test_final_without_numeric_gate_stays_manual(self):
        self.assertEqual(
            IA.apply_evidence([report('r2', 'final', 'inconclusive')])[0], 'manual_trial'
        )


class ActivationBase(unittest.TestCase):
    def setUp(self):
        self.plan_case = fixtures.ComparisonPlanTests()
        self.plan_case.setUp()
        self.addCleanup(self.plan_case.doCleanups)
        self.owner = self.plan_case.owner
        self.assets = self.plan_case.assets
        self.store = self.plan_case.store
        self.root = Path(self.owner.brain_id)
        self.skill = Path(self.plan_case.f.skill)
        self.candidate = self.plan_case.h.candidate
        self.exact = self.plan_case.authoring.authorize_diff(
            self.owner,
            self.candidate['candidate_id'],
            expected_generation=1,
            before_hash=self.candidate['base_hash'],
            after_hash=self.candidate['content_hash'],
            event_key='activation-exact-diff',
        )

        def known_agent(brain, slug):
            return AGENTS.get(slug, '')

        self.activations = IA.Activations(self.assets, agent_key=known_agent)
        IA.configure(self.store.path, self.assets.blobs)
        self.addCleanup(IA.configure, None, None)
        self.canonical = self.skill.read_bytes()
        self.slug = self.skill.parent.name

    def apply(self, agent='ke-toan', key='apply-ke-toan', candidate=None):
        chosen = candidate or self.candidate['candidate_id']
        return self.activations.apply(self.owner, chosen, agent, event_key=key)

    def seen(self, agent=None):
        turn = turn_context.make(
            'dashboard', la_chu=True, agent=agent_ref(agent) if agent else None
        )
        with bound_turn(turn):
            asset = IA.effective_skill_asset(self.root, self.slug)
        if asset is None:
            return None
        return asset.content

    def overlay(self):
        return self.assets.blobs.read(self.owner.brain_id, self.candidate['content_hash'])


class ActivationTests(ActivationBase):
    def revert(self, activation_id, generation, key, principal=None):
        return self.activations.revert(
            principal or self.owner, activation_id, expected_generation=generation, event_key=key
        )

    def migrate(self):
        IM.ensure(self.store)

    def schema_version(self):
        return IM._schema_version(self.store)

    def revoke_exact(self, key):
        self.plan_case.authoring.records.revoke_authority(
            self.owner, self.exact['authority_id'], expected_generation=1, event_key=key
        )

    def move_skill_to_disabled(self):
        parked = self.root / 'skills' / '.disabled' / self.slug
        parked.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(self.skill.parent), str(parked))
        return parked

    def test_apply_serves_overlay_only_in_the_chosen_assistant_chat(self):
        activation = self.apply()
        triple = (activation['state'], activation['generation'], activation['evidence_level'])
        self.assertEqual(triple, ('active', 1, 'manual_trial'))
        expected_selector = {
            'context': 'dm',
            'agent_key': AGENTS[ACCOUNTANT],
            'agent_slug': ACCOUNTANT,
        }
        self.assertEqual(activation['selector'], expected_selector)
        self.assertEqual(self.seen(ACCOUNTANT), self.overlay())
        self.assertEqual(self.seen(SALES), self.canonical)
        self.assertEqual(self.seen(None), self.canonical)
        # Nothing ever writes the canonical file.
        self.assertEqual(self.skill.read_bytes(), self.canonical)
        self.assertEqual(SR.read_skill_asset(self.root, self.slug).content, self.canonical)

    def test_cli_transport_never_sees_the_overlay(self):
        self.apply()
        turn = turn_context.make('dashboard', agent=agent_ref(ACCOUNTANT))
        with bound_turn(turn), IA.cli_transport():
            served = IA.effective_skill_asset(self.root, self.slug).content
            self.assertEqual(served, self.canonical)

    def test_apply_is_idempotent_and_one_pointer_per_scope(self):
        original = self.apply()
        self.assertEqual(self.apply(), original)
        with self.assertRaises(IM.ConflictError):
            self.apply(agent=SALES)  # same event key with a different payload
        with self.assertRaisesRegex(IM.ConflictError, 'scope_busy'):
            self.apply(key='apply-ke-toan-again')
        other_scope = self.apply(agent=SALES, key='apply-ban-hang')
        self.assertNotEqual(other_scope['scope_hash'], original['scope_hash'])

    def test_revert_moves_pointer_back_and_is_idempotent(self):
        activation_id = self.apply()['activation_id']
        with self.assertRaisesRegex(IM.ConflictError, 'stale'):
            self.revert(activation_id, 2, 'revert-stale')
        reverted = self.revert(activation_id, 1, 'revert-1')
        self.assertEqual((reverted['state'], reverted['generation']), ('reverted', 2))
        self.assertEqual(self.revert(activation_id, 1, 'revert-1'), reverted)
        with self.assertRaisesRegex(IM.ConflictError, 'stale|not_active'):
            self.revert(activation_id, 2, 'revert-2')
        self.assertEqual(self.seen(ACCOUNTANT), self.canonical)
        # Once reverted, the scope can take a new pointer.
        self.assertEqual(self.apply(key='apply-again')['state'], 'active')

    def test_owner_edit_suspends_and_never_merges(self):
        activation_id = self.apply()['activation_id']
        owner_version = self.canonical + b'\nOwner added this line.\n'
        self.skill.write_bytes(owner_version)
        self.assertEqual(self.seen(ACCOUNTANT), owner_version)
        expected = [{'activation_id': activation_id, 'reason': 'canonical_changed'}]
        self.assertEqual(self.activations.reconcile(self.owner), expected)
        listed = self.activations.list(self.owner)[0]
        self.assertEqual((listed['state'], listed['generation']), ('suspended', 2))
        self.assertEqual(self.skill.read_bytes(), owner_version)
        with self.assertRaisesRegex(IM.ConflictError, 'base_changed'):
            self.apply(key='apply-after-edit')

    def test_disabled_skill_is_not_revived(self):
        activation_id = self.apply()['activation_id']
        self.move_skill_to_disabled()
        self.assertIsNone(self.seen(ACCOUNTANT))
        expected = [{'activation_id': activation_id, 'reason': 'source_unavailable'}]
        self.assertEqual(self.activations.reconcile(self.owner), expected)

    def test_revoked_authority_stops_serving_and_suspends(self):
        activation_id = self.apply()['activation_id']
        self.revoke_exact('revoke-exact-diff')
        self.assertEqual(self.seen(ACCOUNTANT), self.canonical)
        self.assertEqual(self.activations.reconcile(self.owner)[0]['reason'], 'authority_revoked')
        with self.assertRaisesRegex(PermissionError, 'authority'):
            self.apply(key='apply-revoked')
        self.assertEqual(self.activations.list(self.owner)[0]['activation_id'], activation_id)

    def test_policy_off_refuses_new_apply_but_keeps_owner_accepted_pointer(self):
        self.apply()
        version = self.assets.get_policy(self.owner)['version']
        self.assets.set_policy(self.owner, 'off', expected_version=version, event_key='policy-off')
        self.assertEqual(self.seen(ACCOUNTANT), self.overlay())
        with self.assertRaisesRegex(PermissionError, 'disabled'):
            self.apply(agent=SALES, key='apply-while-off')

    def test_region_authority_alone_cannot_apply(self):
        self.revoke_exact('revoke-before-apply')
        with self.assertRaisesRegex(PermissionError, 'authority'):
            self.apply()

    def test_unknown_agent_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'agent'):
            self.apply(agent='khong-co')

    def test_agent_resolved_only_for_valid_slug_after_cheap_checks(self):
        resolved = []

        def recording_key(brain, slug):
            resolved.append(slug)
            return AGENTS.get(slug, '')

        self.activations.agent_key = recording_key
        for invalid in ('../whatever', 'a/b', '', 'x' * 200):
            with self.subTest(bad=invalid), self.assertRaisesRegex(ValueError, 'agent'):
                self.apply(agent=invalid, key=f'apply-bad-{len(invalid)}')
        with self.assertRaises(PermissionError):
            self.activations.apply(
                self.owner, 'missing-candidate', ACCOUNTANT, event_key='apply-missing-candidate'
            )
        self.assertEqual(resolved, [])

    def test_transient_read_failure_suspends_nothing(self):
        activation = self.apply()
        with unittest.mock.patch.object(SR, 'read_skill_asset', return_value=None):
            self.assertEqual(self.activations.reconcile(self.owner), [])
        self.assertEqual(self.activations.list(self.owner)[0]['state'], 'active')
        self.assertEqual(self.seen(ACCOUNTANT), self.overlay())
        self.assertEqual(activation['state'], 'active')

    def test_disable_then_enable_never_revives_the_overlay(self):
        activation_id = self.apply()['activation_id']
        parked = self.move_skill_to_disabled()
        # The toggle route calls suspend_source right after moving the folder.
        expected = [{'activation_id': activation_id, 'reason': 'source_unavailable'}]
        self.assertEqual(self.activations.suspend_source(self.owner, self.slug), expected)
        shutil.move(str(parked), str(self.skill.parent))
        self.assertEqual(self.seen(ACCOUNTANT), self.canonical)

    def test_recreated_file_with_identical_bytes_is_a_new_target(self):
        activation_id = self.apply()['activation_id']
        old_stat = self.skill.stat()
        self.skill.unlink()
        self.skill.write_bytes(self.canonical)
        new_stat = self.skill.stat()
        if (old_stat.st_dev, old_stat.st_ino) == (new_stat.st_dev, new_stat.st_ino):
            # ext4 and others hand a freed inode straight back: the same bytes in the same inode
            # cannot be told apart from the original, and serving the overlay on that base is harmless.
            self.skipTest('filesystem reused the inode')
        self.assertEqual(self.seen(ACCOUNTANT), self.canonical)
        expected = [{'activation_id': activation_id, 'reason': 'canonical_changed'}]
        self.assertEqual(self.activations.reconcile(self.owner), expected)

    def test_other_brain_cannot_read_or_revert(self):
        activation_id = self.apply()['activation_id']
        stranger = self.plan_case.f.other
        self.assertEqual(self.activations.list(stranger), [])
        with self.assertRaises(PermissionError):
            self.revert(activation_id, 1, 'revert-foreign', principal=stranger)

    def test_rows_cannot_be_rewritten_or_deleted(self):
        activation_id = self.apply()['activation_id']
        forbidden = (
            'UPDATE improvement_activations SET content_hash=base_hash WHERE id=?',
            "UPDATE improvement_activations SET state='active',generation=generation WHERE id=?",
            'DELETE FROM improvement_activations WHERE id=?',
        )
        with closing(sqlite3.connect(self.store.path)) as raw:
            for statement in forbidden:
                with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                    raw.execute(statement, (activation_id,))
        self.revert(activation_id, 1, 'revert-final')
        reactivate = "UPDATE improvement_activations SET state='active',generation=3 WHERE id=?"
        with (
            closing(sqlite3.connect(self.store.path)) as raw,
            self.assertRaises(sqlite3.IntegrityError),
        ):
            raw.execute(reactivate, (activation_id,))

    def test_schema_eleven_is_installed_and_asserted(self):
        self.apply()
        self.assertEqual(self.schema_version(), IM.SCHEMA_VERSION)
        self.assertGreaterEqual(IM.SCHEMA_VERSION, 11)
        self.migrate()  # reopening is idempotent and asserts the exact definitions

    def downgrade_to_ten(self):
        """A released-10 store: version 11 without the add-only activation objects."""
        import improvement_activation_schema as activation_schema
        import improvement_canary_schema as canary_schema
        import improvement_routing_schema as routing_schema

        def exists(tx, name):
            return tx.execute('SELECT 1 FROM sqlite_master WHERE name=?', (name,)).fetchone()

        def canary_kind(name):
            if name in CANARY_TABLES:
                return 'TABLE'
            return 'INDEX' if name.endswith('_live') else 'TRIGGER'

        def activation_kind(name):
            if name == 'improvement_activations':
                return 'TABLE'
            return 'INDEX' if '_live' in name or '_lookup' in name else 'TRIGGER'

        self.migrate()
        with self.store._Tx(self.store) as tx:
            for table in LATER_TABLES:
                # Their triggers and index are dropped with them.
                tx.execute(f'DROP TABLE IF EXISTS {table}')
            assert not any(exists(tx, name) for name in routing_schema._NAMES)
            for name in reversed(canary_schema._NAMES):
                kind = canary_kind(name)
                if kind != 'TRIGGER' or exists(tx, name):
                    tx.execute(f'DROP {kind} IF EXISTS {name}')
            for name in reversed(activation_schema._NAMES):
                tx.execute(f'DROP {activation_kind(name)} {name}')
            tx.execute('UPDATE improvement_schema SET version=10 WHERE id=1')

    def history(self):
        with closing(self.store._conn()) as reader:
            tables = reader.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name LIKE 'improvement_%' AND name NOT IN ('improvement_schema','improvement_activations')"
            ).fetchall()
            snapshot = {}
            for (table,) in tables:
                snapshot[table] = reader.execute(
                    f'SELECT * FROM "{table}" ORDER BY rowid'
                ).fetchall()
            return snapshot

    def flat_history(self):
        return [tuple(row) for rows in self.history().values() for row in rows]

    def backups(self):
        pattern = self.store.path.name + '.pre-improvement-m2-activations.bak'
        return sorted(str(path) for path in self.store.path.parent.glob(pattern))

    def activations_table_present(self, connection):
        return connection.execute(HAS_ACTIVATIONS).fetchone()

    def test_ten_to_eleven_adds_tables_keeps_history_and_backs_up_once(self):
        self.downgrade_to_ten()
        history_before = self.flat_history()
        self.migrate()
        self.assertEqual(self.schema_version(), IM.SCHEMA_VERSION)
        self.assertEqual(self.flat_history(), history_before)
        made = self.backups()
        self.assertEqual(len(made), 1)
        with closing(sqlite3.connect(made[0])) as backup:
            self.assertEqual(
                backup.execute('SELECT version FROM improvement_schema').fetchone()[0], 10
            )
            self.assertIsNone(self.activations_table_present(backup))
        self.migrate()
        self.assertEqual(self.backups(), made)
        self.assertEqual(self.apply()['state'], 'active')

    def test_interrupted_ten_to_eleven_rolls_back_and_retry_succeeds(self):
        import improvement_activation_schema as activation_schema

        self.downgrade_to_ten()
        real_assert = activation_schema.assert_installed
        interrupted = IM.SchemaError('interrupted')
        with (
            unittest.mock.patch.object(
                activation_schema, 'assert_installed', side_effect=interrupted
            ),
            self.assertRaises(IM.SchemaError),
        ):
            self.migrate()
        self.assertEqual(self.schema_version(), 10)
        with closing(self.store._conn()) as reader:
            self.assertIsNone(self.activations_table_present(reader))
        self.assertIs(activation_schema.assert_installed, real_assert)
        self.migrate()
        self.assertEqual(self.schema_version(), IM.SCHEMA_VERSION)

    def test_partial_activation_objects_on_ten_refuse_before_backup(self):
        self.downgrade_to_ten()
        with self.store._Tx(self.store) as tx:
            tx.execute('CREATE TABLE improvement_activations(private TEXT)')
        with self.assertRaises(IM.SchemaError):
            self.migrate()
        self.assertEqual(self.schema_version(), 10)
        self.assertEqual(self.backups(), [])


class ActivationConsumerTests(ActivationBase):
    """The real lazy router and the hub skill tool read through the same resolver."""

    def as_agent(self, agent):
        return bound_turn(turn_context.make('dashboard', la_chu=True, agent=agent_ref(agent)))

    def skill_tool(self):
        import mcp_hub

        _, routes = mcp_hub._builtin_tools('full', str(self.root))
        use_skill = routes['naota_use_skill']['call']
        return lambda: asyncio.run(use_skill({'name': self.slug}))

    def test_hub_tool_serves_overlay_in_chosen_chat_and_canonical_over_cli(self):
        import mcp_hub  # noqa: F401

        self.apply()
        overlay_text = self.overlay().decode().replace('\r\n', '\n')
        canonical_text = self.canonical.decode().replace('\r\n', '\n')
        with unittest.mock.patch('skill_usage.bump'):
            accountant_tool = self.skill_tool()
            with self.as_agent(ACCOUNTANT):
                accountant_sees = accountant_tool()
            self.assertEqual(accountant_sees, overlay_text)
            sales_tool = self.skill_tool()
            with self.as_agent(SALES):
                sales_sees = sales_tool()
            self.assertEqual(sales_sees, canonical_text)
            with self.as_agent(ACCOUNTANT), IA.cli_transport():
                cli_sees = self.skill_tool()()
            self.assertEqual(cli_sees, canonical_text)

    def test_lazy_router_stays_canonical(self):
        """Phase 8 also runs for CLI engines and never for assistant chats, so it is not a covered path."""
        import hashlib
        from capability_registry import CapabilityRegistry
        from lazy_skill_runtime import LazySkillSource

        self.apply()
        registry = CapabilityRegistry(Path(self.plan_case.f.root) / 'registry')
        source = LazySkillSource(registry)
        with self.as_agent(ACCOUNTANT):
            selected = source.resolve(self.root, self.slug)
        self.assertEqual(selected.action, 'load', selected.reason)
        canonical_digest = hashlib.sha256(self.canonical).hexdigest()
        self.assertTrue(selected.context_item.source_ref.endswith(canonical_digest))

    def test_http_hub_handler_marks_cli_transport(self):
        import mcp_hub

        flags = []

        async def record_transport(*args, **kwargs):
            flags.append(IA._CLI_TRANSPORT.get())
            return 'ok'

        class Request:
            headers = {'authorization': 'Bearer hub-test-token'}

        with (
            unittest.mock.patch.object(mcp_hub, 'hub_token', return_value='hub-test-token'),
            unittest.mock.patch.object(mcp_hub, 'tra_loi_jsonrpc', side_effect=record_transport),
        ):
            self.assertEqual(asyncio.run(mcp_hub.handle_http(Request())), 'ok')
        self.assertEqual(flags, [True])
        self.assertFalse(IA._CLI_TRANSPORT.get())

    def test_nested_team_or_kanban_work_never_inherits_the_chat_overlay(self):
        self.apply()
        accountant = agent_ref(ACCOUNTANT)
        nested_turns = (
            turn_context.make('team', agent=accountant),
            turn_context.make('dashboard', agent=accountant, job='kanban:1'),
            turn_context.make('dashboard', agent=accountant, team_gate='gate-1'),
        )
        for turn in nested_turns:
            with bound_turn(turn):
                served = IA.effective_skill_asset(self.root, self.slug).content
                self.assertEqual(served, self.canonical)


class ActivationApiTests(ActivationBase):
    """Owner HTTP routes over the same real service; outdated and other_brain requests get typed errors."""

    def serve(self, **deps):
        """A test client over the activation routes with the given dependencies."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import improvement_activation_api as activation_api

        application = FastAPI()
        activation_api.register(
            application,
            activation_api.ActivationApiDeps(activations=lambda: self.activations, **deps),
        )
        return TestClient(application)

    def setUp(self):
        super().setUp()
        known = {'brain': self.owner.brain_id, 'other': self.plan_case.f.other.brain_id}

        def resolve(value):
            if value not in known:
                raise ValueError('unknown_brain')
            return known[value]

        self.client = self.serve(resolve_brain=resolve)

    def apply_body(self, agent, key, **extra):
        body = {
            'candidate_id': self.candidate['candidate_id'],
            'agent_slug': agent,
            'event_key': key,
        }
        body.update(extra)
        return body

    def test_http_apply_list_revert_round_trip(self):
        created = self.client.post(
            '/improvement-activations', json=self.apply_body(ACCOUNTANT, 'http-apply-0001')
        )
        self.assertEqual(created.status_code, 200, created.text)
        activation = created.json()['activation']
        listed = self.client.get('/improvement-activations').json()
        listed_ids = [row['activation_id'] for row in listed['activations']]
        self.assertEqual(listed_ids, [activation['activation_id']])
        self.assertIn('claude_code', listed['coverage']['not_served'])
        revert_path = f"/improvement-activations/{activation['activation_id']}/revert"
        outdated = self.client.post(
            revert_path, json={'expected_generation': 5, 'event_key': 'http-revert-stale'}
        )
        self.assertEqual(outdated.status_code, 409)
        reverted = self.client.post(
            revert_path, json={'expected_generation': 1, 'event_key': 'http-revert-0001'}
        )
        self.assertEqual(reverted.json()['activation']['state'], 'reverted')
        self.assertEqual(self.seen(ACCOUNTANT), self.canonical)

    def test_http_rejects_extra_fields_foreign_brain_and_unknown_agent(self):
        with_extra = self.apply_body(ACCOUNTANT, 'http-apply-extra', content_hash='0' * 64)
        self.assertEqual(
            self.client.post('/improvement-activations', json=with_extra).status_code, 422
        )
        unknown_agent = self.client.post(
            '/improvement-activations', json=self.apply_body('khong-co', 'http-apply-unknown')
        )
        self.assertEqual(unknown_agent.status_code, 422)
        other_brain = self.client.post(
            '/improvement-activations?brain=other',
            json=self.apply_body(ACCOUNTANT, 'http-apply-foreign'),
        )
        self.assertIn(other_brain.status_code, (403, 404))

    def test_http_writes_require_a_browser_session(self):
        from fastapi.responses import JSONResponse

        def no_session(request):
            return JSONResponse({'ok': False}, status_code=403)

        client = self.serve(
            resolve_brain=lambda value: self.owner.brain_id, owner_session=no_session
        )
        without_session = client.post(
            '/improvement-activations', json=self.apply_body(ACCOUNTANT, 'http-apply-token')
        )
        self.assertEqual(without_session.status_code, 403)
        self.assertEqual(self.activations.list(self.owner), [])
        self.assertEqual(client.get('/improvement-activations').status_code, 200)

    def test_http_list_records_drift_suspension(self):
        self.apply()
        self.skill.write_bytes(self.canonical + b'\nOwner edit.\n')
        activations = self.client.get('/improvement-activations').json()['activations']
        first = activations[0]
        self.assertEqual((first['state'], first['reason']), ('suspended', 'canonical_changed'))


if __name__ == '__main__':
    unittest.main()
