"""M3 canary: session arms, owner verdicts, suspension after two failures, the promotion gate, grants.

A fake clock drives the 7-day window here. It is a technical check of the rule, never a live canary:
a real promotion needs real days and real owner verdicts.
"""

from _paths import ROOT, SERVER  # noqa: F401

import sqlite3
import unittest
import unittest.mock
from contextlib import closing, contextmanager

import improvement_canary as CN
import improvement_store as IM
import test_improvement_activation as base
import turn_context

DAY = 86400
ACCOUNTANT = 'ke-toan'
SALES = 'ban-hang'
REPORT_ID = 'icr_' + '1' * 32
CANARY_TABLES = (
    'improvement_canaries',
    'improvement_canary_exposures',
    'improvement_canary_verdicts',
    'improvement_auto_scopes',
)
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


@contextmanager
def owner_turn(session, message, agent=ACCOUNTANT):
    """Run the block inside a dashboard owner turn for one assistant."""
    token = turn_context.bind(
        turn_context.make(
            'dashboard',
            la_chu=True,
            session_id=session,
            message_id=message,
            agent={'key': base.AGENTS[agent], 'slug': agent},
        )
    )
    try:
        yield
    finally:
        turn_context.reset(token)


def verdict_rows(prefix, arm, count):
    return [
        {'session_id': f'{prefix}{n}', 'message_id': 1, 'arm': arm, 'verdict': 'pass'}
        for n in range(count)
    ]


class PureCanaryTests(unittest.TestCase):
    def test_bucket_is_stable_and_allocation_bounds_the_arm(self):
        self.assertEqual(CN.bucket('salt', 's1'), CN.bucket('salt', 's1'))
        self.assertEqual(CN.arm(10, 'salt', ''), 'control')
        population = [f'session-{n}' for n in range(2000)]
        in_canary = sum(1 for session in population if CN.arm(10, 'salt', session) == 'canary')
        share = in_canary / len(population)
        self.assertGreater(share, 0.06)
        self.assertLess(share, 0.14)
        for invalid in (0, 100, 10.0, True):
            with self.subTest(bad=invalid), self.assertRaises(ValueError):
                CN.allocation(invalid)

    def test_observation_needs_seven_days_and_ten_canary_verdicts(self):
        ten = verdict_rows('s', 'canary', 10)

        def sufficient(rows, now):
            return CN.observation([], rows, started_at=0, now=now)['sufficient']

        self.assertFalse(sufficient(ten, 6.9 * DAY))
        self.assertFalse(sufficient(ten[:9], 30 * DAY))
        self.assertTrue(sufficient(ten, 7 * DAY))
        self.assertFalse(sufficient(verdict_rows('c', 'control', 20), 30 * DAY))

    def test_pilot_conclusion_is_honest(self):
        def conclusion(report, split):
            return CN.pilot_conclusion(report, split)['conclusion']

        qualified = {
            'mechanical_verdict': 'eligible',
            'complete': True,
            'pilot': {'numeric_gate': True},
            'outcomes': {'qualification': {'win': 6, 'loss': 0, 'tie': 14, 'unknown': 0}},
            'statistics': {'p_value': 0.015625},
        }
        self.assertEqual(conclusion(qualified, 'final'), 'improved_in_scope')
        only_tuning = dict(qualified)
        only_tuning['outcomes'] = {'tuning': {'win': 3, 'loss': 0, 'tie': 3, 'unknown': 0}}
        self.assertEqual(conclusion(only_tuning, 'tuning'), 'insufficient_evidence')
        all_ties = {
            'mechanical_verdict': 'inconclusive',
            'complete': True,
            'outcomes': {'tuning': {'win': 0, 'loss': 0, 'tie': 6, 'unknown': 0}},
        }
        self.assertEqual(conclusion(all_ties, 'tuning'), 'equivalent')
        self.assertEqual(
            conclusion({**all_ties, 'mechanical_verdict': 'rejected'}, 'tuning'), 'worse'
        )
        self.assertEqual(CN.wilson(5, 5)[1], 1.0)
        self.assertIsNone(CN.wilson(0, 0))


