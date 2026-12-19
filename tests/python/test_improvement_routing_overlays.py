"""Routing overlays (M4): a new skill description is scored, applied to the main chat only,
reverted on request and dropped as soon as the owner's skill file drifts or is disabled.
"""

from _paths import ROOT, SERVER  # noqa: F401

import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import improvement_routing as R
import improvement_store as IM
import test_improvement_activation as base
from capability_registry import CapabilityRegistry
from lazy_skill_runtime import LazySkillSource

RECONCILE_QUERIES = (
    'doi soat ma hang giua hai bang',
    'doi soat so tien thanh toan',
    'doi soat don hang ton kho',
    'doi soat cong no khach hang',
    'doi soat hoa don nha cung cap',
)
# Five queries the new description should win, one it must leave alone, one owned by another skill.
CASES = [dict(query=text, expected='report', kind='positive') for text in RECONCILE_QUERIES]
CASES.append(dict(query='thoi tiet hom nay', expected='', kind='negative'))
CASES.append(dict(query='soan thu cam on khach hang', expected='viet-email', kind='competing'))

DESCRIPTION = 'Doi soat ma hang, so tien, don hang, cong no, hoa don'
DEBT_QUERY = 'doi soat cong no khach hang'

COMPETING_SKILL = (
    b'---\nname: viet-email\ndescription: Soan thu gui khach hang\n---\nWrite email.\n'
)

