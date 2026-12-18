"""Team quality contracts, exercised on real scratch stores with a fake engine.

A job submitted while the quality feature is on carries an acceptance contract. These tests
cover how that contract is snapshotted, checked, decided by the owner, and how every decision
path survives a crash at each commit point without duplicating messages, repairs or engine calls.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import os
import tempfile
import sqlite3
import time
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
    criterion = {'kind': 'owner_confirm', 'target': 'message'}
    if label is not None:
        criterion['label'] = label
    criterion.update(extra)
    return criterion


def interrupting(original, message, after=False, status_filter=None):
    """A stand-in that raises RuntimeError(message), optionally after running `original`.

    With status_filter, calls whose `status` keyword differs pass straight through.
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
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.brain = self.root / 'brain'
        self.brain.mkdir()
        self.chats = sessions.SessionStore(db_path=self.root / 'sessions.db')
        self.addCleanup(lambda: self.chats._conn.close())
        self.tasks = task_store.TaskStore(self.root / 'tasks.db')
        self.addCleanup(self.tasks.close)
        self.teams = team_store.TeamStore(self.root / 'team.db')
        self.calls = []
        self.notifications = []

        def fake_engine_for(team, key, role):
            async def run_fake_engine(request):
                self.calls.append(request)
                return {'text': FAKE_DELIVERABLE, 'tokens_in': 1, 'tokens_out': 1}

            return 'fake', 'fake', run_fake_engine

        self.runner = self.build_runner(
            fake_engine_for,
            lambda brain, key: {'slug': 'maker', 'name': 'Maker', 'system': ''},
            lambda *args: self.notifications.append(args),
        )
        self.team_id = team_store.new_team_id()
        self.chat_id = self.chats.create_session(
            brain=str(self.brain), channel='team:' + self.team_id
        )
        self.teams.create_team(str(self.brain), 'Quality', '', self.chat_id, team_id=self.team_id)
        self.teams.add_member(self.team_id, MAKER, 'maker')
        self.teams.set_leader(self.team_id, MAKER)
        self.teams.set_work_mode(self.team_id, 'full')
        self.team = self.teams.get(self.team_id)

    # Helpers

    def enable(self, migration='observe'):
        return self.runner.quality.set_policy(
            self.team_id, {'enabled': True, 'limit_migration': migration}
        )

    def set_template(self, criteria, expected_version=0, **extra):
        return self.runner.quality.set_template(
            self.team_id, {'expected_version': expected_version, 'criteria': criteria, **extra}
        )

    def submit(self, key='one'):
        submitted = self.runner.submit(
            self.team_id, 'Prepare result', as_job=True, mentions=[MAKER], client_msg_id=key
        )
        return submitted['task_id']

    def enqueue_raw(self, title, source_ref, **kwargs):
        """Queue a team task straight in the store, skipping runner.submit."""
        job, _ = self.tasks.enqueue_team(
            str(self.brain), self.team_id, title, title, source_ref=source_ref, **kwargs
        )
        return job

    def settle(self):
        async def drain():
            for _ in range(5):
                await self.runner.dispatch_once()
                await self.runner.wait_background()

        asyncio.run(drain())

    def submit_and_settle(self):
        """Enable quality, submit one job, let it run; returns (job, acceptance view)."""
        self.enable()
        job = self.submit()
        self.settle()
        return job, self.view(job)

    def status(self, job):
        return self.tasks.get_task(job)['status']

    def block_kind(self, job):
        return self.tasks.get_task(job)['block_kind']

    def contract(self, job):
        return self.runner.acceptance.get(job)

    def view(self, task):
        return self.runner.acceptance_view(self.team, task)

    def decide(self, task, view, key='decision-one', decision='accept'):
        return self.runner.decide_acceptance(
            self.team_id,
            task,
            decision,
            note='Please improve' if decision == 'reject' else '',
            revision=view['revision'],
            round_=view['rounds'],
            contract_version=view['contract_version'],
            output_manifest_hash=view['output_manifest_hash'],
            decision_key=key,
        )

    def rewrite_message(self, message_id, text):
        """Edit a stored chat message behind the runner's back."""
        with self.chats._lock:
            self.chats._conn.execute('UPDATE messages SET content=? WHERE id=?', (text, message_id))
            self.chats._conn.commit()

    def start_checking(self, job, task, message_id=None):
        """Put a claimed job into the acceptance_checking state; returns its contract.

        With a result message the contract records it first and the task is blocked after,
        the order a finished maker turn takes; without one the task is blocked first.
        """
        acceptance = self.runner.acceptance
        if message_id is None:
            self.tasks.team_block(job, 'acceptance_checking', 'Checking')
            acceptance.set_state(job, status='checking', revision=task['team_rev'])
        else:
            acceptance.set_state(
                job, status='checking', revision=task['team_rev'], result_msg_id=message_id
            )
            self.tasks.team_block(job, 'acceptance_checking', 'Checking')
        return self.contract(job)

    @staticmethod
    def check_snapshot(task, contract, message_id=None):
        """The snapshot _apply_checks compares against before it applies results."""
        return {
            'rev': task['team_rev'],
            'criteria': contract['criteria'],
            'msg_id': message_id,
            'contract_version': contract['contract_version'],
            'source_snapshot_hash': contract['source_snapshot_hash'],
        }

    def post_maker_result(self, job, text):
        message_id, _ = self.chats.append_team_message(
            self.chat_id,
            'assistant',
            text,
            author_kind='agent',
            author_ref=MAKER,
            task_id=job,
        )
        return message_id

    def restart(self):
        """Build a fresh runner on the same stores, as after a process restart, and recover."""
        previous = self.runner
        self.runner = self.build_runner(
            previous.engine_for, previous.agent_info, previous._notify_fn
        )
        return self.runner.recover()

    def build_runner(self, engine_for, agent_info, notify):
        return team_runner.TeamRunner(
            teams=self.teams,
            tasks=self.tasks,
            sessions=self.chats,
            engine_for=engine_for,
            agent_info=agent_info,
            notify=notify,
        )

    def team_messages_of(self, job, kind):
        page = self.chats.get_team_messages_page(self.chat_id, limit=300)['messages']
        return [
            m for m in page if m.get('task_id') == job and (m.get('meta') or {}).get('kind') == kind
        ]

    def decision_messages(self, job):
        return self.team_messages_of(job, 'acceptance_decided')

    # Feature switch and contract creation

    def test_feature_off_is_legacy(self):
        self.assertFalse(self.runner.quality.policy(self.team_id)['enabled'])
        job = self.submit()
        self.settle()
        self.assertEqual('done', self.status(job))
        self.assertIsNone(self.view(job))

    def test_enabled_submit_is_ready_with_message_fallback(self):
        self.enable()
        job = self.submit()
        contract = self.contract(job)
        self.assertEqual('message', contract['criteria'][0]['target'])
        self.assertTrue(self.tasks.get_task(job)['acceptance_ready'])
        self.assertEqual('fallback', contract['origin'])
        self.settle()
        self.assertEqual('acceptance_review', self.block_kind(job))
        view = self.view(job)
        self.assertFalse(view['completion_valid'])
        self.assertTrue(self.decide(job, view)['ok'])
        self.assertTrue(self.view(job)['completion_valid'])

    def test_raw_enqueue_repairs_before_claim_and_disabled_retains_contract(self):
        self.enable()
        job = self.enqueue_raw('Raw', 'raw:1', assignee_key=MAKER)
        claimed = self.tasks.claim_team_next(self.team_id, self.runner.worker_id)
        self.assertEqual(job, claimed['id'])
        self.assertTrue(self.contract(job))
        # Switching the feature off after the contract is bound must not let the job skip review.
        self.runner.quality.set_policy(self.team_id, {'enabled': False})
        self.runner.start_job_steps(job)

        async def run_claimed_job():
            await self.runner.run_job(job)
            await self.runner.wait_background()

        asyncio.run(run_claimed_job())
        self.assertEqual('acceptance_review', self.block_kind(job))

    def test_template_snapshot_and_compare_and_swap(self):
        self.enable()
        template = self.set_template([owner_confirm('Original')])
        job = self.submit()
        self.set_template([owner_confirm('Changed')], expected_version=template['version'])
        # The job keeps the template it was created with.
        self.assertEqual('Original', self.contract(job)['criteria'][0]['label'])
        self.assertEqual(template['version'], self.contract(job)['template_version'])
        # A stale expected_version is refused.
        with self.assertRaises(ValueError):
            self.set_template([{'kind': 'owner_confirm'}])

    def test_decision_replay_and_changed_message(self):
        job, seen = self.submit_and_settle()
        first = self.decide(job, seen)
        self.assertTrue(first['ok'])
        self.assertEqual(first, self.decide(job, seen))
        self.assertFalse(self.decide(job, seen, key='other-tab')['ok'])
        self.rewrite_message(self.contract(job)['result_msg_id'], 'Changed after acceptance')
        self.assertFalse(self.view(job)['completion_valid'])
        self.assertEqual('done', self.status(job))

    def test_policy_requires_migration_and_valid_reference(self):
        with self.assertRaises(ValueError):
            self.runner.quality.set_policy(self.team_id, {'enabled': True})
        for bad_reference in [float('nan'), float('inf'), -1, True, '3', 10**1000]:
            with self.assertRaises(ValueError):
                self.runner.quality.set_policy(self.team_id, {'reference_usd': bad_reference})

    # Caps and limit migration

    def test_observe_only_is_assigned_task_scoped(self):
        self.teams.set_caps(self.team_id, {'task_turns': 0})
        self.enable()
        job = self.submit()
        self.settle()
        self.assertEqual('acceptance_review', self.block_kind(job))
        caps = self.runner._caps(self.teams.get(self.team_id))
        self.assertEqual(0, caps['task_turns'])
        # Since 17/11/2026 no team has a daily reply cap (team_store.FIXED_CAPS).
        self.assertIsNone(self.runner._caps(self.teams.get(self.team_id))['daily_turns'])

    def test_owner_cap_set_after_migration_remains_binding(self):
        self.enable()
        self.teams.set_caps(self.team_id, {'task_turns': 0})
        job = self.submit()
        self.settle()
        self.assertEqual('cap_reached', self.block_kind(job))
        self.assertFalse(self.calls)

    def test_retain_and_autonomous_jobs_do_not_bypass_limits(self):
        self.teams.set_caps(self.team_id, {'task_turns': 0})
        self.enable('retain')
        job = self.submit()
        self.settle()
        self.assertEqual('cap_reached', self.block_kind(job))
        self.runner.cancel_job(job)
        self.enable('observe')
        autonomous = self.enqueue_raw(
            'Autonomous', 'mandate:one', created_by='mandate', assignee_key=MAKER
        )
        self.settle()
        self.assertEqual('cap_reached', self.block_kind(autonomous))
        self.assertFalse(self.calls)

    def test_legacy_leader_source_is_not_an_owner_obligation(self):
        self.teams.set_caps(self.team_id, {'task_turns': 0})
        self.enable()
        job = self.enqueue_raw('Leader job', 'leader:existing-host-source', assignee_key=MAKER)
        self.settle()
        self.assertEqual('cap_reached', self.block_kind(job))
        self.assertFalse(self.calls)

    # Product files and pinned sources

    def test_same_metadata_file_change_invalidates_accepted_result(self):
        self.enable()
        product = self.brain / 'report.txt'
        self.set_template([{'kind': 'owner_confirm', 'path': 'report.txt'}])
        job = self.submit()
        product.write_text('first', encoding='utf-8')
        self.settle()
        seen = self.view(job)
        product.write_text('other', encoding='utf-8')
        self.assertEqual('product_changed', self.decide(job, seen)['error'])
        product.write_text('first', encoding='utf-8')
        self.assertTrue(self.decide(job, seen)['ok'])
        # Same size and restored mtime: only the content hash can tell the file changed.
        accepted_stat = product.stat()
        product.write_text('other', encoding='utf-8')
        os.utime(product, ns=(accepted_stat.st_atime_ns, accepted_stat.st_mtime_ns))
        self.assertFalse(self.view(job)['completion_valid'])

    def test_crash_before_contract_write_blocks_then_repairs_raw_claim(self):
        self.enable()
        self.tasks.quality_prepare_task = None
        job = self.enqueue_raw('Raw', 'crash:1')
        # With no quality hook the claim is refused; once the hook is back it repairs and claims.
        self.tasks.quality_prepare = None
        self.assertIsNone(self.tasks.claim_team_next(self.team_id, 'before-recovery'))
        self.tasks.quality_prepare = self.runner._prepare_quality_queue
        self.assertEqual(job, self.tasks.claim_team_next(self.team_id, 'after-recovery')['id'])

    def test_raw_enqueue_snapshots_template_before_owner_edits_it(self):
        self.enable()
        self.set_template([owner_confirm('At creation')])
        job = self.enqueue_raw('Raw', 'template:raw')
        self.assertIsNotNone(self.contract(job))
        self.set_template([owner_confirm('Edited later')], expected_version=1)
        self.settle()
        self.assertEqual('At creation', self.contract(job)['criteria'][0]['label'])

    def test_approval_blocked_raw_enqueue_still_has_contract(self):
        self.enable()
        job = self.enqueue_raw('Raw', 'approval:raw', blocked_kind='waiting_user')
        self.assertIsNotNone(self.contract(job))
        self.assertTrue(self.tasks.get_task(job)['acceptance_ready'])

    def test_template_pins_checker_and_fixture_at_contract_creation(self):
        self.enable()
        (self.brain / 'checker.py').write_text('print("first")', encoding='utf-8')
        fixture = self.brain / 'fixture.json'
        fixture.write_text('{"value":1}', encoding='utf-8')
        self.runner.check_command = lambda cmd, root: {'ran': True, 'exit': 0}
        self.set_template(
            [{'kind': 'command_ok', 'command': 'python checker.py'}],
            source_refs=[{'path': 'fixture.json'}],
        )
        job = self.submit()
        self.assertTrue(self.contract(job)['source_refs'][0].get('sha256'))
        fixture.write_text('{"value":2}', encoding='utf-8')
        self.settle()
        self.assertEqual('acceptance_review', self.block_kind(job))

    def test_changed_checker_is_unknown_without_executing_replacement(self):
        self.enable()
        checker = self.brain / 'checker.py'
        checker.write_text('print("trusted")', encoding='utf-8')
        self.set_template([{'kind': 'command_ok', 'command': 'python checker.py'}])
        job = self.submit()
        checker.write_text('print("tampered")', encoding='utf-8')
        executed = []
        self.runner.check_command = lambda cmd, root: executed.append(cmd) or {
            'ran': True,
            'exit': 0,
        }
        self.settle()
        self.assertFalse(executed)
        self.assertEqual('acceptance_review', self.block_kind(job))
        self.assertEqual('unknown', self.runner.acceptance.history(job)[-1]['verdict'])

    # Applying checks against a snapshot

    def test_owner_can_amend_contract_during_check_without_applying_old_result(self):
        self.enable()
        job = self.submit()
        task = self.tasks.claim_team_next(self.team_id, self.runner.worker_id)
        contract = self.start_checking(job, task)
        snapshot = self.check_snapshot(task, contract)
        amended = self.runner.set_acceptance(self.team_id, job, [owner_confirm('Amended')])
        self.assertGreater(amended['contract_version'], contract['contract_version'])
        stale_results = [(contract['criteria'][0], 'pass', {})]
        self.assertIsNone(self.runner._apply_checks(self.team_id, job, snapshot, stale_results))
        self.assertNotEqual('done', self.status(job))

    def test_objective_failure_cannot_be_overridden_with_confirmation(self):
        self.enable()
        self.set_template(
            [{'kind': 'file_exists', 'path': 'missing.txt'}, owner_confirm()],
            fix_rounds=0,
        )
        job = self.submit()
        self.settle()
        self.assertEqual('objective_failed', self.decide(job, self.view(job))['error'])

    def test_no_pass_if_checked_product_changes_before_apply(self):
        self.enable()
        job = self.submit()
        task = self.tasks.claim_team_next(self.team_id, self.runner.worker_id)
        product = self.brain / 'product.txt'
        product.write_text('old', encoding='utf-8')
        self.runner.set_acceptance(
            self.team_id, job, [{'kind': 'file_exists', 'path': 'product.txt'}]
        )
        contract = self.start_checking(job, task)
        results = team_acceptance.run_checks(contract, self.brain)
        product.write_text('new', encoding='utf-8')
        snapshot = self.check_snapshot(task, contract)
        self.runner._apply_checks(self.team_id, job, snapshot, results)
        self.assertNotEqual('done', self.status(job))

    def test_round_evidence_includes_contract_and_manifest_snapshot(self):
        job, view = self.submit_and_settle()
        latest_round = self.runner.acceptance.history(job)[-1]
        for field in ('contract_version', 'output_manifest_hash', 'source_snapshot_hash'):
            self.assertEqual(view[field], latest_round[field])

    def test_quality_decision_requires_full_snapshot_and_rejects_reused_key(self):
        job, view = self.submit_and_settle()
        partial = self.runner.decide_acceptance(
            self.team_id,
            job,
            'accept',
            contract_version=view['contract_version'],
            output_manifest_hash=view['output_manifest_hash'],
            decision_key='incomplete',
        )
        self.assertEqual('snapshot_required', partial['error'])
        self.assertTrue(self.decide(job, view)['ok'])
        reused_key = self.decide(job, view, decision='reject')
        self.assertEqual('decision_key_conflict', reused_key['error'])

    def test_missing_contract_cannot_escape_when_feature_disabled_after_binding(self):
        self.enable()
        job = self.submit()
        self.runner.quality.set_policy(self.team_id, {'enabled': False})
        with closing(sqlite3.connect(self.teams.path)) as db:
            db.execute('DELETE FROM team_acceptance WHERE task_id=?', (job,))
            db.commit()
        self.settle()
        self.assertNotEqual('done', self.status(job))

    def test_schema_upgrade_snapshots_legacy_acceptance_once(self):
        legacy_db = self.root / 'legacy.db'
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
        # Opening again must not overwrite the first backup.
        team_acceptance.AcceptanceStore(legacy_db)
        self.assertEqual(backup_bytes, backup.read_bytes())
        with closing(sqlite3.connect(backup)) as db:
            columns = {row[1] for row in db.execute('PRAGMA table_info(team_acceptance)')}
        self.assertNotIn('contract_version', columns)

    # Owner decisions interrupted at each commit point

    def check_decision_crash(
        self, target, method, decision='accept', after=False, status_filter=None
    ):
        job, seen = self.submit_and_settle()
        notifications_before = len(self.notifications)
        crash = interrupting(
            getattr(target, method), 'simulated process interruption', after, status_filter
        )
        with patch.object(target, method, crash):
            with self.assertRaises(RuntimeError):
                self.decide(job, seen, decision=decision)
        engine_calls_before = len(self.calls)
        self.restart()
        self.assertEqual(engine_calls_before, len(self.calls), 'recovery never calls an engine')
        replay = self.decide(job, seen, decision=decision)
        self.assertTrue(replay['ok'], replay)
        self.assertEqual(replay, self.decide(job, seen, decision=decision))
        self.restart()
        self.assertEqual(1, len(self.decision_messages(job)))
        self.assertEqual(
            notifications_before,
            len(self.notifications),
            'reconciliation never resends owner notifications',
        )
        if decision == 'accept':
            self.assertEqual('done', self.status(job))
            self.assertEqual('accepted', self.contract(job)['status'])
            self.assertTrue(self.view(job)['completion_valid'])
        else:
            self.assertEqual('team_queued', self.status(job))
            repair_steps = [s for s in self.teams.steps(job) if 'Please improve' in s['brief']]
            self.assertEqual(1, len(repair_steps))
            self.assertEqual('fixing', self.contract(job)['status'])
        return job, seen

    def test_accept_recovers_when_acceptance_state_write_fails(self):
        self.check_decision_crash(self.runner.acceptance, 'set_state', status_filter='accepted')

    def test_accept_recovers_after_task_done_commit(self):
        self.check_decision_crash(self.tasks, 'team_finish_reviewed', after=True)

    def test_accept_recovers_when_result_persistence_fails(self):
        self.check_decision_crash(self.runner.acceptance, 'save_decision')

    def test_accept_does_not_duplicate_message_after_message_commit(self):
        self.check_decision_crash(self.runner, '_post', after=True)

    def test_reject_recovers_before_task_unblock_without_duplicate_repair(self):
        self.check_decision_crash(self.tasks, 'team_unblock', decision='reject')

    def test_reject_recovers_after_task_unblock_commit(self):
        self.check_decision_crash(self.tasks, 'team_unblock', decision='reject', after=True)

    def test_reject_recovers_when_result_persistence_fails(self):
        self.check_decision_crash(self.runner.acceptance, 'save_decision', decision='reject')

    def test_reject_does_not_duplicate_message_after_message_commit(self):
        self.check_decision_crash(self.runner, '_post', decision='reject', after=True)

    def test_accept_recovers_after_intent_commit_before_task_commit(self):
        self.check_decision_crash(self.runner.acceptance, 'begin_decision', after=True)

    def test_reject_recovers_after_atomic_repair_commit(self):
        self.check_decision_crash(
            self.runner.acceptance, 'apply_rejection', decision='reject', after=True
        )

    def test_pending_accept_refuses_changed_output_before_task_commit(self):
        job, seen = self.submit_and_settle()
        crash = interrupting(self.runner.acceptance.begin_decision, 'intent committed', after=True)
        with patch.object(self.runner.acceptance, 'begin_decision', crash):
            with self.assertRaises(RuntimeError):
                self.decide(job, seen)
        # The output changes between the recorded intent and the task commit.
        self.rewrite_message(self.contract(job)['result_msg_id'], 'Changed after intent')
        self.restart()
        self.assertEqual('product_changed', self.decide(job, seen)['error'])
        self.assertEqual('team_blocked', self.status(job))
        self.assertEqual([], self.decision_messages(job))

    def test_rejected_repair_cap_recovers_without_duplicate_records(self):
        self.teams.set_caps(self.team_id, {'task_steps': 1})
        job, seen = self.submit_and_settle()
        unsaved = RuntimeError('result not written')
        with patch.object(self.runner.acceptance, 'save_decision', side_effect=unsaved):
            with self.assertRaises(RuntimeError):
                self.decide(job, seen, decision='reject')
        self.restart()
        replay = self.decide(job, seen, decision='reject')
        self.assertTrue(replay['ok'])
        self.assertEqual('cap_reached', self.block_kind(job))
        self.assertEqual(1, len(self.teams.steps(job)))
        cap_events = [e for e in self.teams.events(self.team_id) if e['kind'] == 'cap_blocked']
        self.assertEqual(1, len(cap_events))
        self.assertEqual(1, len(self.decision_messages(job)))

    def test_same_process_retry_finishes_pending_decision(self):
        job, seen = self.submit_and_settle()
        unsaved = RuntimeError('result not written')
        with patch.object(self.runner.acceptance, 'save_decision', side_effect=unsaved):
            with self.assertRaises(RuntimeError):
                self.decide(job, seen)
        self.assertTrue(self.decide(job, seen)['ok'])
        self.assertEqual(1, len(self.decision_messages(job)))

    def test_legacy_keyed_decision_checks_historical_file_hashes(self):
        job = self.submit()
        product = self.brain / 'legacy.txt'
        self.runner.set_acceptance(
            self.team_id, job, [{'kind': 'owner_confirm', 'path': 'legacy.txt'}]
        )
        product.write_text('Original', encoding='utf-8')
        self.settle()
        self.view(job)
        # A legacy row has no manifest; the decision must still compare the round's file hashes.
        self.runner.acceptance.set_state(job, output_manifest=[], output_manifest_hash='')
        product.write_text('Edited', encoding='utf-8')
        result = self.runner.decide_acceptance(
            self.team_id, job, 'accept', decision_key='legacy-key'
        )
        self.assertEqual('product_changed', result.get('error'))
        self.assertNotEqual('done', self.status(job))

    # Automatic objective pass interrupted at each commit point

    def check_objective_crash(self, target, method, after=False, status_filter=None):
        self.enable()
        job = self.submit()
        task = self.tasks.claim_team_next(self.team_id, self.runner.worker_id)
        self.runner.set_acceptance(
            self.team_id, job, [{'kind': 'file_exists', 'path': 'objective.txt'}]
        )
        (self.brain / 'objective.txt').write_text('Checked product', encoding='utf-8')
        message_id = self.post_maker_result(job, 'Objective result')
        contract = self.start_checking(job, task, message_id)
        snapshot = self.check_snapshot(task, contract, message_id)
        results = team_acceptance.run_checks(contract, self.brain)
        crash = interrupting(
            getattr(target, method), 'automatic pass interrupted', after, status_filter
        )
        with patch.object(target, method, crash):
            with self.assertRaises(RuntimeError):
                self.runner._apply_checks(self.team_id, job, snapshot, results)
        # Recovering twice must be idempotent.
        self.restart()
        self.restart()
        self.assertEqual('done', self.status(job))
        self.assertEqual('passed', self.contract(job)['status'])
        self.assertTrue(self.view(job)['completion_valid'])
        self.assertEqual([], self.runner.acceptance.pending_decisions(job))
        with closing(sqlite3.connect(self.teams.path)) as db:
            intents = db.execute(
                'SELECT status FROM team_acceptance_intents WHERE task_id=?', (job,)
            ).fetchall()
        self.assertEqual([('complete',)], intents)
        self.assertEqual(1, len(self.runner.acceptance.history(job)))
        pass_messages = [
            m
            for m in self.team_messages_of(job, 'acceptance_result')
            if (m.get('meta') or {}).get('verdict') == 'pass'
        ]
        self.assertEqual(1, len(pass_messages))
        self.assertEqual([], self.calls)
        self.assertEqual([], self.notifications)

    def test_objective_pass_recovers_after_task_done_commit(self):
        self.check_objective_crash(self.tasks, 'team_finish_reviewed', after=True)

    def test_objective_pass_recovers_before_passed_state_write(self):
        self.check_objective_crash(self.runner.acceptance, 'set_state', status_filter='passed')

    def test_objective_pass_recovers_before_result_persistence(self):
        self.check_objective_crash(self.runner.acceptance, 'save_decision')

    def test_objective_pass_recovers_after_message_commit(self):
        self.check_objective_crash(self.runner, '_post', after=True)

    def test_objective_pass_recovers_after_intent_commit(self):
        self.check_objective_crash(self.runner.acceptance, 'begin_decision', after=True)

    def test_objective_pass_cannot_bypass_owner_confirmation(self):
        self.enable()
        job = self.submit()
        task = self.tasks.claim_team_next(self.team_id, self.runner.worker_id)
        message_id = self.post_maker_result(job, 'Requires owner confirmation')
        contract = self.start_checking(job, task, message_id)
        snapshot = self.check_snapshot(task, contract, message_id)
        evidence = team_acceptance.message_evidence(
            self.chats.team_message(self.chat_id, message_id)
        )
        self.runner._apply_checks(
            self.team_id, job, snapshot, [(contract['criteria'][0], 'pass', evidence)]
        )
        self.assertEqual('acceptance_review', self.block_kind(job))
        self.assertFalse(self.view(job)['completion_valid'])


if __name__ == '__main__':
    unittest.main()