class CanaryBase(base.ActivationBase):
    def setUp(self):
        super().setUp()
        self.now = [1_000_000.0]

        def clock():
            return self.now[0]

        self.activations.clock = clock
        self.canaries = CN.Canaries(self.activations, clock=clock)

    def start(self, allocation=50, key='canary-start'):
        return self.activations.apply(
            self.owner,
            self.candidate['candidate_id'],
            ACCOUNTANT,
            event_key=key,
            allocation_pct=allocation,
        )

    def query(self, sql, params=()):
        with closing(sqlite3.connect(self.store.path)) as connection:
            return connection.execute(sql, params).fetchall()

    def salt(self, activation_id):
        return self.query(
            'SELECT salt FROM improvement_canaries WHERE activation_id=?', (activation_id,)
        )[0][0]

    def sessions(self, activation, wanted, count=1):
        salt = self.salt(activation['activation_id'])
        share = activation['canary']['allocation_pct']
        picked = []
        for n in range(10_000):
            candidate = f'conv-{n}'
            if CN.arm(share, salt, candidate) != wanted:
                continue
            picked.append(candidate)
            if len(picked) == count:
                return picked
        raise AssertionError('no session in arm')

    def read(self, session, message=1, agent=ACCOUNTANT):
        with owner_turn(session, message, agent):
            return base.IA.effective_skill_asset(self.root, self.slug).content

    def exposures(self):
        return self.query(
            'SELECT session_id,message_id,arm FROM improvement_canary_exposures ORDER BY session_id,message_id'
        )

    def candidate_row(self):
        with closing(self.store._conn()) as connection:
            return connection.execute(
                'SELECT * FROM improvement_skill_candidates WHERE id=?',
                (self.candidate['candidate_id'],),
            ).fetchone()