# Tables a schema 12 store lacks; the test drops them to fake an old database.
TABLES_ADDED_AFTER_TWELVE = (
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


class RoutingOverlayTests(base.ActivationBase):
    def setUp(self):
        super().setUp()
        rival = self.root / 'skills' / 'viet-email' / 'SKILL.md'
        rival.parent.mkdir(parents=True, exist_ok=True)
        rival.write_bytes(COMPETING_SKILL)
        self.routing = R.Routing(self.assets)
        self.target = self.candidate['target_id']

    def evaluate(self, description=DESCRIPTION, key='routing-evaluate', cases=CASES):
        return self.routing.evaluate(self.owner, self.target, description, cases, event_key=key)

    def apply(self, candidate, key):
        return self.routing.apply(self.owner, candidate['candidate_id'], event_key=key)

    def live_routing(self, folder):
        """A Routing that scores with the real skill finder over a fresh registry."""
        return R.Routing(self.assets, registry=CapabilityRegistry(self.root.parent / folder))

    def assertMainChatHasNoOverlay(self):
        self.assertEqual(R.main_chat_descriptions(self.root), {})

    def assertSkillFileUntouched(self):
        self.assertEqual(self.skill.read_bytes(), self.canonical)

    def test_scoring_stores_one_candidate_and_replays_by_event_key(self):
        scored = self.evaluate()
        self.assertEqual(scored['verdict'], 'eligible')
        self.assertEqual(scored['report']['outcomes']['win'], 5)
        # Same event key again must hand back the stored answer, not a new candidate.
        self.assertEqual(self.evaluate(), scored)
        stored = self.routing.candidates(self.owner, target_id=self.target)
        self.assertEqual(stored[0]['candidate_id'], scored['candidate_id'])
        self.assertSkillFileUntouched()

    def test_applied_overlay_feeds_main_chat_routing_and_reverts_cleanly(self):
        scored = self.evaluate()
        self.assertMainChatHasNoOverlay()
        overlay = self.apply(scored, 'routing-apply')
        self.assertEqual(overlay['scope'], {'context': 'main'})

        served = R.main_chat_descriptions(self.root)
        self.assertEqual(served, {'report': DESCRIPTION})
        finder = LazySkillSource(CapabilityRegistry(self.root.parent / 'registry'))
        hit = finder.resolve(self.root, DEBT_QUERY, descriptions=served)
        self.assertEqual((hit.action, hit.slug), ('load', 'report'))
        self.assertEqual(hit.context_item.metadata['routing_description'], 'overlay')
        without_overlay = finder.resolve(self.root, DEBT_QUERY, descriptions={'other': 'x'})
        self.assertNotEqual(without_overlay.slug, 'report')

        listing = [
            {'slug': 'report', 'description': 'old'},
            {'slug': 'viet-email', 'description': 'e'},
        ]
        merged = R.with_descriptions(listing, served)
        self.assertEqual([item['description'] for item in merged], [DESCRIPTION, 'e'])
        self.assertSkillFileUntouched()

        undone = self.routing.revert(
            self.owner, overlay['overlay_id'], expected_generation=1, event_key='routing-revert'
        )
        self.assertEqual(undone['state'], 'reverted')
        self.assertMainChatHasNoOverlay()

    def test_rejected_score_blocks_apply(self):
        # A description that steals the rival skill's query scores as rejected.
        thank_you = dict(query='gui thu cam on khach hang', expected='viet-email', kind='competing')
        greedy = self.evaluate(
            'Gui thu cam on khach hang moi tuan', key='routing-steal', cases=[thank_you]
        )
        self.assertEqual(greedy['verdict'], 'rejected')
        with self.assertRaisesRegex(PermissionError, 'rejected'):
            self.apply(greedy, 'routing-apply-rejected')

    def test_owner_edit_suspends_the_overlay(self):
        scored = self.evaluate()
        overlay = self.apply(scored, 'routing-apply-drift')
        self.skill.write_bytes(self.canonical + b'\nOwner edit.\n')
        self.assertMainChatHasNoOverlay()
        dropped = [{'overlay_id': overlay['overlay_id'], 'reason': 'canonical_changed'}]
        self.assertEqual(self.routing.reconcile(self.owner), dropped)
        with self.assertRaises(IM.ConflictError):
            self.apply(scored, 'routing-apply-after-edit')

    def test_disabled_skill_gets_no_overlay(self):
        self.apply(self.evaluate(), 'routing-apply-disabled')
        parked = self.root / 'skills' / '.disabled' / self.slug
        parked.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(self.skill.parent), str(parked))
        self.assertMainChatHasNoOverlay()

    def test_second_overlay_on_same_skill_is_busy(self):
        self.apply(self.evaluate(), 'routing-apply-one')
        later = self.evaluate('Doi soat cong no va hoa don', key='routing-evaluate-two')
        with self.assertRaisesRegex(IM.ConflictError, 'busy'):
            self.apply(later, 'routing-apply-two')

    def test_live_router_scores_and_refuses_bad_inputs(self):
        live = self.live_routing('registry-live')

        def score(description, cases, key):
            return live.evaluate(self.owner, self.target, description, cases, event_key=key)

        scored = score(DESCRIPTION, CASES, 'routing-live-eval')
        self.assertIn(scored['verdict'], ('eligible', 'inconclusive'))
        self.assertEqual(len(scored['report']['cases']), len(CASES))

        frontmatter_tail = self.skill.read_text(encoding='utf-8').split('description:', 1)[1]
        current_description = frontmatter_tail.splitlines()[0].strip()
        with self.assertRaisesRegex(ValueError, 'unchanged'):
            score(current_description, CASES, 'routing-unchanged')
        # Without the negative and competing cases nothing guards against regressions.
        with self.assertRaisesRegex(ValueError, 'regression'):
            score(DESCRIPTION, CASES[:5], 'routing-no-regression')

        translated = self.canonical.replace(b'\n---\n', b'\ndescription_en: English text\n---\n', 1)
        self.skill.write_bytes(translated)
        with self.assertRaisesRegex(ValueError, 'translated'):
            score(DESCRIPTION, CASES, 'routing-translated')

    def test_live_decider_ranks_with_the_overlay(self):
        live = self.live_routing('registry-index')
        decide = live._decider(self.root)
        without = decide(DEBT_QUERY, None)
        with_overlay = decide(DEBT_QUERY, {'report': DESCRIPTION})
        self.assertEqual(with_overlay['slug'], 'report')
        self.assertIn(with_overlay['action'], ('load', 'suggest'))
        self.assertNotEqual(without, with_overlay)
        scored = live.evaluate(
            self.owner, self.target, DESCRIPTION, CASES, event_key='routing-live-index'
        )
        self.assertEqual(scored['report']['measured_router'], 'naota_skill_finder')

    def test_only_api_turns_see_overlay_text(self):
        import main

        # Importing main repoints read time at its own state, so aim it back at this store.
        base.IA.configure(self.store.path, self.assets.blobs)
        self.apply(self.evaluate(key='routing-prompt-eval'), 'routing-prompt-apply')

        # The router lists slugs only. Descriptions travel in the per-turn suggestion, and an
        # API turn is the one that shows and ranks by the owner's overlay.
        api_head = main._skill_turn_head(str(self.root), '', DEBT_QUERY, overlays=True)
        cli_head = main._skill_turn_head(str(self.root), '', DEBT_QUERY)
        self.assertIn(DESCRIPTION, api_head)
        self.assertNotIn(DESCRIPTION, cli_head)
        router_prompt = main.build_adaptive_source_prompt(
            str(self.root), include_skills=True, routing_overlays=True
        )
        self.assertIn('report', router_prompt)
        self.assertNotIn(DESCRIPTION, router_prompt)

    def test_task_bound_scope_ignores_live_overlays(self):
        self.apply(self.evaluate(key='routing-scope-eval'), 'routing-scope-apply')
        with patch('improvement_task_skill_scope.has_binding', return_value=True):
            self.assertMainChatHasNoOverlay()

    def test_upgrade_from_schema_twelve_backs_up_once(self):
        IM.ensure(self.store)
        with self.store._Tx(self.store) as db:
            for table in TABLES_ADDED_AFTER_TWELVE:
                db.execute(f'DROP TABLE {table}')
            db.execute('UPDATE improvement_schema SET version=12 WHERE id=1')

        IM.ensure(self.store)
        self.assertEqual(IM._schema_version(self.store), IM.SCHEMA_VERSION)
        backup_name = self.store.path.name + '.pre-improvement-m4-routing.bak'
        backups = list(self.store.path.parent.glob(backup_name))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as db:
            row = db.execute('SELECT version FROM improvement_schema').fetchone()
            self.assertEqual(row[0], 12)

        # A store already on the current schema must not be backed up a second time.
        refuse_backup = AssertionError('no second backup')
        with patch.object(self.store, '_backup_before', side_effect=refuse_backup):
            IM.ensure(self.store)

    def test_http_evaluate_apply_list_and_reject(self):
        import improvement_activation_api as API

        deps = API.ActivationApiDeps(
            activations=lambda: self.activations,
            resolve_brain=lambda value: self.owner.brain_id,
            routing=lambda: self.routing,
        )
        app = FastAPI()
        API.register(app, deps)
        client = TestClient(app)

        def evaluate_body(description, key):
            return dict(target_id=self.target, description=description, cases=CASES, event_key=key)

        evaluated = client.post(
            '/improvement-routing/evaluate', json=evaluate_body(DESCRIPTION, 'http-routing-eval')
        )
        self.assertEqual(evaluated.status_code, 200, evaluated.text)
        candidate_id = evaluated.json()['routing']['candidate_id']
        applied = client.post(
            f'/improvement-routing/{candidate_id}/apply', json={'event_key': 'http-routing-apply'}
        ).json()
        listing = client.get(f'/improvement-routing?target_id={self.target}').json()
        self.assertEqual(listing['overlays'][0]['overlay_id'], applied['overlay']['overlay_id'])
        self.assertIn('assistant_chats', listing['coverage']['not_served'])

        too_long = client.post(
            '/improvement-routing/evaluate', json=evaluate_body('x' * 1100, 'http-routing-bad')
        )
        self.assertEqual(too_long.status_code, 422)


