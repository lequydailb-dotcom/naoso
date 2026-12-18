"""Manual activation of an improved skill (M2E).

The owner picks exactly one assistant chat where the improved copy is served. Reverting only
moves the pointer back, and any drift in the canonical file suspends the activation instead of
merging. Other test modules subclass ActivationBase, so its attribute and method names are fixed.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import contextlib
import shutil
import sqlite3
import unittest
import unittest.mock
from contextlib import closing
from pathlib import Path

import improvement_activation as IA
import improvement_store as IM
import skill_router as SR
import test_improvement_comparison_plans as scaffolds
import turn_context

AGENTS = {'ke-toan': 'agent-ke-toan-1', 'ban-hang': 'agent-ban-hang-1'}

# Tables created by migrations later than schema 11; dropping a table drops its triggers too.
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
ACTIVATIONS_TABLE_QUERY = "SELECT 1 FROM sqlite_master WHERE name='improvement_activations'"


def summary(verdict, *, numeric_gate=False, complete=True):
    return {
        'mechanical_verdict': verdict,
        'complete': complete,
        'pilot': {'numeric_gate': numeric_gate},
    }


def report(report_id, kind, verdict, **gate):
    return {'report_id': report_id, 'kind': kind, 'summary': summary(verdict, **gate)}


def agent_ref(slug):
    return {'key': AGENTS[slug], 'slug': slug}


@contextlib.contextmanager
def bound_turn(*args, **kwargs):
    """Bind a turn context for the duration of the block and always unbind it."""
    token = turn_context.bind(turn_context.make(*args, **kwargs))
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
        self.assertEqual([ref['report_id'] for ref in evidence['reports']], ['r1', 'r2'])

    def test_final_without_numeric_gate_stays_manual(self):
        only_final = [report('r2', 'final', 'inconclusive')]
        self.assertEqual(IA.apply_evidence(only_final)[0], 'manual_trial')


class ActivationBase(unittest.TestCase):
    def setUp(self):
        # Borrow the comparison-plan fixture: it builds the owner, a skill and one candidate.
        self.c = scaffolds.ComparisonPlanTests()
        self.c.setUp()
        self.addCleanup(self.c.doCleanups)
        self.owner = self.c.owner
        self.assets = self.c.assets
        self.store = self.c.store
        self.root = Path(self.owner.brain_id)
        self.skill = Path(self.c.f.skill)
        self.candidate = self.c.h.candidate
        self.exact = self.c.authoring.authorize_diff(
            self.owner,
            self.candidate['candidate_id'],
            expected_generation=1,
            before_hash=self.candidate['base_hash'],
            after_hash=self.candidate['content_hash'],
            event_key='activation-exact-diff',
        )
        self.activations = IA.Activations(
            self.assets, agent_key=lambda brain, slug: AGENTS.get(slug, '')
        )
        IA.configure(self.store.path, self.assets.blobs)
        self.addCleanup(IA.configure, None, None)
        self.canonical = self.skill.read_bytes()
        self.slug = self.skill.parent.name

    def apply(self, agent='ke-toan', key='apply-ke-toan', candidate=None):
        chosen = candidate or self.candidate['candidate_id']
        return self.activations.apply(self.owner, chosen, agent, event_key=key)

    def seen(self, agent=None):
        """Skill bytes a dashboard owner chat with `agent` (or no agent) would be served."""
        with bound_turn('dashboard', la_chu=True, agent=agent_ref(agent) if agent else None):
            asset = IA.effective_skill_asset(self.root, self.slug)
        return None if asset is None else asset.content

    def overlay(self):
        return self.assets.blobs.read(self.owner.brain_id, self.candidate['content_hash'])


class ActivationTests(ActivationBase):
    def revert(self, activation_id, generation, key, brain=None):
        return self.activations.revert(
            brain or self.owner, activation_id, expected_generation=generation, event_key=key
        )

    def disable_skill(self):
        """Move the skill folder under skills/.disabled, as the toggle route does."""
        disabled = self.root / 'skills' / '.disabled' / self.slug
        disabled.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(self.skill.parent), str(disabled))
        return disabled

    def revoke_exact_diff(self, key):
        self.c.authoring.records.revoke_authority(
            self.owner, self.exact['authority_id'], expected_generation=1, event_key=key
        )

    def test_apply_serves_overlay_only_in_the_chosen_assistant_chat(self):
        applied = self.apply()
        self.assertEqual(
            (applied['state'], applied['generation'], applied['evidence_level']),
            ('active', 1, 'manual_trial'),
        )
        self.assertEqual(
            applied['selector'],
            {'context': 'dm', 'agent_key': AGENTS['ke-toan'], 'agent_slug': 'ke-toan'},
        )
        self.assertEqual(self.seen('ke-toan'), self.overlay())
        self.assertEqual(self.seen('ban-hang'), self.canonical)
        self.assertEqual(self.seen(None), self.canonical)
        # Activation is a pointer: the file on disk keeps its original bytes.
        self.assertEqual(self.skill.read_bytes(), self.canonical)
        self.assertEqual(SR.read_skill_asset(self.root, self.slug).content, self.canonical)

    def test_cli_transport_never_sees_the_overlay(self):
        self.apply()
        with bound_turn('dashboard', agent=agent_ref('ke-toan')), IA.cli_transport():
            served = IA.effective_skill_asset(self.root, self.slug).content
            self.assertEqual(served, self.canonical)

    def test_apply_is_idempotent_and_one_pointer_per_scope(self):
        initial = self.apply()
        self.assertEqual(self.apply(), initial)
        with self.assertRaises(IM.ConflictError):
            # Reusing an event key with another payload is a conflict, not a replay.
            self.apply(agent='ban-hang')
        with self.assertRaisesRegex(IM.ConflictError, 'scope_busy'):
            self.apply(key='apply-ke-toan-again')
        second = self.apply(agent='ban-hang', key='apply-ban-hang')
        self.assertNotEqual(second['scope_hash'], initial['scope_hash'])

    def test_revert_moves_pointer_back_and_is_idempotent(self):
        activation_id = self.apply()['activation_id']
        with self.assertRaisesRegex(IM.ConflictError, 'stale'):
            self.revert(activation_id, 2, 'revert-stale')
        reverted = self.revert(activation_id, 1, 'revert-1')
        self.assertEqual((reverted['state'], reverted['generation']), ('reverted', 2))
        self.assertEqual(self.revert(activation_id, 1, 'revert-1'), reverted)
        with self.assertRaisesRegex(IM.ConflictError, 'stale|not_active'):
            self.revert(activation_id, 2, 'revert-2')
        self.assertEqual(self.seen('ke-toan'), self.canonical)
        # Once reverted, the same scope may take a fresh pointer.
        self.assertEqual(self.apply(key='apply-again')['state'], 'active')

    def test_owner_edit_suspends_and_never_merges(self):
        applied = self.apply()
        owner_version = self.canonical + b'\nOwner added this line.\n'
        self.skill.write_bytes(owner_version)
        self.assertEqual(self.seen('ke-toan'), owner_version)
        self.assertEqual(
            self.activations.reconcile(self.owner),
            [{'activation_id': applied['activation_id'], 'reason': 'canonical_changed'}],
        )
        record = self.activations.list(self.owner)[0]
        self.assertEqual((record['state'], record['generation']), ('suspended', 2))
        self.assertEqual(self.skill.read_bytes(), owner_version)
        with self.assertRaisesRegex(IM.ConflictError, 'base_changed'):
            self.apply(key='apply-after-edit')

    def test_disabled_skill_is_not_revived(self):
        applied = self.apply()
        self.disable_skill()
        self.assertIsNone(self.seen('ke-toan'))
        self.assertEqual(
            self.activations.reconcile(self.owner),
            [{'activation_id': applied['activation_id'], 'reason': 'source_unavailable'}],
        )

    def test_revoked_authority_stops_serving_and_suspends(self):
        applied = self.apply()
        self.revoke_exact_diff('revoke-exact-diff')
        self.assertEqual(self.seen('ke-toan'), self.canonical)
        self.assertEqual(self.activations.reconcile(self.owner)[0]['reason'], 'authority_revoked')
        with self.assertRaisesRegex(PermissionError, 'authority'):
            self.apply(key='apply-revoked')
        listed_first = self.activations.list(self.owner)[0]
        self.assertEqual(listed_first['activation_id'], applied['activation_id'])

    def test_policy_off_refuses_new_apply_but_keeps_owner_accepted_pointer(self):
        self.apply()
        version = self.assets.get_policy(self.owner)['version']
        self.assets.set_policy(self.owner, 'off', expected_version=version, event_key='policy-off')
        self.assertEqual(self.seen('ke-toan'), self.overlay())
        with self.assertRaisesRegex(PermissionError, 'disabled'):
            self.apply(agent='ban-hang', key='apply-while-off')

    def test_region_authority_alone_cannot_apply(self):
        self.revoke_exact_diff('revoke-before-apply')
        with self.assertRaisesRegex(PermissionError, 'authority'):
            self.apply()

    def test_unknown_agent_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'agent'):
            self.apply(agent='khong-co')

    def test_agent_resolved_only_for_valid_slug_later_cheap_checks(self):
        looked_up = []

        def recording_lookup(brain, slug):
            looked_up.append(slug)
            return AGENTS.get(slug, '')

        self.activations.agent_key = recording_lookup
        for malformed in ('../whatever', 'a/b', '', 'x' * 200):
            with self.subTest(bad=malformed), self.assertRaisesRegex(ValueError, 'agent'):
                self.apply(agent=malformed, key='apply-bad-' + str(len(malformed)))
        with self.assertRaises(PermissionError):
            self.activations.apply(
                self.owner, 'missing-candidate', 'ke-toan', event_key='apply-missing-candidate'
            )
        # Bad slugs and unknown candidates are rejected before the agent lookup runs.
        self.assertEqual(looked_up, [])

    def test_transient_read_failure_suspends_nothing(self):
        applied = self.apply()
        with unittest.mock.patch.object(SR, 'read_skill_asset', return_value=None):
            self.assertEqual(self.activations.reconcile(self.owner), [])
        self.assertEqual(self.activations.list(self.owner)[0]['state'], 'active')
        self.assertEqual(self.seen('ke-toan'), self.overlay())
        self.assertEqual(applied['state'], 'active')

    def test_disable_then_enable_never_revives_the_overlay(self):
        applied = self.apply()
        disabled = self.disable_skill()
        # Right after moving the folder, the toggle route calls suspend_source.
        self.assertEqual(
            self.activations.suspend_source(self.owner, self.slug),
            [{'activation_id': applied['activation_id'], 'reason': 'source_unavailable'}],
        )
        shutil.move(str(disabled), str(self.skill.parent))
        self.assertEqual(self.seen('ke-toan'), self.canonical)

    def test_recreated_file_with_identical_bytes_is_a_new_target(self):
        applied = self.apply()
        before = self.skill.stat()
        self.skill.unlink()
        self.skill.write_bytes(self.canonical)
        after = self.skill.stat()
        if (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino):
            # Some filesystems (ext4 among them) hand the freed inode straight back. Same bytes
            # in the same inode cannot be told apart from the original, and serving the overlay
            # on top of it does no harm.
            self.skipTest('filesystem reused the inode')
        self.assertEqual(self.seen('ke-toan'), self.canonical)
        self.assertEqual(
            self.activations.reconcile(self.owner),
            [{'activation_id': applied['activation_id'], 'reason': 'canonical_changed'}],
        )

    def test_other_brain_cannot_read_or_revert(self):
        applied = self.apply()
        stranger = self.c.f.other
        self.assertEqual(self.activations.list(stranger), [])
        with self.assertRaises(PermissionError):
            self.revert(applied['activation_id'], 1, 'revert-foreign', brain=stranger)

    def test_records_cannot_be_rewritten_or_deleted(self):
        activation_id = self.apply()['activation_id']
        tampering = (
            'UPDATE improvement_activations SET content_hash=base_hash WHERE id=?',
            "UPDATE improvement_activations SET state='active',generation=generation WHERE id=?",
            'DELETE FROM improvement_activations WHERE id=?',
        )
        with closing(sqlite3.connect(self.store.path)) as connection:
            for statement in tampering:
                with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(statement, (activation_id,))
        self.revert(activation_id, 1, 'revert-final')
        # Even a reverted record cannot be flipped back to active by hand.
        with (
            closing(sqlite3.connect(self.store.path)) as connection,
            self.assertRaises(sqlite3.IntegrityError),
        ):
            connection.execute(
                "UPDATE improvement_activations SET state='active',generation=3 WHERE id=?",
                (activation_id,),
            )

    def test_schema_eleven_is_installed_and_asserted(self):
        self.apply()
        self.assertEqual(IM._schema_version(self.store), IM.SCHEMA_VERSION)
        self.assertGreaterEqual(IM.SCHEMA_VERSION, 11)
        # Opening again is idempotent and re-checks the exact object definitions.
        IM.ensure(self.store)

    def label(self):
        """Turn the store back into a released schema-10 store (no activation objects)."""
        import improvement_activation_schema as S
        import improvement_canary_schema as C
        import improvement_routing_schema as RS

        def object_exists(connection, name):
            return connection.execute(
                'SELECT 1 FROM sqlite_master WHERE name=?', (name,)
            ).fetchone()

        def canary_kind(name):
            if name in CANARY_TABLES:
                return 'TABLE'
            return 'INDEX' if name.endswith('_live') else 'TRIGGER'

        def activation_kind(name):
            if name == 'improvement_activations':
                return 'TABLE'
            return 'INDEX' if '_live' in name or '_lookup' in name else 'TRIGGER'

        IM.ensure(self.store)
        with self.store._Tx(self.store) as connection:
            for table in LATER_TABLES:
                connection.execute(f'DROP TABLE IF EXISTS {table}')
            assert not any(object_exists(connection, name) for name in RS._NAMES)
            for name in reversed(C._NAMES):
                kind = canary_kind(name)
                # A trigger may already be gone with its table; only drop what is there.
                if kind != 'TRIGGER' or object_exists(connection, name):
                    connection.execute(f'DROP {kind} IF EXISTS {name}')
            for name in reversed(S._NAMES):
                connection.execute(f'DROP {activation_kind(name)} {name}')
            connection.execute('UPDATE improvement_schema SET version=10 WHERE id=1')

    def history(self):
        """Every row of every improvement table except the schema row and activations."""
        with closing(self.store._conn()) as connection:
            tables = [
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name LIKE 'improvement_%' AND name NOT IN ('improvement_schema','improvement_activations')"
                )
            ]
            return {
                table: connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
                for table in tables
            }

    def flat_history(self):
        return [tuple(row) for rows in self.history().values() for row in rows]

    def backups(self):
        pattern = self.store.path.name + '.pre-improvement-m2-activations.bak'
        return sorted(str(path) for path in self.store.path.parent.glob(pattern))

    def activations_table(self, connection):
        return connection.execute(ACTIVATIONS_TABLE_QUERY).fetchone()

    def test_ten_to_eleven_adds_tables_keeps_history_and_backs_up_once(self):
        self.label()
        rows_before = self.flat_history()
        IM.ensure(self.store)
        self.assertEqual(IM._schema_version(self.store), IM.SCHEMA_VERSION)
        self.assertEqual(self.flat_history(), rows_before)
        backups = self.backups()
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as backup:
            version = backup.execute('SELECT version FROM improvement_schema').fetchone()[0]
            self.assertEqual(version, 10)
            self.assertIsNone(self.activations_table(backup))
        # A second ensure must not write another backup.
        IM.ensure(self.store)
        self.assertEqual(self.backups(), backups)
        self.assertEqual(self.apply()['state'], 'active')

    def test_interrupted_ten_to_eleven_rolls_back_and_retry_succeeds(self):
        import improvement_activation_schema as S

        self.label()
        real_check = S.assert_installed
        failing_check = unittest.mock.patch.object(
            S, 'assert_installed', side_effect=IM.SchemaError('interrupted')
        )
        with failing_check, self.assertRaises(IM.SchemaError):
            IM.ensure(self.store)
        self.assertEqual(IM._schema_version(self.store), 10)
        with closing(self.store._conn()) as connection:
            self.assertIsNone(self.activations_table(connection))
        self.assertIs(S.assert_installed, real_check)
        IM.ensure(self.store)
        self.assertEqual(IM._schema_version(self.store), IM.SCHEMA_VERSION)

    def test_partial_activation_objects_on_label_refuse_prior_backup(self):
        self.label()
        with self.store._Tx(self.store) as connection:
            connection.execute('CREATE TABLE improvement_activations(private TEXT)')
        with self.assertRaises(IM.SchemaError):
            IM.ensure(self.store)
        self.assertEqual(IM._schema_version(self.store), 10)
        self.assertEqual(self.backups(), [])


class ActivationConsumerTests(ActivationBase):
    """The lazy router and the hub skill tool both go through the same resolver."""

    def under(self, agent, call):
        with bound_turn('dashboard', la_chu=True, agent=agent_ref(agent)):
            return call()

    def hub(self):
        import mcp_hub

        _, routes = mcp_hub._builtin_tools('full', str(self.root))
        use_skill = routes['naota_use_skill']['call']
        return lambda: asyncio.run(use_skill({'name': self.slug}))

    def test_hub_tool_serves_overlay_in_chosen_chat_and_canonical_over_cli(self):
        import mcp_hub  # noqa: F401

        self.apply()

        def as_text(raw):
            return raw.decode().replace('\r\n', '\n')

        def through_cli():
            with IA.cli_transport():
                return self.hub()()

        with unittest.mock.patch('skill_usage.bump'):
            self.assertEqual(self.under('ke-toan', self.hub()), as_text(self.overlay()))
            self.assertEqual(self.under('ban-hang', self.hub()), as_text(self.canonical))
            self.assertEqual(self.under('ke-toan', through_cli), as_text(self.canonical))

    def test_lazy_router_stays_canonical(self):
        """Phase 8 also serves CLI engines and never assistant chats, so it must stay canonical."""
        import hashlib
        from capability_registry import CapabilityRegistry
        from lazy_skill_runtime import LazySkillSource

        self.apply()
        registry = CapabilityRegistry(Path(self.c.f.root) / 'registry')
        source = LazySkillSource(registry)
        selected = self.under('ke-toan', lambda: source.resolve(self.root, self.slug))
        self.assertEqual(selected.action, 'load', selected.reason)
        canonical_digest = hashlib.sha256(self.canonical).hexdigest()
        self.assertTrue(selected.context_item.source_ref.endswith(canonical_digest))

    def test_http_hub_handler_marks_cli_transport(self):
        import mcp_hub

        flags_seen = []

        async def record_flag(*args, **kwargs):
            flags_seen.append(IA._CLI_TRANSPORT.get())
            return 'ok'

        class Request:
            headers = {'authorization': 'Bearer hub-test-token'}

        with (
            unittest.mock.patch.object(mcp_hub, 'hub_token', return_value='hub-test-token'),
            unittest.mock.patch.object(mcp_hub, 'tra_loi_jsonrpc', side_effect=record_flag),
        ):
            self.assertEqual(asyncio.run(mcp_hub.handle_http(Request())), 'ok')
        self.assertEqual(flags_seen, [True])
        # The flag is scoped to the request and is cleared afterwards.
        self.assertFalse(IA._CLI_TRANSPORT.get())

    def test_nested_team_or_kanban_work_never_inherits_the_chat_overlay(self):
        self.apply()
        accountant = agent_ref('ke-toan')
        nested_turns = (
            (('team',), {'agent': accountant}),
            (('dashboard',), {'agent': accountant, 'job': 'kanban:1'}),
            (('dashboard',), {'agent': accountant, 'team_gate': 'gate-1'}),
        )
        for args, kwargs in nested_turns:
            with bound_turn(*args, **kwargs):
                served = IA.effective_skill_asset(self.root, self.slug).content
                self.assertEqual(served, self.canonical)


class ActivationApiTests(ActivationBase):
    """Owner HTTP routes over the real service; stale and foreign calls get typed errors."""

    def setUp(self):
        super().setUp()
        import improvement_activation_api as API

        brains = {'brain': self.owner.brain_id, 'other': self.c.f.other.brain_id}

        def resolve(value):
            if value not in brains:
                raise ValueError('unknown_brain')
            return brains[value]

        self.client = self.make_client(
            API.ActivationApiDeps(activations=lambda: self.activations, resolve_brain=resolve)
        )

    @staticmethod
    def make_client(deps):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import improvement_activation_api as API

        app = FastAPI()
        API.register(app, deps)
        return TestClient(app)

    def apply_body(self, agent_slug, event_key, **extra):
        return {
            'candidate_id': self.candidate['candidate_id'],
            'agent_slug': agent_slug,
            'event_key': event_key,
            **extra,
        }

    def post_revert(self, activation_id, generation, event_key):
        return self.client.post(
            f'/improvement-activations/{activation_id}/revert',
            json={'expected_generation': generation, 'event_key': event_key},
        )

    def test_http_apply_list_revert_round_trip(self):
        reply = self.client.post(
            '/improvement-activations', json=self.apply_body('ke-toan', 'http-apply-0001')
        )
        self.assertEqual(reply.status_code, 200, reply.text)
        activation_id = reply.json()['activation']['activation_id']
        listed = self.client.get('/improvement-activations').json()
        self.assertEqual(
            [record['activation_id'] for record in listed['activations']], [activation_id]
        )
        self.assertIn('claude_code', listed['coverage']['not_served'])
        stale = self.post_revert(activation_id, 5, 'http-revert-stale')
        self.assertEqual(stale.status_code, 409)
        reverted = self.post_revert(activation_id, 1, 'http-revert-0001')
        self.assertEqual(reverted.json()['activation']['state'], 'reverted')
        self.assertEqual(self.seen('ke-toan'), self.canonical)

    def test_http_rejects_extra_fields_foreign_brain_and_unknown_agent(self):
        with_extra_field = self.apply_body('ke-toan', 'http-apply-extra', content_hash='0' * 64)
        reply = self.client.post('/improvement-activations', json=with_extra_field)
        self.assertEqual(reply.status_code, 422)
        reply = self.client.post(
            '/improvement-activations', json=self.apply_body('khong-co', 'http-apply-unknown')
        )
        self.assertEqual(reply.status_code, 422)
        reply = self.client.post(
            '/improvement-activations?brain=other',
            json=self.apply_body('ke-toan', 'http-apply-foreign'),
        )
        self.assertIn(reply.status_code, (403, 404))

    def test_http_writes_require_a_browser_session(self):
        from fastapi.responses import JSONResponse
        import improvement_activation_api as API

        no_session = self.make_client(
            API.ActivationApiDeps(
                activations=lambda: self.activations,
                resolve_brain=lambda value: self.owner.brain_id,
                owner_session=lambda request: JSONResponse({'ok': False}, status_code=403),
            )
        )
        denied = no_session.post(
            '/improvement-activations', json=self.apply_body('ke-toan', 'http-apply-token')
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(self.activations.list(self.owner), [])
        # Reading the list stays open without a session.
        self.assertEqual(no_session.get('/improvement-activations').status_code, 200)

    def test_http_list_records_drift_suspension(self):
        self.apply()
        self.skill.write_bytes(self.canonical + b'\nOwner edit.\n')
        first = self.client.get('/improvement-activations').json()['activations'][0]
        self.assertEqual((first['state'], first['reason']), ('suspended', 'canonical_changed'))


if __name__ == '__main__':
    unittest.main()