class CanaryTests(CanaryBase):
    def verdict(self, running, conversation, verdict, message=1, key=None):
        return self.canaries.verdict(
            self.owner,
            running['activation_id'],
            conversation,
            message,
            verdict,
            event_key=key or f'verdict-{conversation}-{message}-{verdict}',
        )

    def promote(self, running, generation, key):
        return self.canaries.promote(
            self.owner, running['activation_id'], expected_generation=generation, event_key=key
        )

    def pass_ten_canary_sessions(self, running):
        for conversation in self.sessions(running, 'canary', 10):
            self.read(conversation)
            self.verdict(running, conversation, 'pass')

    def revert(self, running, key):
        self.activations.revert(
            self.owner, running['activation_id'], expected_generation=1, event_key=key
        )

    def test_session_arm_is_pinned_and_both_arms_are_recorded_once(self):
        running = self.start()
        self.assertEqual(running['canary']['state'], 'canary')
        canary_session = self.sessions(running, 'canary')[0]
        control_session = self.sessions(running, 'control')[0]
        for _repeat in range(3):
            self.assertEqual(self.read(canary_session), self.overlay())
            self.assertEqual(self.read(control_session), self.canonical)
        expected = [(canary_session, 1, 'canary'), (control_session, 1, 'control')]
        self.assertEqual(sorted(self.exposures()), sorted(expected))
        self.read(canary_session, message=2)
        self.assertEqual(len(self.exposures()), 3)
        # Other assistants never join this canary.
        self.assertEqual(self.read(canary_session, agent=SALES), self.canonical)
        self.assertEqual(len(self.exposures()), 3)

    def test_verdict_requires_an_exposure_and_is_recorded_once(self):
        running = self.start()
        conversation = self.sessions(running, 'canary')[0]
        with self.assertRaises(PermissionError):
            self.verdict(running, conversation, 'pass')
        self.read(conversation)
        recorded = self.verdict(running, conversation, 'pass')
        self.assertEqual(recorded['arm'], 'canary')
        self.assertEqual(self.verdict(running, conversation, 'pass'), recorded)
        with self.assertRaisesRegex(IM.ConflictError, 'recorded'):
            self.verdict(running, conversation, 'fail', key='second-verdict')

    def test_two_failing_canary_sessions_suspend_and_control_failures_do_not(self):
        running = self.start()
        first_canary, second_canary = self.sessions(running, 'canary', 2)
        for conversation in self.sessions(running, 'control', 3):
            self.read(conversation)
            self.assertFalse(self.verdict(running, conversation, 'fail')['suspended'])
        self.read(first_canary)
        self.assertFalse(self.verdict(running, first_canary, 'fail')['suspended'])
        self.read(second_canary)
        self.assertTrue(self.verdict(running, second_canary, 'fail')['suspended'])
        listed = self.activations.list(self.owner)[0]
        self.assertEqual((listed['state'], listed['reason']), ('suspended', 'canary_regression'))
        self.assertEqual(listed['canary']['state'], 'ended')
        self.assertEqual(self.read(first_canary, message=9), self.canonical)

    def test_promotion_needs_the_full_window_then_serves_everyone(self):
        running = self.start()
        control_session = self.sessions(running, 'control')[0]
        self.pass_ten_canary_sessions(running)
        generation = self.canaries.summary(self.owner, running['activation_id'])['generation']
        with self.assertRaisesRegex(PermissionError, 'insufficient'):
            self.promote(running, generation, 'promote-early')
        self.now[0] += 7 * DAY
        with self.assertRaisesRegex(IM.ConflictError, 'stale'):
            self.promote(running, generation + 5, 'promote-stale')
        promoted = self.promote(running, generation, 'promote-after-window')
        self.assertEqual(promoted['state'], 'promoted')
        self.assertEqual(self.read(control_session, message=5), self.overlay())

    def test_promotion_refuses_after_the_owner_edited_the_skill(self):
        running = self.start()
        self.pass_ten_canary_sessions(running)
        self.now[0] += 8 * DAY
        self.skill.write_bytes(self.canonical + b'\nOwner edit during canary.\n')
        with self.assertRaises(IM.ConflictError):
            self.promote(running, 1, 'promote-drift')

    def test_unjudgeable_turns_fail_closed_to_control(self):
        running = self.start()
        canary_session = self.sessions(running, 'canary')[0]
        # Steer follow-ups carry no message id.
        self.assertEqual(self.read(canary_session, message=0), self.canonical)
        self.assertEqual(self.read('', message=3), self.canonical)
        with owner_turn(canary_session, 4), base.IA.cli_transport():
            served = base.IA.effective_skill_asset(self.root, self.slug).content
            self.assertEqual(served, self.canonical)
        self.assertEqual(self.exposures(), [])

    def test_exposure_rides_the_callers_open_transaction(self):
        import time

        running = self.start()
        canary_session = self.sessions(running, 'canary')[0]
        with owner_turn(canary_session, 7):
            began = time.monotonic()
            with self.store._Tx(self.store) as transaction:
                served = base.IA.effective_skill_asset(self.root, self.slug, connection=transaction)
            self.assertLess(time.monotonic() - began, 2.0)
        self.assertEqual(served.content, self.overlay())
        self.assertEqual(self.exposures(), [(canary_session, 7, 'canary')])

    def test_lost_exposure_never_serves_the_candidate(self):
        running = self.start()
        canary_session = self.sessions(running, 'canary')[0]
        with closing(sqlite3.connect(self.store.path, timeout=5)) as writer_lock:
            writer_lock.execute('BEGIN IMMEDIATE')
            try:
                self.assertEqual(self.read(canary_session, message=8), self.canonical)
            finally:
                writer_lock.rollback()
        self.assertEqual(self.exposures(), [])

    def test_verdicts_only_while_the_canary_runs(self):
        running = self.start()
        conversation = self.sessions(running, 'canary')[0]
        self.read(conversation)
        self.revert(running, 'revert-before-verdict')
        with self.assertRaisesRegex(IM.ConflictError, 'not_running'):
            self.verdict(running, conversation, 'pass')

    def test_promotion_rechecks_the_skill_inside_the_transaction(self):
        running = self.start()
        self.pass_ten_canary_sessions(running)
        self.now[0] += 8 * DAY
        real_read = base.SR.read_skill_asset
        reads = []

        def edit_after_first_read(*args, **kwargs):
            asset = real_read(*args, **kwargs)
            reads.append(1)
            if len(reads) == 1:
                self.skill.write_bytes(
                    self.canonical + b'\nEdited between the read and the transaction.\n'
                )
            return asset

        with (
            unittest.mock.patch.object(
                base.SR, 'read_skill_asset', side_effect=edit_after_first_read
            ),
            self.assertRaisesRegex(IM.ConflictError, 'basis_changed'),
        ):
            self.promote(running, 1, 'promote-race')

    def test_grant_opens_nothing_when_the_assistant_identity_changed(self):
        self.canaries.grant(
            self.owner, self.candidate['target_id'], ACCOUNTANT, 10, event_key='grant-identity'
        )
        candidate = self.candidate_row()

        def recreated_key(brain, slug):
            return 'agent-recreated-2' if slug == ACCOUNTANT else ''

        self.activations.agent_key = recreated_key
        opened = self.canaries.open_granted(self.owner, candidate)
        self.assertEqual(opened[0]['skipped'], 'auto_scope_identity_changed')
        self.assertEqual(self.activations.list(self.owner), [])

    def test_revert_ends_the_canary(self):
        running = self.start()
        self.revert(running, 'revert-canary')
        summary = self.canaries.summary(self.owner, running['activation_id'])
        self.assertEqual(summary['state'], 'ended')

    def test_grants_open_canaries_only_for_qualified_candidates(self):
        target = self.candidate['target_id']
        grant = self.canaries.grant(self.owner, target, ACCOUNTANT, 10, event_key='grant-auto')
        with self.assertRaisesRegex(IM.ConflictError, 'exists'):
            self.canaries.grant(self.owner, target, ACCOUNTANT, 20, event_key='grant-again')
        candidate = self.candidate_row()
        self.assertEqual(self.canaries.auto_apply_for_report(self.owner, 'icr_' + '0' * 32), [])
        opened = self.canaries.open_granted(self.owner, candidate)
        self.assertEqual(opened[0]['canary']['allocation_pct'], 10)
        # The same key replays.
        self.assertEqual(self.canaries.open_granted(self.owner, candidate)[0]['state'], 'active')
        self.canaries.revoke_grant(
            self.owner, grant['grant_id'], expected_generation=1, event_key='revoke-auto'
        )
        self.assertEqual(self.canaries.open_granted(self.owner, candidate), [])
        # The canary the grant already opened stays (spec 18.2).
        self.assertEqual(self.activations.list(self.owner)[0]['state'], 'active')

    def test_schema_twelve_from_eleven_adds_tables_once(self):
        import improvement_canary_schema as canary_schema

        def object_kind(name):
            if name in CANARY_TABLES:
                return 'TABLE'
            return 'INDEX' if name.endswith('_live') else 'TRIGGER'

        IM.ensure(self.store)
        with self.store._Tx(self.store) as connection:
            for table in LATER_TABLES:
                connection.execute(f'DROP TABLE IF EXISTS {table}')
            for name in reversed(canary_schema._NAMES):
                connection.execute(f'DROP {object_kind(name)} IF EXISTS {name}')
            connection.execute('UPDATE improvement_schema SET version=11 WHERE id=1')
        IM.ensure(self.store)
        self.assertEqual(IM._schema_version(self.store), IM.SCHEMA_VERSION)
        pattern = self.store.path.name + '.pre-improvement-m3-canaries.bak'
        backups = list(self.store.path.parent.glob(pattern))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as connection:
            backed_up = connection.execute('SELECT version FROM improvement_schema').fetchone()[0]
            self.assertEqual(backed_up, 11)
        no_second = AssertionError('no second backup')
        with unittest.mock.patch.object(self.store, '_backup_before', side_effect=no_second):
            IM.ensure(self.store)