class CanaryRoutingEngineTests(unittest.TestCase):
    """The Phase 8 canary passes overlay descriptions to API engines but not to CLI engines."""

    def descriptions_seen(self, provider_kind):
        """Run one canary prepare and return the `descriptions` each skill lookup received."""
        import test_adaptive_context_phase8 as phase8
        from adaptive_context_runtime import AdaptiveContextCanary
        from context_compiler import ContextCompiler
        from context_runtime import ObserveRuntime

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch:
            scratch = Path(scratch)
            brain = scratch / 'brain'
            state = scratch / 'state'
            phase8._write(
                brain / 'skills' / 'webcake' / 'SKILL.md',
                '---\nname: Webcake\ndescription: Xuat landing page Webcake\n---\nBody.',
            )
            settings = phase8._settings('lazy_skill_canary')
            settings['context_runtime']['lazy_skill_canary']['provider_kinds'] = ['api', 'cli']

            registry = CapabilityRegistry(state)
            observer = ObserveRuntime(state, settings_reader=lambda: settings)
            canary = AdaptiveContextCanary(
                state, registry, ContextCompiler(registry), observer, lambda: settings
            )
            canary.routing_descriptions = lambda _brain: {'webcake': 'Overlay description'}

            seen = []
            original_resolve = canary.skills.resolve

            def record_and_resolve(*args, **kwargs):
                seen.append(kwargs.get('descriptions'))
                return original_resolve(*args, **kwargs)

            turn = (
                None,
                'Xuat landing page Webcake',
                brain,
                's',
                phase8._messages(),
                'dashboard',
                'groq',
                'llama-test',
                provider_kind,
                lambda _m, _s: 'base',
            )
            with patch.object(canary.skills, 'resolve', side_effect=record_and_resolve):
                canary.prepare(*turn)
            return seen

    def test_canary_hands_overlays_to_api_engines_only(self):
        self.assertEqual(self.descriptions_seen('api'), [{'webcake': 'Overlay description'}])
        self.assertEqual(self.descriptions_seen('cli'), [None])


if __name__ == '__main__':
    unittest.main()
