"""Acceptance contracts on Team jobs, run against real throwaway stores and a fake engine.

Once a team switches Quality on, every job it submits is bound to an acceptance contract. The
cases below follow that contract from its snapshot through the checks to the owner's verdict,
and kill the process at every commit point of each verdict path to prove that recovery never
posts a message twice, never opens a second repair step and never calls an engine.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import os
import tempfile
import sqlite3
from contextlib import closing
import unittest
from unittest.mock import patch
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='quality-state-')
import sessions
import task_store
import team_runner
import team_store
import team_acceptance

FAKE_DELIVERABLE = 'Actual stored deliverable'
MAKER = 'ag_maker'


def owner_confirm(label=None, **extra):
    """An "owner confirms the result message" criterion, with an optional label."""
    criterion = {'kind': 'owner_confirm', 'target': 'message'}
    if label is not None:
        criterion['label'] = label
    criterion.update(extra)
    return criterion


def interrupting(original, message, after=False, status_filter=None):
    """Replacement for `original` that raises RuntimeError(message) to fake a dying process.

    `after=True` lets the real call commit first. With `status_filter`, only calls whose
    `status` keyword equals it are interrupted; any other call goes through untouched.
    """

    def stand_in(*args, **kwargs):
        if status_filter and kwargs.get('status') != status_filter:
            return original(*args, **kwargs)
        if after:
            original(*args, **kwargs)
        raise RuntimeError(message)

    return stand_in


class QualityContracts(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.work_dir = Path(self.scratch.name)
        self.brain = self.work_dir / 'brain'
        self.brain.mkdir()
        self.chat_store = sessions.SessionStore(db_path=self.work_dir / 'sessions.db')
        self.addCleanup(lambda: self.chat_store._conn.close())
        self.kanban = task_store.TaskStore(self.work_dir / 'tasks.db')
        self.addCleanup(self.kanban.close)
        self.team_db = team_store.TeamStore(self.work_dir / 'team.db')
        self.engine_requests = []
        self.owner_pings = []

        def fake_engine_for(team, key, role):
            async def run_fake_engine(request):
                self.engine_requests.append(request)
                return {'text': FAKE_DELIVERABLE, 'tokens_in': 1, 'tokens_out': 1}

            return 'fake', 'fake', run_fake_engine

        self.runner = self.make_runner(
            fake_engine_for,
            lambda brain, key: {'slug': 'maker', 'name': 'Maker', 'system': ''},
            lambda *args: self.owner_pings.append(args),
        )
        self.team_id = team_store.new_team_id()
        self.chat_id = self.chat_store.create_session(
            brain=str(self.brain), channel='team:' + self.team_id
        )
        self.team_db.create_team(str(self.brain), 'Quality', '', self.chat_id, team_id=self.team_id)
        self.team_db.add_member(self.team_id, MAKER, 'maker')
        self.team_db.set_leader(self.team_id, MAKER)
        self.team_db.set_work_mode(self.team_id, 'full')
        self.team = self.team_db.get(self.team_id)

    # Shared steps

    def switch_quality_on(self, migration='observe'):
        return self.runner.quality.set_policy(
            self.team_id, {'enabled': True, 'limit_migration': migration}
        )

    def save_template(self, criteria, expected_version=0, **extra):
        return self.runner.quality.set_template(
            self.team_id, {'expected_version': expected_version, 'criteria': criteria, **extra}
        )

    def submit_job(self, key='one'):
        submitted = self.runner.submit(
            self.team_id, 'Prepare result', as_job=True, mentions=[MAKER], client_msg_id=key
        )
        return submitted['task_id']

    def enqueue_direct(self, title, source_ref, **kwargs):
        """Put a team task in the Kanban store directly, the way callers other than submit do."""
        job_id, _ = self.kanban.enqueue_team(
            str(self.brain), self.team_id, title, title, source_ref=source_ref, **kwargs
        )
        return job_id

    def run_until_idle(self):
        async def drain():
            for _ in range(5):
                await self.runner.dispatch_once()
                await self.runner.wait_background()

        asyncio.run(drain())

    def run_one_job(self):
        """Quality on, one job submitted and run to rest; gives back (task id, review view)."""
        self.switch_quality_on()
        job_id = self.submit_job()
        self.run_until_idle()
        return job_id, self.review_of(job_id)

    def task_status(self, job_id):
        return self.kanban.get_task(job_id)['status']

    def stop_kind(self, job_id):
        return self.kanban.get_task(job_id)['block_kind']

    def contract_of(self, job_id):
        return self.runner.acceptance.get(job_id)

    def review_of(self, task):
        return self.runner.acceptance_view(self.team, task)

    def owner_decides(self, task, review, key='decision-one', decision='accept'):
        return self.runner.decide_acceptance(
            self.team_id,
            task,
            decision,
            note='Please improve' if decision == 'reject' else '',
            revision=review['revision'],
            round_=review['rounds'],
            contract_version=review['contract_version'],
            output_manifest_hash=review['output_manifest_hash'],
            decision_key=key,
        )

    def edit_stored_message(self, message_id, text):
        """Change a saved chat message directly in SQLite, without the runner knowing."""
        with self.chat_store._lock:
            self.chat_store._conn.execute(
                'UPDATE messages SET content=? WHERE id=?', (text, message_id)
            )
            self.chat_store._conn.commit()

    def enter_checking(self, job_id, task, message_id=None):
        """Move a claimed job into acceptance_checking and return its contract.

        Given a result message, the contract is updated before the task is blocked, which is
        the order a finished maker turn follows. Without one, the task is blocked first.
        """
        acceptance = self.runner.acceptance
        if message_id is None:
            self.kanban.team_block(job_id, 'acceptance_checking', 'Checking')
            acceptance.set_state(job_id, status='checking', revision=task['team_rev'])
        else:
            acceptance.set_state(
                job_id, status='checking', revision=task['team_rev'], result_msg_id=message_id
            )
            self.kanban.team_block(job_id, 'acceptance_checking', 'Checking')
        return self.contract_of(job_id)

    @staticmethod
    def apply_snapshot(task, contract, message_id=None):
        """What _apply_checks compares with the live state before it trusts any result."""
        return {
            'rev': task['team_rev'],
            'criteria': contract['criteria'],
            'msg_id': message_id,
            'contract_version': contract['contract_version'],
            'source_snapshot_hash': contract['source_snapshot_hash'],
        }

    def post_result_message(self, job_id, text):
        message_id, _ = self.chat_store.append_team_message(
            self.chat_id,
            'assistant',
            text,
            author_kind='agent',
            author_ref=MAKER,
            task_id=job_id,
        )
        return message_id

    def restart_runner(self):
        """A brand new runner over the same stores, as after a restart, then its recovery pass."""
        previous = self.runner
        self.runner = self.make_runner(
            previous.engine_for, previous.agent_info, previous._notify_fn
        )
        return self.runner.recover()

    def make_runner(self, engine_for, agent_info, notify):
        return team_runner.TeamRunner(
            teams=self.team_db,
            tasks=self.kanban,
            sessions=self.chat_store,
            engine_for=engine_for,
            agent_info=agent_info,
            notify=notify,
        )

    def job_cards(self, job_id, kind):
        page = self.chat_store.get_team_messages_page(self.chat_id, limit=300)['messages']
        return [
            m
            for m in page
            if m.get('task_id') == job_id and (m.get('meta') or {}).get('kind') == kind
        ]

    def decided_cards(self, job_id):
        return self.job_cards(job_id, 'acceptance_decided')

    # Turning the feature on, and how a contract is born

    def test_feature_off_is_legacy(self):
        self.assertFalse(self.runner.quality.policy(self.team_id)['enabled'])
        job_id = self.submit_job()
        self.run_until_idle()
        self.assertEqual('done', self.task_status(job_id))
        self.assertIsNone(self.review_of(job_id))

    def test_enabled_submit_is_ready_with_message_fallback(self):
        self.switch_quality_on()
        job_id = self.submit_job()
        contract = self.contract_of(job_id)
        self.assertEqual('message', contract['criteria'][0]['target'])
        self.assertTrue(self.kanban.get_task(job_id)['acceptance_ready'])
        self.assertEqual('fallback', contract['origin'])
        self.run_until_idle()
        self.assertEqual('acceptance_review', self.stop_kind(job_id))
        review = self.review_of(job_id)
        self.assertFalse(review['completion_valid'])
        self.assertTrue(self.owner_decides(job_id, review)['ok'])
        self.assertTrue(self.review_of(job_id)['completion_valid'])

    def test_raw_enqueue_repairs_before_claim_and_disabled_retains_contract(self):
        self.switch_quality_on()
        job_id = self.enqueue_direct('Raw', 'raw:1', assignee_key=MAKER)
        claimed = self.kanban.claim_team_next(self.team_id, self.runner.worker_id)
        self.assertEqual(job_id, claimed['id'])
        self.assertTrue(self.contract_of(job_id))
        # Turning Quality off once the contract exists must not let this job slip past review.
        self.runner.quality.set_policy(self.team_id, {'enabled': False})
        self.runner.start_job_steps(job_id)

        async def run_claimed_job():
            await self.runner.run_job(job_id)
            await self.runner.wait_background()

        asyncio.run(run_claimed_job())
        self.assertEqual('acceptance_review', self.stop_kind(job_id))

    def test_template_snapshot_and_compare_and_swap(self):
        self.switch_quality_on()
        template = self.save_template([owner_confirm('Original')])
        job_id = self.submit_job()
        self.save_template([owner_confirm('Changed')], expected_version=template['version'])
        # The job holds on to the template as it was when the job was made.
        self.assertEqual('Original', self.contract_of(job_id)['criteria'][0]['label'])
        self.assertEqual(template['version'], self.contract_of(job_id)['template_version'])
        # An out of date expected_version is turned down.
        with self.assertRaises(ValueError):
            self.save_template([{'kind': 'owner_confirm'}])

    def test_decision_replay_and_changed_message(self):
        job_id, review = self.run_one_job()
        first = self.owner_decides(job_id, review)
        self.assertTrue(first['ok'])
        self.assertEqual(first, self.owner_decides(job_id, review))
        self.assertFalse(self.owner_decides(job_id, review, key='other-tab')['ok'])
        self.edit_stored_message(
            self.contract_of(job_id)['result_msg_id'], 'Changed after acceptance'
        )
        self.assertFalse(self.review_of(job_id)['completion_valid'])
        self.assertEqual('done', self.task_status(job_id))

    def test_policy_requires_migration_and_valid_reference(self):
        with self.assertRaises(ValueError):
            self.runner.quality.set_policy(self.team_id, {'enabled': True})
        for bad_reference in [float('nan'), float('inf'), -1, True, '3', 10**1000]:
            with self.assertRaises(ValueError):
                self.runner.quality.set_policy(self.team_id, {'reference_usd': bad_reference})

    # Limits, and how they migrate when Quality is switched on

    def test_observe_only_is_assigned_task_scoped(self):
        self.team_db.set_caps(self.team_id, {'task_turns': 0})
        self.switch_quality_on()
        job_id = self.submit_job()
        self.run_until_idle()
        self.assertEqual('acceptance_review', self.stop_kind(job_id))
        caps = self.runner._caps(self.team_db.get(self.team_id))
        self.assertEqual(0, caps['task_turns'])
        # There is no daily reply limit for any team since 17/11/2026 (team_store.FIXED_CAPS).
        self.assertIsNone(self.runner._caps(self.team_db.get(self.team_id))['daily_turns'])

    def test_owner_cap_set_after_migration_remains_binding(self):
        self.switch_quality_on()
        self.team_db.set_caps(self.team_id, {'task_turns': 0})
        job_id = self.submit_job()
        self.run_until_idle()
        self.assertEqual('cap_reached', self.stop_kind(job_id))
        self.assertFalse(self.engine_requests)

    def test_retain_and_autonomous_jobs_do_not_bypass_limits(self):
        self.team_db.set_caps(self.team_id, {'task_turns': 0})
        self.switch_quality_on('retain')
        job_id = self.submit_job()
        self.run_until_idle()
        self.assertEqual('cap_reached', self.stop_kind(job_id))
        self.runner.cancel_job(job_id)
        self.switch_quality_on('observe')
        autonomous = self.enqueue_direct(
            'Autonomous', 'mandate:one', created_by='mandate', assignee_key=MAKER
        )
        self.run_until_idle()
        self.assertEqual('cap_reached', self.stop_kind(autonomous))
        self.assertFalse(self.engine_requests)

    def test_legacy_leader_source_is_not_an_owner_obligation(self):
        self.team_db.set_caps(self.team_id, {'task_turns': 0})
        self.switch_quality_on()
        job_id = self.enqueue_direct(
            'Leader job', 'leader:existing-host-source', assignee_key=MAKER
        )
        self.run_until_idle()
        self.assertEqual('cap_reached', self.stop_kind(job_id))
        self.assertFalse(self.engine_requests)

    # Output files and the sources pinned with the contract

    def test_same_metadata_file_change_invalidates_accepted_result(self):
        self.switch_quality_on()
        product_file = self.brain / 'report.txt'
        self.save_template([{'kind': 'owner_confirm', 'path': 'report.txt'}])
        job_id = self.submit_job()
        product_file.write_text('first', encoding='utf-8')
        self.run_until_idle()
        review = self.review_of(job_id)
        product_file.write_text('other', encoding='utf-8')
        self.assertEqual('product_changed', self.owner_decides(job_id, review)['error'])
        product_file.write_text('first', encoding='utf-8')
        self.assertTrue(self.owner_decides(job_id, review)['ok'])
        # Equal size and the old mtime put back: only the content hash notices the edit.
        accepted_stat = product_file.stat()
        product_file.write_text('other', encoding='utf-8')
        os.utime(product_file, ns=(accepted_stat.st_atime_ns, accepted_stat.st_mtime_ns))
        self.assertFalse(self.review_of(job_id)['completion_valid'])

    def test_crash_before_contract_write_blocks_then_repairs_raw_claim(self):
        self.switch_quality_on()
        self.kanban.quality_prepare_task = None
        job_id = self.enqueue_direct('Raw', 'crash:1')
        # Without the quality hook nothing can be claimed; with it back, the task is repaired and claimed.
        self.kanban.quality_prepare = None
        self.assertIsNone(self.kanban.claim_team_next(self.team_id, 'before-recovery'))
        self.kanban.quality_prepare = self.runner._prepare_quality_queue
        self.assertEqual(job_id, self.kanban.claim_team_next(self.team_id, 'after-recovery')['id'])

    def test_raw_enqueue_snapshots_template_before_owner_edits_it(self):
        self.switch_quality_on()
        self.save_template([owner_confirm('At creation')])
        job_id = self.enqueue_direct('Raw', 'template:raw')
        self.assertIsNotNone(self.contract_of(job_id))
        self.save_template([owner_confirm('Edited later')], expected_version=1)
        self.run_until_idle()
        self.assertEqual('At creation', self.contract_of(job_id)['criteria'][0]['label'])

    def test_approval_blocked_raw_enqueue_still_has_contract(self):
        self.switch_quality_on()
        job_id = self.enqueue_direct('Raw', 'approval:raw', blocked_kind='waiting_user')
        self.assertIsNotNone(self.contract_of(job_id))
        self.assertTrue(self.kanban.get_task(job_id)['acceptance_ready'])

    def test_template_pins_checker_and_fixture_at_contract_creation(self):
        self.switch_quality_on()
        (self.brain / 'checker.py').write_text('print("first")', encoding='utf-8')
        fixture = self.brain / 'fixture.json'
        fixture.write_text('{"value":1}', encoding='utf-8')
        self.runner.check_command = lambda cmd, root: {'ran': True, 'exit': 0}
        self.save_template(
            [{'kind': 'command_ok', 'command': 'python checker.py'}],
            source_refs=[{'path': 'fixture.json'}],
        )
        job_id = self.submit_job()
        self.assertTrue(self.contract_of(job_id)['source_refs'][0].get('sha256'))
        fixture.write_text('{"value":2}', encoding='utf-8')
        self.run_until_idle()
        self.assertEqual('acceptance_review', self.stop_kind(job_id))

    def test_changed_checker_is_unknown_without_executing_replacement(self):
        self.switch_quality_on()
        checker = self.brain / 'checker.py'
        checker.write_text('print("trusted")', encoding='utf-8')
        self.save_template([{'kind': 'command_ok', 'command': 'python checker.py'}])
        job_id = self.submit_job()
        checker.write_text('print("tampered")', encoding='utf-8')
        executed = []
        self.runner.check_command = lambda cmd, root: executed.append(cmd) or {
            'ran': True,
            'exit': 0,
        }
        self.run_until_idle()
        self.assertFalse(executed)
        self.assertEqual('acceptance_review', self.stop_kind(job_id))
        self.assertEqual('unknown', self.runner.acceptance.history(job_id)[-1]['verdict'])

    # Check results are applied only against a matching snapshot

    def test_owner_can_amend_contract_during_check_without_applying_old_result(self):
        self.switch_quality_on()
        job_id = self.submit_job()
        task = self.kanban.claim_team_next(self.team_id, self.runner.worker_id)
        contract = self.enter_checking(job_id, task)
        snapshot = self.apply_snapshot(task, contract)
        amended = self.runner.set_acceptance(self.team_id, job_id, [owner_confirm('Amended')])
        self.assertGreater(amended['contract_version'], contract['contract_version'])
        stale_results = [(contract['criteria'][0], 'pass', {})]
        self.assertIsNone(self.runner._apply_checks(self.team_id, job_id, snapshot, stale_results))
        self.assertNotEqual('done', self.task_status(job_id))

    def test_objective_failure_cannot_be_overridden_with_confirmation(self):
        self.switch_quality_on()
        self.save_template(
            [{'kind': 'file_exists', 'path': 'missing.txt'}, owner_confirm()],
            fix_rounds=0,
        )
        job_id = self.submit_job()
        self.run_until_idle()
        self.assertEqual(
            'objective_failed', self.owner_decides(job_id, self.review_of(job_id))['error']
        )

    def test_no_pass_if_checked_product_changes_before_apply(self):
        self.switch_quality_on()
        job_id = self.submit_job()
        task = self.kanban.claim_team_next(self.team_id, self.runner.worker_id)
        product_file = self.brain / 'product.txt'
        product_file.write_text('old', encoding='utf-8')
        self.runner.set_acceptance(
            self.team_id, job_id, [{'kind': 'file_exists', 'path': 'product.txt'}]
        )
        contract = self.enter_checking(job_id, task)
        results = team_acceptance.run_checks(contract, self.brain)
        product_file.write_text('new', encoding='utf-8')
        snapshot = self.apply_snapshot(task, contract)
        self.runner._apply_checks(self.team_id, job_id, snapshot, results)
        self.assertNotEqual('done', self.task_status(job_id))

    def test_round_evidence_includes_contract_and_manifest_snapshot(self):
        job_id, review = self.run_one_job()
        latest_round = self.runner.acceptance.history(job_id)[-1]
        for field in ('contract_version', 'output_manifest_hash', 'source_snapshot_hash'):
            self.assertEqual(review[field], latest_round[field])

    def test_quality_decision_requires_full_snapshot_and_rejects_reused_key(self):
        job_id, review = self.run_one_job()
        partial = self.runner.decide_acceptance(
            self.team_id,
            job_id,
            'accept',
            contract_version=review['contract_version'],
            output_manifest_hash=review['output_manifest_hash'],
            decision_key='incomplete',
        )
        self.assertEqual('snapshot_required', partial['error'])
        self.assertTrue(self.owner_decides(job_id, review)['ok'])
        reused_key = self.owner_decides(job_id, review, decision='reject')
        self.assertEqual('decision_key_conflict', reused_key['error'])

    def test_missing_contract_cannot_escape_when_feature_disabled_after_binding(self):
        self.switch_quality_on()
        job_id = self.submit_job()
        self.runner.quality.set_policy(self.team_id, {'enabled': False})
        with closing(sqlite3.connect(self.team_db.path)) as db:
            db.execute('DELETE FROM team_acceptance WHERE task_id=?', (job_id,))
            db.commit()
        self.run_until_idle()
        self.assertNotEqual('done', self.task_status(job_id))

    def test_schema_upgrade_snapshots_legacy_acceptance_once(self):
        legacy_db = self.work_dir / 'legacy.db'
        with closing(sqlite3.connect(legacy_db)) as db:
            db.executescript(team_acceptance.SCHEMA)
            db.execute(
                'INSERT INTO team_acceptance(task_id,team_id,criteria_json,status,created_at,updated_at) '
                "VALUES('old','old-team','[]','accepted',1,1)"
            )
            db.commit()
        store = team_acceptance.AcceptanceStore(legacy_db)
        backup = legacy_db.with_name(legacy_db.name + '.pre-acceptance')
        self.assertTrue(backup.exists())
        backup_bytes = backup.read_bytes()
        self.assertEqual('accepted', store.get('old')['status'])
        self.assertEqual('', store.get('old')['output_manifest_hash'])
        # A second open leaves the first backup exactly as it was.
        team_acceptance.AcceptanceStore(legacy_db)
        self.assertEqual(backup_bytes, backup.read_bytes())
        with closing(sqlite3.connect(backup)) as db:
            columns = {row[1] for row in db.execute('PRAGMA table_info(team_acceptance)')}
        self.assertNotIn('contract_version', columns)

    # An owner verdict cut short at each of its commit points

    def replay_decision_after_crash(
        self, target, method, decision='accept', after=False, status_filter=None
    ):
        job_id, review = self.run_one_job()
        notifications_before = len(self.owner_pings)
        crashing_stand_in = interrupting(
            getattr(target, method), 'simulated process interruption', after, status_filter
        )
        with patch.object(target, method, crashing_stand_in):
            with self.assertRaises(RuntimeError):
                self.owner_decides(job_id, review, decision=decision)
        engine_calls_before = len(self.engine_requests)
        self.restart_runner()
        self.assertEqual(
            engine_calls_before, len(self.engine_requests), 'recovery never calls an engine'
        )
        replay = self.owner_decides(job_id, review, decision=decision)
        self.assertTrue(replay['ok'], replay)
        self.assertEqual(replay, self.owner_decides(job_id, review, decision=decision))
        self.restart_runner()
        self.assertEqual(1, len(self.decided_cards(job_id)))
        self.assertEqual(
            notifications_before,
            len(self.owner_pings),
            'reconciliation never resends owner notifications',
        )
        if decision == 'accept':
            self.assertEqual('done', self.task_status(job_id))
            self.assertEqual('accepted', self.contract_of(job_id)['status'])
            self.assertTrue(self.review_of(job_id)['completion_valid'])
        else:
            self.assertEqual('team_queued', self.task_status(job_id))
            repair_steps = [s for s in self.team_db.steps(job_id) if 'Please improve' in s['brief']]
            self.assertEqual(1, len(repair_steps))
            self.assertEqual('fixing', self.contract_of(job_id)['status'])
        return job_id, review

    def test_accept_recovers_when_acceptance_state_write_fails(self):
        self.replay_decision_after_crash(
            self.runner.acceptance, 'set_state', status_filter='accepted'
        )

    def test_accept_recovers_after_task_done_commit(self):
        self.replay_decision_after_crash(self.kanban, 'team_finish_reviewed', after=True)

    def test_accept_recovers_when_result_persistence_fails(self):
        self.replay_decision_after_crash(self.runner.acceptance, 'save_decision')

    def test_accept_does_not_duplicate_message_after_message_commit(self):
        self.replay_decision_after_crash(self.runner, '_post', after=True)

    def test_reject_recovers_before_task_unblock_without_duplicate_repair(self):
        self.replay_decision_after_crash(self.kanban, 'team_unblock', decision='reject')

    def test_reject_recovers_after_task_unblock_commit(self):
        self.replay_decision_after_crash(self.kanban, 'team_unblock', decision='reject', after=True)

    def test_reject_recovers_when_result_persistence_fails(self):
        self.replay_decision_after_crash(self.runner.acceptance, 'save_decision', decision='reject')

    def test_reject_does_not_duplicate_message_after_message_commit(self):
        self.replay_decision_after_crash(self.runner, '_post', decision='reject', after=True)

    def test_accept_recovers_after_intent_commit_before_task_commit(self):
        self.replay_decision_after_crash(self.runner.acceptance, 'begin_decision', after=True)

    def test_reject_recovers_after_atomic_repair_commit(self):
        self.replay_decision_after_crash(
            self.runner.acceptance, 'apply_rejection', decision='reject', after=True
        )

    def test_pending_accept_refuses_changed_output_before_task_commit(self):
        job_id, review = self.run_one_job()
        crashing_stand_in = interrupting(
            self.runner.acceptance.begin_decision, 'intent committed', after=True
        )
        with patch.object(self.runner.acceptance, 'begin_decision', crashing_stand_in):
            with self.assertRaises(RuntimeError):
                self.owner_decides(job_id, review)
        # The result is edited after the intent was saved but before the task commit.
        self.edit_stored_message(self.contract_of(job_id)['result_msg_id'], 'Changed after intent')
        self.restart_runner()
        self.assertEqual('product_changed', self.owner_decides(job_id, review)['error'])
        self.assertEqual('team_blocked', self.task_status(job_id))
        self.assertEqual([], self.decided_cards(job_id))

    def test_rejected_repair_cap_recovers_without_duplicate_records(self):
        self.team_db.set_caps(self.team_id, {'task_steps': 1})
        job_id, review = self.run_one_job()
        unsaved = RuntimeError('result not written')
        with patch.object(self.runner.acceptance, 'save_decision', side_effect=unsaved):
            with self.assertRaises(RuntimeError):
                self.owner_decides(job_id, review, decision='reject')
        self.restart_runner()
        replay = self.owner_decides(job_id, review, decision='reject')
        self.assertTrue(replay['ok'])
        self.assertEqual('cap_reached', self.stop_kind(job_id))
        self.assertEqual(1, len(self.team_db.steps(job_id)))
        cap_events = [e for e in self.team_db.events(self.team_id) if e['kind'] == 'cap_blocked']
        self.assertEqual(1, len(cap_events))
        self.assertEqual(1, len(self.decided_cards(job_id)))

    def test_same_process_retry_finishes_pending_decision(self):
        job_id, review = self.run_one_job()
        unsaved = RuntimeError('result not written')
        with patch.object(self.runner.acceptance, 'save_decision', side_effect=unsaved):
            with self.assertRaises(RuntimeError):
                self.owner_decides(job_id, review)
        self.assertTrue(self.owner_decides(job_id, review)['ok'])
        self.assertEqual(1, len(self.decided_cards(job_id)))

    def test_legacy_keyed_decision_checks_historical_file_hashes(self):
        job_id = self.submit_job()
        product_file = self.brain / 'legacy.txt'
        self.runner.set_acceptance(
            self.team_id, job_id, [{'kind': 'owner_confirm', 'path': 'legacy.txt'}]
        )
        product_file.write_text('Original', encoding='utf-8')
        self.run_until_idle()
        self.review_of(job_id)
        # Old rows carry no manifest, yet the verdict still has to compare the round's file hashes.
        self.runner.acceptance.set_state(job_id, output_manifest=[], output_manifest_hash='')
        product_file.write_text('Edited', encoding='utf-8')
        result = self.runner.decide_acceptance(
            self.team_id, job_id, 'accept', decision_key='legacy-key'
        )
        self.assertEqual('product_changed', result.get('error'))
        self.assertNotEqual('done', self.task_status(job_id))

    # An automatic objective pass cut short at each of its commit points

    def replay_auto_pass_after_crash(self, target, method, after=False, status_filter=None):
        self.switch_quality_on()
        job_id = self.submit_job()
        task = self.kanban.claim_team_next(self.team_id, self.runner.worker_id)
        self.runner.set_acceptance(
            self.team_id, job_id, [{'kind': 'file_exists', 'path': 'objective.txt'}]
        )
        (self.brain / 'objective.txt').write_text('Checked product', encoding='utf-8')
        message_id = self.post_result_message(job_id, 'Objective result')
        contract = self.enter_checking(job_id, task, message_id)
        snapshot = self.apply_snapshot(task, contract, message_id)
        results = team_acceptance.run_checks(contract, self.brain)
        crashing_stand_in = interrupting(
            getattr(target, method), 'automatic pass interrupted', after, status_filter
        )
        with patch.object(target, method, crashing_stand_in):
            with self.assertRaises(RuntimeError):
                self.runner._apply_checks(self.team_id, job_id, snapshot, results)
        # A second recovery must change nothing more.
        self.restart_runner()
        self.restart_runner()
        self.assertEqual('done', self.task_status(job_id))
        self.assertEqual('passed', self.contract_of(job_id)['status'])
        self.assertTrue(self.review_of(job_id)['completion_valid'])
        self.assertEqual([], self.runner.acceptance.pending_decisions(job_id))
        with closing(sqlite3.connect(self.team_db.path)) as db:
            intents = db.execute(
                'SELECT status FROM team_acceptance_intents WHERE task_id=?', (job_id,)
            ).fetchall()
        self.assertEqual([('complete',)], intents)
        self.assertEqual(1, len(self.runner.acceptance.history(job_id)))
        pass_messages = [
            m
            for m in self.job_cards(job_id, 'acceptance_result')
            if (m.get('meta') or {}).get('verdict') == 'pass'
        ]
        self.assertEqual(1, len(pass_messages))
        self.assertEqual([], self.engine_requests)
        self.assertEqual([], self.owner_pings)

    def test_objective_pass_recovers_after_task_done_commit(self):
        self.replay_auto_pass_after_crash(self.kanban, 'team_finish_reviewed', after=True)

    def test_objective_pass_recovers_before_passed_state_write(self):
        self.replay_auto_pass_after_crash(
            self.runner.acceptance, 'set_state', status_filter='passed'
        )

    def test_objective_pass_recovers_before_result_persistence(self):
        self.replay_auto_pass_after_crash(self.runner.acceptance, 'save_decision')

    def test_objective_pass_recovers_after_message_commit(self):
        self.replay_auto_pass_after_crash(self.runner, '_post', after=True)

    def test_objective_pass_recovers_after_intent_commit(self):
        self.replay_auto_pass_after_crash(self.runner.acceptance, 'begin_decision', after=True)

    def test_objective_pass_cannot_bypass_owner_confirmation(self):
        self.switch_quality_on()
        job_id = self.submit_job()
        task = self.kanban.claim_team_next(self.team_id, self.runner.worker_id)
        message_id = self.post_result_message(job_id, 'Requires owner confirmation')
        contract = self.enter_checking(job_id, task, message_id)
        snapshot = self.apply_snapshot(task, contract, message_id)
        evidence = team_acceptance.message_evidence(
            self.chat_store.team_message(self.chat_id, message_id)
        )
        self.runner._apply_checks(
            self.team_id, job_id, snapshot, [(contract['criteria'][0], 'pass', evidence)]
        )
        self.assertEqual('acceptance_review', self.stop_kind(job_id))
        self.assertFalse(self.review_of(job_id)['completion_valid'])


if __name__ == '__main__':
    unittest.main()
