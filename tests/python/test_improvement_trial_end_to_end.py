"""One full owner trial driven through the real HTTP app, with a scripted native engine.

The engine never runs: the Claude adapter is replaced by a generator that replays a fixed packet
stream, so no model is ever asked anything. What this proves is the wiring and the bookkeeping
(one counted query, unknowns kept as unknown, no leaks), not native sandboxing, whether a model
could solve the task, business value, or a complete production dashboard setup.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import hashlib
import json
import subprocess
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpx
import improvement_store as IM
import test_improvement_trial_service as fixtures
import usage_index as UI
import usage_store as US
from agent_ledger import CallLedger
from improvement_claude import ClaudeTrialAdapter
from improvement_trials import TrialStore
from resonance_store import Principal

SPLITS = ('tuning', 'qualification', 'regression')
EXPERIMENT = 'e2e-owner-experiment'
CAPABILITY = 'd' * 64
SETTLED = {'completed', 'failed', 'unknown', 'not_run', 'cancelled'}
# The only programs the trial may launch: Windows ACL lookups on its scratch workspace.
ACL_PROGRAMS = {'whoami', 'whoami.exe', 'icacls', 'icacls.exe'}

real_subprocess_run = subprocess.run
real_subprocess_popen = subprocess.Popen


def allow_acl_only(launch):
    """Wrap a real subprocess entry point so that anything but an ACL lookup fails the test."""

    def guarded(command, *args, **kwargs):
        if Path(command[0]).name.lower() not in ACL_PROGRAMS:
            raise AssertionError('Only scratch workspace ACL metadata commands are permitted')
        return launch(command, *args, **kwargs)

    return guarded


def scripted_engine_events(model):
    """Engine events of one short, successful run that leaves the business check unknown."""
    artifact = '{"value":"synthetic fixture result"}\r\n'
    receipt = {'label': 'synthetic-incomplete'}
    token_counts = {
        'input_tokens': 3,
        'output_tokens': 2,
        'cache_read_input_tokens': 0,
        'cache_creation_input_tokens': 0,
    }
    return [
        {
            'type': 'native_system',
            'subtype': 'init',
            'data': {'session_id': 'synthetic-e2e-session'},
        },
        {
            'type': 'observation',
            'model': model,
            'message_id': 'synthetic-e2e-request',
            'session_id': 'synthetic-e2e-session',
            'usage': token_counts,
        },
        {
            'type': 'artifact',
            'content': artifact,
            'hash': hashlib.sha256(artifact.encode()).hexdigest(),
        },
        {'type': 'installation_receipt', 'receipt': receipt, 'hash': IM._hash(receipt)},
        {
            'type': 'terminal',
            'subtype': 'success',
            'is_error': False,
            'artifact_status': 'observed',
        },
    ]


def owner_contract():
    shape_check = {
        'id': 'shape',
        'category': 'mandatory',
        'critical': True,
        'description': 'A value object.',
        'kind': 'json_keys',
        'config': {'path': 'answer.json', 'keys': ['value']},
    }
    owner_check = {
        'id': 'business',
        'category': 'business',
        'critical': True,
        'description': 'Owner confirmation.',
        'kind': 'owner_confirm',
        'config': {'path': 'answer.json'},
    }
    return {
        'event_key': 'e2e-contract-create',
        'objective': 'Return a JSON value from the authorized fixture.',
        'output': {'kind': 'text', 'path': 'answer.json', 'media_type': 'application/json'},
        'criteria': [shape_check, owner_check],
        'primary_metric': {
            'criterion_id': 'business',
            'direction': 'higher',
            'aggregation': 'all_pass',
        },
        'unknown_conditions': ['missing_artifact'],
    }


def case_for(split, snapshot):
    return {
        'id': split,
        'family_key': 'family-' + split,
        'split': split,
        'task': 'Return a value object using only the authorized fixture.',
        'snapshot_ids': [snapshot['snapshot_id']],
        'answer': {'expected': 'PRIVATE OWNER ANSWER ' + split},
    }


class OwnerTrialEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        service_case = fixtures.DashboardServiceTests()
        service_case.setUp()
        self.addCleanup(service_case.doCleanups)
        self.fixture = service_case
        self.f, self.main = service_case.f, service_case.host
        self.assets, self.stack = service_case.assets, service_case.stack
        self._redirect_app_state()
        self._permit_acl_subprocesses()
        self.execute_count = 0
        self.verify_count = 0
        self.closed = False
        self._script_native_adapter()
        self.owner = Principal('owner', 'owner', str(self.f.brain))
        transport = httpx.ASGITransport(app=self.main.app)
        self.client = httpx.AsyncClient(transport=transport, base_url='http://localhost')
        self.addAsyncCleanup(self.client.aclose)
        self.addAsyncCleanup(self.main._shutdown_improvement_trials)

    # -- setup pieces -----------------------------------------------------------------------

    def _redirect_app_state(self):
        """Send the store, usage files and native log folders into the scratch state dir."""
        state = self.f.state
        overrides = (
            (self.main, '_resonance_store', lambda: self.assets.store),
            (self.main, 'RevisionBlobs', lambda *a, **kw: self.assets.blobs),
            (self.main, '_IMPROVEMENT_TRIAL_SERVICE', None),
            (self.main, '_IMPROVEMENT_TRIAL_SHUTTING_DOWN', False),
            (self.main.cfgmod, 'gate_active', lambda: False),
            (US, '_PATH', state / 'usage.json'),
            (US, '_EVENTS_PATH', state / 'usage-events.jsonl'),
            (US, '_TELEMETRY_ERRORS', {}),
            (UI, '_EVENTS_PATH', state / 'usage-events.jsonl'),
            (UI, 'DB_PATH', state / 'usage_index.db'),
            (UI, '_claude_dir', lambda: str(state / 'empty-native')),
            (UI, '_codex_dir', lambda: str(state / 'empty-codex')),
        )
        for holder, member, replacement in overrides:
            self.stack.enter_context(patch.object(holder, member, replacement))

    def _permit_acl_subprocesses(self):
        for target, launch in (
            ('subprocess.run', real_subprocess_run),
            ('subprocess.Popen', real_subprocess_popen),
        ):
            self.stack.enter_context(patch(target, side_effect=allow_acl_only(launch)))

    def _script_native_adapter(self):
        """Swap the Claude adapter's preflight and run for scripted, model-free versions."""

        def fake_verify(adapter):
            self.verify_count += 1
            if self.verify_count == 1:
                # The very first preflight happens before anything was booked.
                self.assertEqual(self._scalar('SELECT COUNT(*) FROM agent_calls'), 0)
            return {'supported': True, 'capability_hash': CAPABILITY}

        async def fake_verify_async(adapter):
            return fake_verify(adapter)

        async def fake_execute(adapter, request, workspace):
            self.execute_count += 1
            ids = {key: workspace[key] for key in ('trial_id', 'attempt', 'input_hash')}

            def packet(sequence, kind, **extra):
                return {'version': 1, 'sequence': sequence, 'type': kind, **ids, **extra}

            try:
                yield packet(1, 'worker_ready', capability_hash=CAPABILITY)
                await adapter.before_engine_start()
                # By now the real runner has saved the start marker and built the real usage
                # recorder; only then is the scripted acknowledgement sent.
                trial_row = await asyncio.to_thread(
                    TrialStore(self.assets).get, self.owner, request['trial_id']
                )
                booked = CallLedger(self.assets.store).get(trial_row['attempts'][0]['call_id'])
                self.assertIsNotNone(booked['engine_at'])
                self.assertEqual(booked['status'], 'running')
                yield packet(2, 'engine_start_requested')
                scripted = scripted_engine_events(adapter.pin['model'])
                for sequence, event in enumerate(scripted, 3):
                    yield packet(sequence, 'engine_event', event=event)
                yield packet(8, 'worker_complete', fixture_events=[], tool_denials=[])
            finally:
                self.closed = True

        # Real adapters are preflighted through the async path, so both entry points are faked.
        for member, fake in (
            ('verify', fake_verify),
            ('verify_async', fake_verify_async),
            ('execute', fake_execute),
        ):
            self.stack.enter_context(patch.object(ClaudeTrialAdapter, member, fake))

    # -- helpers ----------------------------------------------------------------------------

    def _scalar(self, sql):
        with closing(self.assets.store._conn()) as connection:
            return connection.execute(sql).fetchone()[0]

    async def _call(self, method, path, *, status=200, brain=None, **kwargs):
        """Make one HTTP call, check its status and that nothing private is echoed back."""
        query = {'brain': str(brain or self.f.brain)}
        reply = await self.client.request(method, path, params=query, **kwargs)
        self.assertEqual(reply.status_code, status, reply.text)
        leaks = (
            'cli_path',
            'PRIVATE MUTABLE TARGET BODY',
            'PRIVATE OWNER ANSWER',
            str(self.f.root),
        )
        for secret in leaks:
            self.assertNotIn(secret, reply.text)
        return reply.json()

    async def _post_created(self, path, body, key):
        return (await self._call('POST', path, status=201, json=body))[key]

    def _split_selections(self):
        """Write one input file per split and return a source selection for each."""
        template = self.fixture.selections[0]
        chosen = []
        for split in SPLITS:
            relative = 'reports/' + split + '.json'
            self.f.write(self.f.brain, relative, json.dumps({'source': split, 'value': split}))
            chosen.append({**template, 'source_ref': 'brain-file:' + relative})
        return chosen

    async def _snapshots(self, selections):
        taken = []
        for selection in selections:
            source_ref = selection['source_ref']
            body = {
                'event_key': 'e2e-snapshot-' + source_ref.split('/')[-1],
                'source_ref': source_ref,
            }
            path = f'/improvement-contexts/{EXPERIMENT}/snapshots'
            taken.append(await self._post_created(path, body, 'snapshot'))
        return taken

    async def _trial_row(self, trials, trial_id):
        return await asyncio.to_thread(trials.get, self.owner, trial_id)

    async def _wait_until_settled(self, trials, trial_id):
        for _ in range(1200):
            row = await self._trial_row(trials, trial_id)
            if row['status'] in SETTLED:
                break
            await asyncio.sleep(0.05)
        return row

    async def _start(self, body, status=202):
        return (await self._call('POST', '/improvement-trials', status=status, json=body))['trial']

    # -- the journey ------------------------------------------------------------------------

    async def test_owner_journey_counts_one_scripted_query_and_keeps_unknowns(self):
        selections = self._split_selections()
        context_body = {
            'event_key': 'e2e-create-context',
            'surface': self.f.surface,
            'target_ids': [self.fixture.target['target_id']],
            'source_selections': selections,
        }
        context = await self._post_created(
            '/improvement-contexts/' + EXPERIMENT, context_body, 'context'
        )
        # Creating a context is cheap: the trial service itself is still not built.
        self.assertIsNone(self.main._IMPROVEMENT_TRIAL_SERVICE)
        snapshots = await self._snapshots(selections)
        contract = await self._post_created('/improvement-contracts', owner_contract(), 'contract')
        case_set_body = {
            'event_key': 'e2e-case-set-create',
            'contract_id': contract['contract_id'],
            'seed': 11,
            'cases': [case_for(split, snap) for split, snap in zip(SPLITS, snapshots)],
        }
        case_set = await self._post_created(
            f'/improvement-contexts/{EXPERIMENT}/case-sets', case_set_body, 'case_set'
        )
        bundle_body = {
            'event_key': 'e2e-bundle-create',
            'revision_ids': [self.fixture.target['revision_id']],
        }
        bundle = await self._post_created('/improvement-bundles', bundle_body, 'bundle')

        start_body = {
            'event_key': 'e2e-one-owner-start',
            'experiment_id': EXPERIMENT,
            'contract_id': contract['contract_id'],
            'case_set_id': case_set['case_set_id'],
            'case_id': 'qualification',
            'base_bundle_id': bundle['bundle_id'],
            'candidate_bundle_id': bundle['bundle_id'],
            'variant': 'baseline',
            'repeat': 1,
            'timeout_seconds': 300,
            'expected_context_generation': context['generation'],
        }
        trial_id = (await self._start(start_body))['trial_id']
        trials = TrialStore(self.assets)
        first_deadline = (await self._trial_row(trials, trial_id))['request']['deadline_at']
        row = await self._wait_until_settled(trials, trial_id)
        self.assertEqual(row['status'], 'completed', row)
        self.assertTrue(self.closed)
        self.assertEqual(self.execute_count, 1)

        # Reading the finished trial must not pull or refresh usage on the way.
        no_ingest = patch.object(
            UI, 'improvement_events', side_effect=AssertionError('Cold GET cannot ingest usage')
        )
        no_refresh = patch.object(
            UI, 'refresh', side_effect=AssertionError('Cold GET cannot refresh'), create=True
        )
        with no_ingest, no_refresh:
            view = (await self._call('GET', '/improvement-trials/' + trial_id))['trial']
            await self._call('GET', '/improvement-contexts/' + EXPERIMENT)
        usage = view['usage']
        self.assertEqual(
            view['evaluation']['criteria'],
            [{'id': 'shape', 'verdict': 'pass'}, {'id': 'business', 'verdict': 'unknown'}],
        )
        self.assertIn(view['verdict'], {'unknown', 'fail'})
        self.assertIn('unknown', {check['verdict'] for check in view['execution_checks']})
        self.assertEqual((usage['tokens_in'], usage['tokens_out']), (3, 2))
        self.assertEqual(usage['coverage']['status'], 'partial')
        self.assertIsNone(usage['requests'])
        self.assertFalse(usage['coverage']['requests_complete'])
        expected_selection = {
            'provider': 'anthropic-cli',
            'engine_id': 'claude-sdk',
            'model': 'sonnet',
            'reasoning': 'high',
        }
        self.assertEqual(view['selection'], expected_selection)

        # Replaying the start is idempotent; changing any field of it is a conflict.
        self.assertEqual((await self._start(start_body))['trial_id'], trial_id)
        replayed_row = await self._trial_row(trials, trial_id)
        self.assertEqual(replayed_row['request']['deadline_at'], first_deadline)
        self.assertEqual(self.execute_count, 1)
        await self._call(
            'POST', '/improvement-trials', status=409, json={**start_body, 'timeout_seconds': 299}
        )
        self.assertEqual(self.execute_count, 1)

        usage_lines = US._EVENTS_PATH.read_text(encoding='utf-8').splitlines()
        usage_events = [json.loads(line) for line in usage_lines]
        self.assertTrue(usage_events)
        for event in usage_events:
            self.assertEqual(event['execution']['execution_id'], 'improvement_trial:' + trial_id)
            self.assertEqual(event['execution']['attempt'], 1)
        self.assertTrue(any(event.get('event_kind') == 'cli_detail' for event in usage_events))
        booked = CallLedger(self.assets.store).get(row['attempts'][0]['call_id'])
        self.assertIsNotNone(booked['engine_at'])
        self.assertEqual(booked['status'], 'ok')
        self.assertEqual(self._scalar('SELECT COUNT(*) FROM agent_calls'), 1)
        self.assertEqual(self._scalar('SELECT COUNT(*) FROM improvement_qualification'), 1)

        # The owner settles the unknown business check and asks for a fresh evaluation.
        attempt_path = f'/improvement-trials/{trial_id}/attempts/1'
        decision_body = {
            'event_key': 'e2e-owner-decision',
            'criterion_id': 'business',
            'verdict': 'pass',
            'output_hash': view['artifact_hash'],
            'contract_hash': view['contract_hash'],
            'expected_generation': view['generation'],
        }
        decided = (await self._call('POST', attempt_path + '/owner-decisions', json=decision_body))[
            'trial'
        ]
        reevaluate_body = {
            'event_key': 'e2e-owner-reevaluate',
            'expected_generation': decided['generation'],
        }
        reevaluated = (
            await self._call('POST', attempt_path + '/reevaluate', json=reevaluate_body)
        )['trial']
        self.assertEqual(reevaluated['evaluation']['business_verdict'], 'pass')
        self.assertIn(reevaluated['verdict'], {'fail', 'unknown'})
        self.assertEqual(self.execute_count, 1)

        # A finished trial cannot be cancelled; recovery, foreign reads and revoke behave.
        cancel_body = {
            'event_key': 'e2e-terminal-cancel',
            'expected_generation': reevaluated['generation'],
        }
        await self._call(
            'POST', f'/improvement-trials/{trial_id}/cancel', status=409, json=cancel_body
        )
        await self._call(
            'POST', '/improvement-trials/recover', json={'event_key': 'e2e-owner-recovery'}
        )
        other_brain = self.f.root / 'foreign-brain'
        other_brain.mkdir()
        await self._call('GET', '/improvement-trials/' + trial_id, brain=other_brain, status=403)
        revoke_body = {
            'event_key': 'e2e-context-revoke',
            'expected_generation': context['generation'],
        }
        await self._call(
            'POST', '/improvement-contexts/' + EXPERIMENT + '/revoke', json=revoke_body
        )

        # After shutdown nothing is left running, leased or reserved.
        await self.main._shutdown_improvement_trials()
        live_service = self.main._IMPROVEMENT_TRIAL_SERVICE
        self.assertFalse(live_service.tasks._tasks)
        self.assertFalse(live_service._operations)
        self.assertEqual(self.execute_count, 1)
        self.assertGreaterEqual(self.verify_count, 2)
        self.assertEqual(
            self._scalar("SELECT COUNT(*) FROM agent_calls WHERE status IN ('reserved','running')"),
            0,
        )
        self.assertEqual(
            self._scalar(
                'SELECT COUNT(*) FROM improvement_trial_attempts WHERE lease_token IS NOT NULL'
            ),
            0,
        )


if __name__ == '__main__':
    unittest.main()
