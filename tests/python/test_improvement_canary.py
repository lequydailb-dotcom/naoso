"""M3 canary rollout: per-session arms, owner verdicts, suspension after two failures, the
promotion gate and auto-scope grants.

The 7-day window is driven by a fake clock. That only checks the rule mechanically; it is not a
live canary. A real promotion takes real days and real verdicts from the owner.
"""

from _paths import ROOT, SERVER  # noqa: F401

import sqlite3
import unittest
import unittest.mock
from contextlib import closing

import improvement_canary as CN
import improvement_store as IM
import test_improvement_activation as base

DAY = 86400
CANDIDATE_ROW = 'SELECT * FROM improvement_skill_candidates WHERE id=?'


def owner_verdicts(prefix, arm, count):
    return [
        {'session_id': f'{prefix}{index}', 'message_id': 1, 'arm': arm, 'verdict': 'pass'}
        for index in range(count)
    ]


class PureCanaryTests(unittest.TestCase):
    def test_bucket_is_stable_and_allocation_bounds_the_arm(self):
        self.assertEqual(CN.bucket('salt', 's1'), CN.bucket('salt', 's1'))
        # A turn without a session id always stays on the control arm.
        self.assertEqual(CN.arm(10, 'salt', ''), 'control')
        sessions = [f'session-{index}' for index in range(2000)]
        in_canary = sum(CN.arm(10, 'salt', session) == 'canary' for session in sessions)
        share = in_canary / len(sessions)
        self.assertGreater(share, 0.06)
        self.assertLess(share, 0.14)
        for bad in (0, 100, 10.0, True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                CN.allocation(bad)

    def test_observation_needs_seven_days_and_label_canary_verdicts(self):
        canary_passes = owner_verdicts('s', 'canary', 10)

        def sufficient(verdicts, now):
            return CN.observation([], verdicts, started_at=0, now=now)['sufficient']

        self.assertFalse(sufficient(canary_passes, 6.9 * DAY))
        self.assertFalse(sufficient(canary_passes[:9], 30 * DAY))
        self.assertTrue(sufficient(canary_passes, 7 * DAY))
        # Verdicts on the control arm never count toward promotion.
        self.assertFalse(sufficient(owner_verdicts('c', 'control', 20), 30 * DAY))

    def test_pilot_conclusion_is_honest(self):
        def conclusion(summary, kind):
            return CN.pilot_conclusion(summary, kind)['conclusion']

        final = {
            'mechanical_verdict': 'eligible',
            'complete': True,
            'pilot': {'numeric_gate': True},
            'outcomes': {'qualification': {'win': 6, 'loss': 0, 'tie': 14, 'unknown': 0}},
            'statistics': {'p_value': 0.015625},
        }
        self.assertEqual(conclusion(final, 'final'), 'improved_in_scope')
        # Wins on tuning cases alone are not evidence of improvement.
        tuning_win = {
            **final,
            'outcomes': {'tuning': {'win': 3, 'loss': 0, 'tie': 3, 'unknown': 0}},
        }
        self.assertEqual(conclusion(tuning_win, 'tuning'), 'insufficient_evidence')
        all_ties = {
            'mechanical_verdict': 'inconclusive',
            'complete': True,
            'outcomes': {'tuning': {'win': 0, 'loss': 0, 'tie': 6, 'unknown': 0}},
        }
        self.assertEqual(conclusion(all_ties, 'tuning'), 'equivalent')
        rejected = {**all_ties, 'mechanical_verdict': 'rejected'}
        self.assertEqual(conclusion(rejected, 'tuning'), 'worse')
        self.assertEqual(CN.wilson(5, 5)[1], 1.0)
        self.assertIsNone(CN.wilson(0, 0))


class CanaryBase(base.ActivationBase):
    def setUp(self):
        super().setUp()
        self.now = [1_000_000.0]
        self.activations.clock = lambda: self.now[0]
        self.canaries = CN.Canaries(self.activations, clock=lambda: self.now[0])

    def start(self, allocation=50, key='canary-start'):
        return self.activations.apply(
            self.owner,
            self.candidate['candidate_id'],
            'ke-toan',
            event_key=key,
            allocation_pct=allocation,
        )

    def salt(self, activation_id):
        with closing(sqlite3.connect(self.store.path)) as connection:
            return connection.execute(
                'SELECT salt FROM improvement_canaries WHERE activation_id=?', (activation_id,)
            ).fetchone()[0]

    def sessions(self, activation, wanted, count=1):
        """The first `count` session ids that the canary's salt puts in arm `wanted`."""
        salt = self.salt(activation['activation_id'])
        allocation = activation['canary']['allocation_pct']
        found = []
        for index in range(10_000):
            session = f'conv-{index}'
            if CN.arm(allocation, salt, session) != wanted:
                continue
            found.append(session)
            if len(found) == count:
                return found
        raise AssertionError('no session in arm')

    def turn(self, session, message, agent='ke-toan'):
        return base.bound_turn(
            'dashboard',
            la_chu=True,
            session_id=session,
            message_id=message,
            agent=base.agent_ref(agent),
        )

    def read(self, session, message=1, agent='ke-toan'):
        with self.turn(session, message, agent):
            return base.IA.effective_skill_asset(self.root, self.slug).content

    def exposures(self):
        with closing(sqlite3.connect(self.store.path)) as connection:
            return connection.execute(
                'SELECT session_id,message_id,arm FROM improvement_canary_exposures '
                'ORDER BY session_id,message_id'
            ).fetchall()


class CanaryTests(CanaryBase):
    def verdict(self, activation, session, verdict, message=1, key=None):
        return self.canaries.verdict(
            self.owner,
            activation['activation_id'],
            session,
            message,
            verdict,
            event_key=key or f'verdict-{session}-{message}-{verdict}',
        )

    def promote(self, activation, generation, key):
        return self.canaries.promote(
            self.owner, activation['activation_id'], expected_generation=generation, event_key=key
        )

    def revert(self, activation, key):
        self.activations.revert(
            self.owner, activation['activation_id'], expected_generation=1, event_key=key
        )

    def pass_ten_canary_sessions(self, activation):
        sessions = self.sessions(activation, 'canary', 10)
        for session in sessions:
            self.read(session)
            self.verdict(activation, session, 'pass')
        return sessions

    def candidate_row(self):
        with closing(self.store._conn()) as connection:
            return connection.execute(CANDIDATE_ROW, (self.candidate['candidate_id'],)).fetchone()

    def test_session_arm_is_pinned_and_both_arms_are_recorded_once(self):
        activation = self.start()
        self.assertEqual(activation['canary']['state'], 'canary')
        canary = self.sessions(activation, 'canary')[0]
        control = self.sessions(activation, 'control')[0]
        for _ in range(3):
            self.assertEqual(self.read(canary), self.overlay())
            self.assertEqual(self.read(control), self.canonical)
        self.assertEqual(
            sorted(self.exposures()), sorted([(canary, 1, 'canary'), (control, 1, 'control')])
        )
        self.read(canary, message=2)
        self.assertEqual(len(self.exposures()), 3)
        # A different assistant is never enrolled in this canary.
        self.assertEqual(self.read(canary, agent='ban-hang'), self.canonical)
        self.assertEqual(len(self.exposures()), 3)

    def test_verdict_requires_an_exposure_and_is_recorded_once(self):
        activation = self.start()
        session = self.sessions(activation, 'canary')[0]
        with self.assertRaises(PermissionError):
            self.verdict(activation, session, 'pass')
        self.read(session)
        first = self.verdict(activation, session, 'pass')
        self.assertEqual(first['arm'], 'canary')
        self.assertEqual(self.verdict(activation, session, 'pass'), first)
        with self.assertRaisesRegex(IM.ConflictError, 'recorded'):
            self.verdict(activation, session, 'fail', key='second-verdict')

    def test_two_failing_canary_sessions_suspend_and_control_failures_do_not(self):
        activation = self.start()
        canary = self.sessions(activation, 'canary', 2)
        for session in self.sessions(activation, 'control', 3):
            self.read(session)
            self.assertFalse(self.verdict(activation, session, 'fail')['suspended'])
        self.read(canary[0])
        self.assertFalse(self.verdict(activation, canary[0], 'fail')['suspended'])
        self.read(canary[1])
        self.assertTrue(self.verdict(activation, canary[1], 'fail')['suspended'])
        record = self.activations.list(self.owner)[0]
        self.assertEqual((record['state'], record['reason']), ('suspended', 'canary_regression'))
        self.assertEqual(record['canary']['state'], 'ended')
        self.assertEqual(self.read(canary[0], message=9), self.canonical)

    def test_promotion_needs_the_full_window_then_serves_everyone(self):
        activation = self.start()
        self.pass_ten_canary_sessions(activation)
        control = self.sessions(activation, 'control')[0]
        generation = self.canaries.summary(self.owner, activation['activation_id'])['generation']
        with self.assertRaisesRegex(PermissionError, 'insufficient'):
            self.promote(activation, generation, 'promote-early')
        self.now[0] += 7 * DAY
        with self.assertRaisesRegex(IM.ConflictError, 'stale'):
            self.promote(activation, generation + 5, 'promote-stale')
        promoted = self.promote(activation, generation, 'promote-after-window')
        self.assertEqual(promoted['state'], 'promoted')
        # Once promoted, a control session gets the improved copy as well.
        self.assertEqual(self.read(control, message=5), self.overlay())

    def test_promotion_refuses_after_the_owner_edited_the_skill(self):
        activation = self.start()
        self.pass_ten_canary_sessions(activation)
        self.now[0] += 8 * DAY
        self.skill.write_bytes(self.canonical + b'\nOwner edit during canary.\n')
        with self.assertRaises(IM.ConflictError):
            self.promote(activation, 1, 'promote-drift')

    def test_unjudgeable_turns_fail_closed_to_control(self):
        activation = self.start()
        canary = self.sessions(activation, 'canary')[0]
        # Steer follow-ups carry no message id.
        self.assertEqual(self.read(canary, message=0), self.canonical)
        self.assertEqual(self.read('', message=3), self.canonical)
        with self.turn(canary, 4), base.IA.cli_transport():
            served = base.IA.effective_skill_asset(self.root, self.slug).content
            self.assertEqual(served, self.canonical)
        self.assertEqual(self.exposures(), [])

    def test_exposure_rides_the_callers_open_transaction(self):
        import time as clock

        activation = self.start()
        canary = self.sessions(activation, 'canary')[0]
        with self.turn(canary, 7):
            started = clock.monotonic()
            # Recording the exposure must reuse this connection rather than wait for the lock.
            with self.store._Tx(self.store) as connection:
                asset = base.IA.effective_skill_asset(self.root, self.slug, connection=connection)
            self.assertLess(clock.monotonic() - started, 2.0)
        self.assertEqual(asset.content, self.overlay())
        self.assertEqual(self.exposures(), [(canary, 7, 'canary')])

    def test_lost_exposure_never_serves_the_candidate(self):
        activation = self.start()
        canary = self.sessions(activation, 'canary')[0]
        # Another writer holds the database, so the exposure cannot be stored.
        blocker = sqlite3.connect(self.store.path, timeout=5)
        try:
            blocker.execute('BEGIN IMMEDIATE')
            self.assertEqual(self.read(canary, message=8), self.canonical)
        finally:
            blocker.rollback()
            blocker.close()
        self.assertEqual(self.exposures(), [])

    def test_verdicts_only_while_the_canary_runs(self):
        activation = self.start()
        session = self.sessions(activation, 'canary')[0]
        self.read(session)
        self.revert(activation, 'revert-before-verdict')
        with self.assertRaisesRegex(IM.ConflictError, 'not_running'):
            self.verdict(activation, session, 'pass')

    def test_promotion_rechecks_the_skill_inside_the_transaction(self):
        activation = self.start()
        self.pass_ten_canary_sessions(activation)
        self.now[0] += 8 * DAY
        real_read = base.SR.read_skill_asset
        reads = []

        def read_then_edit_once(*args, **kwargs):
            asset = real_read(*args, **kwargs)
            reads.append(1)
            if len(reads) == 1:
                self.skill.write_bytes(
                    self.canonical + b'\nEdited between the read and the transaction.\n'
                )
            return asset

        with (
            unittest.mock.patch.object(
                base.SR, 'read_skill_asset', side_effect=read_then_edit_once
            ),
            self.assertRaisesRegex(IM.ConflictError, 'basis_changed'),
        ):
            self.promote(activation, 1, 'promote-race')

    def test_grant_opens_nothing_when_the_assistant_identity_changed(self):
        self.canaries.grant(
            self.owner, self.candidate['target_id'], 'ke-toan', 10, event_key='grant-identity'
        )
        candidate = self.candidate_row()
        # The assistant was deleted and recreated under the same slug.
        self.activations.agent_key = lambda brain, slug: (
            'agent-recreated-2' if slug == 'ke-toan' else ''
        )
        opened = self.canaries.open_granted(self.owner, candidate)
        self.assertEqual(opened[0]['skipped'], 'auto_scope_identity_changed')
        self.assertEqual(self.activations.list(self.owner), [])

    def test_revert_ends_the_canary(self):
        activation = self.start()
        self.revert(activation, 'revert-canary')
        summary = self.canaries.summary(self.owner, activation['activation_id'])
        self.assertEqual(summary['state'], 'ended')

    def test_grants_open_canaries_only_for_qualified_candidates(self):
        target = self.candidate['target_id']
        grant = self.canaries.grant(self.owner, target, 'ke-toan', 10, event_key='grant-auto')
        with self.assertRaisesRegex(IM.ConflictError, 'exists'):
            self.canaries.grant(self.owner, target, 'ke-toan', 20, event_key='grant-again')
        candidate = self.candidate_row()
        self.assertEqual(self.canaries.auto_apply_for_report(self.owner, 'icr_' + '0' * 32), [])
        opened = self.canaries.open_granted(self.owner, candidate)
        self.assertEqual(opened[0]['canary']['allocation_pct'], 10)
        # Opening again replays the same event key instead of starting a second canary.
        self.assertEqual(self.canaries.open_granted(self.owner, candidate)[0]['state'], 'active')
        self.canaries.revoke_grant(
            self.owner, grant['grant_id'], expected_generation=1, event_key='revoke-auto'
        )
        self.assertEqual(self.canaries.open_granted(self.owner, candidate), [])
        # Revoking the grant leaves the canary it already opened running (spec 18.2).
        self.assertEqual(self.activations.list(self.owner)[0]['state'], 'active')

    def test_schema_twelve_from_eleven_adds_tables_once(self):
        import improvement_canary_schema as TEXT

        def canary_kind(name):
            if name in base.CANARY_TABLES:
                return 'TABLE'
            return 'INDEX' if name.endswith('_live') else 'TRIGGER'

        # Roll the store back to schema 11: drop later tables, then every canary object.
        IM.ensure(self.store)
        with self.store._Tx(self.store) as connection:
            for table in base.LATER_TABLES:
                connection.execute(f'DROP TABLE IF EXISTS {table}')
            for name in reversed(TEXT._NAMES):
                connection.execute(f'DROP {canary_kind(name)} IF EXISTS {name}')
            connection.execute('UPDATE improvement_schema SET version=11 WHERE id=1')
        IM.ensure(self.store)
        self.assertEqual(IM._schema_version(self.store), IM.SCHEMA_VERSION)
        backup_name = self.store.path.name + '.pre-improvement-m3-canaries.bak'
        backups = list(self.store.path.parent.glob(backup_name))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as backup:
            version = backup.execute('SELECT version FROM improvement_schema').fetchone()[0]
            self.assertEqual(version, 11)
        with unittest.mock.patch.object(
            self.store, '_backup_before', side_effect=AssertionError('no second backup')
        ):
            IM.ensure(self.store)


class CanaryApiTests(CanaryBase):
    """Owner routes over the same service; anything that writes needs the browser session."""

    def client(self, denied=False):
        from fastapi import FastAPI
        from fastapi.responses import JSONResponse
        from fastapi.testclient import TestClient
        import improvement_activation_api as API

        def refuse(request):
            return JSONResponse({'ok': False}, status_code=403)

        def accept(request):
            return None

        app = FastAPI()
        API.register(
            app,
            API.ActivationApiDeps(
                activations=lambda: self.activations,
                resolve_brain=lambda value: self.owner.brain_id,
                canaries=lambda: self.canaries,
                owner_session=refuse if denied else accept,
            ),
        )
        return TestClient(app)

    def apply_body(self, agent_slug, allocation, event_key):
        return {
            'candidate_id': self.candidate['candidate_id'],
            'agent_slug': agent_slug,
            'allocation_pct': allocation,
            'event_key': event_key,
        }

    def grant_body(self, agent_slug, event_key):
        return {
            'target_id': self.candidate['target_id'],
            'agent_slug': agent_slug,
            'allocation_pct': 10,
            'event_key': event_key,
        }

    def test_http_canary_apply_summary_verdict_and_grants(self):
        client = self.client()
        applied = client.post(
            '/improvement-activations', json=self.apply_body('ke-toan', 50, 'http-canary-apply')
        ).json()['activation']
        self.assertEqual(applied['canary']['allocation_pct'], 50)
        canary_url = f'/improvement-canaries/{applied["activation_id"]}'
        session = self.sessions(applied, 'canary')[0]
        self.read(session)
        summary = client.get(canary_url).json()['canary']
        self.assertEqual(summary['exposures'][0]['session_id'], session)
        self.assertFalse(summary['observation']['sufficient'])
        verdict = client.post(
            canary_url + '/verdicts',
            json={
                'session_id': session,
                'message_id': 1,
                'verdict': 'pass',
                'event_key': 'http-canary-verdict',
            },
        )
        self.assertEqual(verdict.json()['verdict']['arm'], 'canary')
        early = client.post(
            canary_url + '/promote',
            json={'expected_generation': 1, 'event_key': 'http-canary-promote'},
        )
        self.assertEqual(early.status_code, 403)
        # 100 percent is not a canary.
        too_wide = client.post(
            '/improvement-activations', json=self.apply_body('ban-hang', 100, 'http-canary-bad')
        )
        self.assertEqual(too_wide.status_code, 422)
        grant = client.post(
            '/improvement-auto-scopes', json=self.grant_body('ban-hang', 'http-grant')
        ).json()['grant']
        listed = client.get('/improvement-auto-scopes').json()['grants']
        self.assertEqual(listed[0]['grant_id'], grant['grant_id'])
        revoked = client.post(
            f'/improvement-auto-scopes/{grant["grant_id"]}/revoke',
            json={'expected_generation': 1, 'event_key': 'http-grant-revoke'},
        )
        self.assertEqual(revoked.json()['grant']['status'], 'revoked')

    def test_http_canary_writes_need_browser_session(self):
        applied = self.start()
        client = self.client(denied=True)
        promote = client.post(
            f'/improvement-canaries/{applied["activation_id"]}/promote',
            json={'expected_generation': 1, 'event_key': 'denied-promote'},
        )
        self.assertEqual(promote.status_code, 403)
        grant = client.post(
            '/improvement-auto-scopes', json=self.grant_body('ke-toan', 'denied-grant')
        )
        self.assertEqual(grant.status_code, 403)
        self.assertEqual(self.canaries.grants(self.owner), [])


class AfterReportHookTests(unittest.TestCase):
    def test_report_publication_calls_hook_and_survives_its_failure(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import improvement_experiment_api as API
        from improvement_experiment_service import ExperimentService

        report_id = 'icr_' + '1' * 32
        service = object.__new__(ExperimentService)
        service.control = unittest.mock.AsyncMock(
            return_value={'report_id': report_id, 'complete': True}
        )
        hook_calls = []

        def failing_hook(principal, published_id):
            hook_calls.append((principal.brain_id, published_id))
            raise RuntimeError('canary store down')

        app = FastAPI()
        API.register(
            app,
            API.ExperimentApiDeps(
                read_store=lambda: None,
                resolve_brain=lambda value: 'brain-root',
                owner_session=lambda request: None,
                service=lambda: service,
                after_report=failing_hook,
            ),
        )
        reply = TestClient(app).post(
            '/improvement-experiments/exp-1/report',
            json={
                'comparison_id': 'cmp-1',
                'expected_generation': 1,
                'event_key': 'report-hook-key',
            },
        )
        # The hook failing must not undo or hide the published report.
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(reply.json()['result']['report_id'], report_id)
        self.assertEqual(hook_calls, [('brain-root', report_id)])


if __name__ == '__main__':
    unittest.main()