class CanaryApiTests(CanaryBase):
    """Owner routes over the same service; writes need the browser session."""

    def client(self, denied=False):
        from fastapi import FastAPI
        from fastapi.responses import JSONResponse
        from fastapi.testclient import TestClient
        import improvement_activation_api as activation_api

        def refuse(request):
            return JSONResponse({'ok': False}, status_code=403)

        def allow(request):
            return None

        app = FastAPI()
        deps = activation_api.ActivationApiDeps(
            activations=lambda: self.activations,
            resolve_brain=lambda value: self.owner.brain_id,
            canaries=lambda: self.canaries,
            owner_session=refuse if denied else allow,
        )
        activation_api.register(app, deps)
        return TestClient(app)

    def apply_body(self, agent, allocation, key):
        return {
            'candidate_id': self.candidate['candidate_id'],
            'agent_slug': agent,
            'allocation_pct': allocation,
            'event_key': key,
        }

    def grant_body(self, agent, key):
        return {
            'target_id': self.candidate['target_id'],
            'agent_slug': agent,
            'allocation_pct': 10,
            'event_key': key,
        }

    def test_http_canary_apply_summary_verdict_and_grants(self):
        http = self.client()
        applied = http.post(
            '/improvement-activations', json=self.apply_body(ACCOUNTANT, 50, 'http-canary-apply')
        )
        running = applied.json()['activation']
        self.assertEqual(running['canary']['allocation_pct'], 50)
        canary_path = f"/improvement-canaries/{running['activation_id']}"
        conversation = self.sessions(running, 'canary')[0]
        self.read(conversation)
        summary = http.get(canary_path).json()['canary']
        self.assertEqual(summary['exposures'][0]['session_id'], conversation)
        self.assertFalse(summary['observation']['sufficient'])
        verdict_body = {
            'session_id': conversation,
            'message_id': 1,
            'verdict': 'pass',
            'event_key': 'http-canary-verdict',
        }
        recorded = http.post(canary_path + '/verdicts', json=verdict_body)
        self.assertEqual(recorded.json()['verdict']['arm'], 'canary')
        too_early = http.post(
            canary_path + '/promote',
            json={'expected_generation': 1, 'event_key': 'http-canary-promote'},
        )
        self.assertEqual(too_early.status_code, 403)
        everyone = http.post(
            '/improvement-activations', json=self.apply_body(SALES, 100, 'http-canary-bad')
        )
        self.assertEqual(everyone.status_code, 422)
        grant = http.post(
            '/improvement-auto-scopes', json=self.grant_body(SALES, 'http-grant')
        ).json()['grant']
        listed = http.get('/improvement-auto-scopes').json()['grants']
        self.assertEqual(listed[0]['grant_id'], grant['grant_id'])
        revoked = http.post(
            f"/improvement-auto-scopes/{grant['grant_id']}/revoke",
            json={'expected_generation': 1, 'event_key': 'http-grant-revoke'},
        )
        self.assertEqual(revoked.json()['grant']['status'], 'revoked')

    def test_http_canary_writes_need_browser_session(self):
        running = self.start()
        http = self.client(denied=True)
        promote = http.post(
            f"/improvement-canaries/{running['activation_id']}/promote",
            json={'expected_generation': 1, 'event_key': 'denied-promote'},
        )
        self.assertEqual(promote.status_code, 403)
        grant = http.post(
            '/improvement-auto-scopes', json=self.grant_body(ACCOUNTANT, 'denied-grant')
        )
        self.assertEqual(grant.status_code, 403)
        self.assertEqual(self.canaries.grants(self.owner), [])


class AfterReportHookTests(unittest.TestCase):
    def test_report_publication_calls_hook_and_survives_its_failure(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import improvement_experiment_api as experiment_api
        from improvement_experiment_service import ExperimentService

        service = object.__new__(ExperimentService)
        service.control = unittest.mock.AsyncMock(
            return_value={'report_id': REPORT_ID, 'complete': True}
        )
        hook_calls = []

        def failing_hook(principal, report_id):
            hook_calls.append((principal.brain_id, report_id))
            raise RuntimeError('canary store down')

        app = FastAPI()
        experiment_api.register(
            app,
            experiment_api.ExperimentApiDeps(
                read_store=lambda: None,
                resolve_brain=lambda value: 'brain-root',
                owner_session=lambda request: None,
                service=lambda: service,
                after_report=failing_hook,
            ),
        )
        body = {'comparison_id': 'cmp-1', 'expected_generation': 1, 'event_key': 'report-hook-key'}
        response = TestClient(app).post('/improvement-experiments/exp-1/report', json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['result']['report_id'], REPORT_ID)
        self.assertEqual(hook_calls, [('brain-root', REPORT_ID)])


if __name__ == '__main__':
    unittest.main()
