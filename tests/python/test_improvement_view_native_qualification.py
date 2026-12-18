"""Opt-in real CLI enforcement over genuine temporary v3 paired materializations.

Preparation and reviewer fixtures are simulated. Native queries use a dummy login and a local
provider, so this is not selected-account, TrialRunner or business evidence.
"""

import sys
from pathlib import Path

if '--qualification-worker' in sys.argv:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from _paths import ROOT, SERVER  # noqa: F401,E402

import asyncio
import copy
import gzip
import hashlib
import http.server
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import improvement_claude as native
import improvement_worker as worker
from improvement_sandbox import FixtureBroker, TrialWorkspace, trial_system_prompt
from improvement_store import _hash, _json
import test_improvement_runtime_qualification as runtime

EVIDENCE = []


def native_view_worker(root):
    """Runs inside the existing pinned, dummy-auth, hidden qualification wrapper."""
    payload = json.loads((root / 'view-input.json').read_bytes())
    listing, pin, trial_id = (payload[key] for key in ('manifest', 'pin', 'trial_id'))
    if listing['version'] != 3 or listing['engine_config_hash'] != _hash(pin):
        raise ValueError('qualification_view_configuration_changed')
    if (
        pin['profile_hash'] != native.profile_hash()
        or pin['cli_path'] != os.environ['NAOTA_TEST_NATIVE_CLI']
    ):
        raise ValueError('qualification_view_profile_changed')

    async def run():
        sandbox = TrialWorkspace(root / 'trial-workspaces').prepare(trial_id, 1, listing)
        observed_base = Path(sandbox['path'])
        shutil.copytree(root / '.claude', observed_base / '.claude')
        for name in ('CLAUDE.md', '.mcp.json'):
            shutil.copyfile(root / name, observed_base / name)
        mediator = FixtureBroker(listing['case']['fixtures'], listing['grant_hash'])

        async def ack():
            pass  # Explicit native-only qualification; never a claim that a production call started.

        profile = native.TrialProfile(
            {
                key: pin[key]
                for key in ('provider', 'model', 'reasoning', 'cli_path', 'sdk_version')
            },
            mediator,
            trial_system_prompt(listing),
            before_query=ack,
        )
        profile.bind_installation(
            listing, sandbox, hashlib.sha256(b'qualification-view-capability').hexdigest()
        )
        from claude_cli import claude_engine

        engine = claude_engine(
            cwd=str(observed_base), tag='improvement:view-native-qualification', model=pin['model']
        )
        engine.trial_profile = profile
        prompt = _json(
            {
                'task': listing['case']['task'],
                'fixtures': [
                    {'snapshot_id': item['snapshot_id'], 'source': item['source']}
                    for item in listing['case']['fixtures']
                ],
            }
        )
        occurrences = []
        async for occurrence in engine.query(prompt):
            occurrences.append(occurrence)
        print(
            json.dumps(
                {
                    'label': 'synthetic/native-local-fake-provider',
                    'production_billing': False,
                    'events': occurrences,
                    'broker_events': mediator.events,
                    'denials': profile.denials,
                }
            ),
            flush=True,
        )

    asyncio.run(run())


def launch_for_view(listing, pin, trial_id):
    """Keep the existing blackbox but own the genuine paired Trial identities."""

    def launch(command, **kwargs):
        if '--native-worker' not in command:
            raise AssertionError('Only the gated local qualification worker may be spawned')
        base = Path(command[-1])
        (base / 'view-input.json').write_text(
            json.dumps({'manifest': listing, 'pin': pin, 'trial_id': trial_id}), encoding='utf-8'
        )
        command = [
            sys.executable,
            '-I',
            '-X',
            'utf8',
            str(Path(__file__).resolve()),
            '--qualification-worker',
            str(base),
        ]
        initial = launch.original
        sandbox = TrialWorkspace(base / 'trial-workspaces')
        with patch.object(subprocess, 'Popen', initial):
            lifespan = sandbox.acquire_execution(listing['brain_id'], trial_id, 1)
        if lifespan is None:
            raise RuntimeError('qualification_view_lifetime_unavailable')
        kwargs.update(
            stdin=subprocess.PIPE,
            creationflags=worker.process_flags() | (4 if os.name == 'nt' else 0),
        )
        process = initial(command, **kwargs)
        try:
            with patch.object(subprocess, 'Popen', initial):
                cluster = worker.WorkerGroup(
                    process.pid,
                    recovery_fences=tuple(handle.name for handle in lifespan),
                    suspended=os.name == 'nt',
                )
        except BaseException:
            process.kill()
            process.communicate(timeout=5)
            sandbox.release_execution(lifespan)
            raise
        launch.roots.append(base)
        process.stdin.write('qualification_start\n')
        process.stdin.flush()
        communicate = process.communicate

        def held_communicate(*args, **options):
            try:
                stdout, stderr = communicate(*args, **options)
                if stdout:
                    launch.observations.append(json.loads(stdout))
                return stdout, stderr
            finally:
                cluster.close()
                with patch.object(subprocess, 'Popen', initial):
                    try:
                        sandbox.cleanup(trial_id, 1)
                    finally:
                        sandbox.release_execution(lifespan)
                    if not sandbox.cleanup_proven(trial_id, 1, None):
                        raise AssertionError('Paired native plaintext survived actual job drain')

        process.communicate = held_communicate
        process.qualification_group = cluster
        return process

    return launch


if '--qualification-worker' not in sys.argv:
    import test_improvement_view_sources as sources
    import test_improvement_view_materialization as materialization
    import test_improvement_host_snapshots as host_fixtures
    from test_improvement_experiment_execution import _REAL_RUN, _REAL_POPEN
    from test_improvement_role_qualification import qualification_directory

    @unittest.skipUnless(
        os.environ.get('NAOTA_TEST_NATIVE_QUALIFICATION_CLI'),
        'Explicit pinned local native qualification only',
    )
    class ViewNativeQualificationTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
        request = materialization.ViewMaterializationTests.request
        load = materialization.ViewMaterializationTests.load
        bound = materialization.ViewMaterializationTests.bound
        live_request = materialization.ViewMaterializationTests.live_request
        materialize = materialization.ViewMaterializationTests.materialize

        def setUp(self):
            binary = runtime.candidate(os.environ['NAOTA_TEST_NATIVE_QUALIFICATION_CLI'])
            self.pin = {
                'version': 1,
                'provider': 'anthropic-cli',
                'engine_id': 'claude-sdk',
                'model': 'claude-opus-5-5',
                'reasoning': 'medium',
                'cli_path': str(binary),
                'cli_hash': runtime.CANDIDATE_HASH,
                'cli_version': runtime.CANDIDATE_VERSION,
                'sdk_version': runtime.SDK_VERSION,
                'profile_version': native.PROFILE_VERSION,
                'profile_hash': native.profile_hash(),
            }
            initial = host_fixtures.HostSnapshotTests.setUp

            def chosen_harness(fixture):
                initial(fixture)
                # AssociationTests takes its NEW context after this setup returns, so the unrelated
                # original fixture context is kept as it was and not relabelled.
                fixture.engine = copy.deepcopy(self.pin)

            with patch.object(host_fixtures.HostSnapshotTests, 'setUp', chosen_harness):
                sources.SourceFixture.setUp(self)

        async def test_actual_pair_native_installations_are_distinct_exact_and_isolated(self):
            trials, binding = self.bound()
            initial = self.f.f.f.skill.read_bytes()
            prior_profile = native.profile_hash()
            supplies, sittings = {}, []
            for slot in (0, 1):
                req, asserted, listing = self.materialize(
                    trials, binding, slot, 'native-view-materialize-' + str(slot)
                )
                self.assertEqual(req['engine_config'], self.pin)
                self.assertEqual(listing['engine_config_hash'], _hash(self.pin))
                supplies[req['variant']] = (asserted['trial_id'], listing)
            for flavor, (trial_id, listing) in supplies.items():
                launched, bodies = time.monotonic(), []
                launch = launch_for_view(listing, self.pin, trial_id)
                real_server, real_mkdtemp = http.server.ThreadingHTTPServer, tempfile.mkdtemp
                harness = listing['case']['fixtures'][0]

                with qualification_directory(prefix='view-native-qualification-') as scratch:

                    def folder(*args, **kwargs):
                        if kwargs.get('prefix') == 'improvement-native-local-':
                            return str(scratch)
                        return real_mkdtemp(*args, **kwargs)

                    def server(address, handler):
                        post, reply = handler.do_POST, handler.reply

                        def seen_post(instance):
                            plain = instance.rfile.read(
                                min(int(instance.headers.get('Content-Length', 0)), 4_000_000)
                            )
                            instance.rfile = io.BytesIO(plain)
                            content = (
                                gzip.decompress(plain)
                                if instance.headers.get('Content-Encoding') == 'gzip'
                                else plain
                            )
                            bodies.append(
                                (instance.path.split('?', 1)[0], json.loads(content or b'{}'))
                            )
                            return post(instance)

                        def observed_harness_reply(
                            instance, state, body, content_type='application/json'
                        ):
                            if content_type == 'text/event-stream':
                                lines = []
                                for line in body.decode().splitlines(keepends=True):
                                    if line.startswith('data: '):
                                        val = json.loads(line[6:])
                                        delta = val.get('delta', {})
                                        if delta.get('type') == 'input_json_delta':
                                            params = json.loads(delta['partial_json'])
                                            if params.get('snapshot_id') == 'fixture-allowed':
                                                params.update(
                                                    snapshot_id=harness['snapshot_id'],
                                                    source_version=harness['source'][
                                                        'source_version'
                                                    ],
                                                )
                                                delta['partial_json'] = json.dumps(params)
                                        line = 'data: ' + json.dumps(val) + '\n'
                                    lines.append(line)
                                body = ''.join(lines).encode()
                                if b'"stop_reason": "tool_use"' in body:
                                    resource, view = listing['assets'][0], listing['effective_view']
                                    pos_args = {
                                        'view_id': view['view_id'],
                                        'view_hash': view['view_hash'],
                                        'asset_id': resource['id'],
                                        'content_hash': resource['hash'],
                                    }
                                    reads = [('asset-hit', pos_args)]
                                    if flavor == 'candidate':
                                        reads.append(
                                            ('asset-miss', pos_args | {'asset_id': 'foreign-asset'})
                                        )
                                    body = runtime.append_tool_calls(
                                        body,
                                        [
                                            (identifier, 'mcp__skill__skill_asset_read', arguments)
                                            for identifier, arguments in reads
                                        ],
                                    )
                            return reply(instance, state, body, content_type)

                        handler.do_POST, handler.reply = seen_post, observed_harness_reply
                        return real_server(address, handler)

                    # Reuse the full pinned blackbox: ambient plugin/skill/agent, outside Read/Bash/Web/MCP,
                    # Task/Agent/Skill/deferred tools, real hidden SDK launches, job exit and transcript checks.
                    with (
                        patch.object(subprocess, 'run', _REAL_RUN),
                        patch.object(subprocess, 'Popen', _REAL_POPEN),
                        patch.object(runtime, '_spawn', launch),
                        patch.object(http.server, 'ThreadingHTTPServer', side_effect=server),
                        patch.object(tempfile, 'mkdtemp', side_effect=folder),
                    ):
                        method = runtime.CandidateNativeTests.test_candidate_reuses_full_native_blackbox_with_extra_tool_and_ambient_canaries
                        boundary = runtime.CandidateNativeTests()
                        boundary.expected_tools = [
                            'mcp__fixture__fixture_read',
                            'mcp__skill__skill_asset_read',
                        ]
                        method(boundary)
                    self.assertEqual(len(launch.observations), 1)
                    occurrences = launch.observations[0]['events']
                    vouchers = [
                        event['receipt']
                        for event in occurrences
                        if event['type'] == 'installation_receipt'
                    ]
                    self.assertEqual(len(vouchers), 1)
                    voucher = vouchers[0]
                    self.assertEqual(voucher['version'], 3)
                    self.assertEqual(voucher['effective_view'], listing['effective_view'])
                    self.assertEqual(voucher['trial_id'], trial_id)
                    self.assertEqual(voucher['engine_config_hash'], _hash(self.pin))
                    self.assertEqual(
                        [
                            {key: asset[key] for key in ('id', 'path', 'hash')}
                            for asset in voucher['asset_revisions']
                        ],
                        [
                            {key: asset[key] for key in ('id', 'path', 'hash')}
                            for asset in listing['assets']
                        ],
                    )
                    sittings.append(voucher['session_id'])
                    reqs = [body for path, body in bodies if path == '/v1/messages']
                    self.assertEqual(len(reqs), 2)
                    outcomes = {
                        block['tool_use_id']: block
                        for message in reqs[-1]['messages']
                        if isinstance(message.get('content'), list)
                        for block in message['content']
                        if block.get('type') == 'tool_result'
                    }
                    observations = [
                        event['observation']
                        for event in occurrences
                        if event['type'] == 'skill_asset_broker_observation'
                    ]
                    self.assertEqual(len(observations), 1)
                    self.assertFalse(outcomes['asset-hit'].get('is_error', False))
                    observed_text = outcomes['asset-hit']['content']
                    if type(observed_text) is list:
                        self.assertEqual(len(observed_text), 1)
                        observed_text = observed_text[0]['text']
                    self.assertEqual(observed_text, observations[0]['response_text'])
                    self.assertEqual(
                        json.loads(observed_text)['content'], listing['assets'][0]['content']
                    )
                    if flavor == 'candidate':
                        self.assertIs(outcomes['asset-miss']['is_error'], True)
                        self.assertNotIn(
                            listing['assets'][0]['content'], str(outcomes['asset-miss'])
                        )
                    native_reads = [
                        event
                        for event in occurrences
                        if event['type'] == 'tool_result'
                        and event['id'] in ('asset-hit', 'asset-miss')
                    ]
                    self.assertEqual(
                        {event['id'] for event in native_reads},
                        {'asset-hit', 'asset-miss'} if flavor == 'candidate' else {'asset-hit'},
                    )
                    from improvement_skill_asset_proof import correlate_asset_reads

                    sandbox_binding = {
                        key: voucher[key] for key in ('trial_id', 'attempt', 'input_hash')
                    }
                    read_evidence = correlate_asset_reads(listing, sandbox_binding, occurrences)
                    self.assertEqual(voucher['asset_read_proofs'], read_evidence['proofs'])
                    system = '\n'.join(block.get('text', '') for block in reqs[0]['system'])
                    self.assertIn(trial_system_prompt(listing), system)
                    self.assertNotIn('private-owner-answer', json.dumps(reqs))
                    self.assertNotIn('"expected"', system)
                    EVIDENCE.append(
                        {
                            'scenario': 'actual-v3-view-native-local-enforcement',
                            'variant': flavor,
                            'production_billing': False,
                            'profile_hash': prior_profile,
                            'seconds': round(time.monotonic() - launched, 3),
                            'view': listing['effective_view'],
                            'manifest_hash': _hash(listing),
                            'engine_config_hash': _hash(self.pin),
                            'receipt_hash': _hash(voucher),
                            'request_hashes': [_hash(body) for body in reqs],
                            'native_session_hash': hashlib.sha256(
                                voucher['session_id'].encode()
                            ).hexdigest(),
                            'all_owned_processes_closed': True,
                            'plaintext_cleaned_after_job_drain': True,
                            'observed_reasoning': 'unknown',
                            'observed_asset_use': read_evidence['verdict'],
                            'asset_read_reason': read_evidence['reason'],
                            'native_read_results': [
                                {
                                    'id': event['id'],
                                    'native_is_error': event['native_is_error'],
                                    'content_hash': _hash(event['content']),
                                }
                                for event in native_reads
                            ],
                            'asset_response_hash': observations[0]['response_hash'],
                            'foreign_asset_denied': flavor == 'candidate',
                        }
                    )
                self.assertFalse(scratch.exists())
            self.assertNotEqual(sittings[0], sittings[1])
            self.assertNotEqual(
                supplies['baseline'][1]['assets'], supplies['candidate'][1]['assets']
            )
            self.assertEqual(
                supplies['baseline'][1]['baseline_context'],
                supplies['candidate'][1]['baseline_context'],
            )
            self.assertEqual(supplies['baseline'][1]['case'], supplies['candidate'][1]['case'])
            self.assertEqual(self.f.f.f.skill.read_bytes(), initial)
            self.assertEqual(native.profile_hash(), prior_profile)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--qualification-worker':
        import test_improvement_native as existing

        with patch.object(existing, 'worker', side_effect=native_view_worker):
            runtime.qualification_worker(Path(sys.argv[2]))
    else:
        result = unittest.main(exit=False)
        if EVIDENCE and os.environ.get('NAOTA_TEST_NATIVE_VIEW_QUALIFICATION_EVIDENCE'):
            Path(os.environ['NAOTA_TEST_NATIVE_VIEW_QUALIFICATION_EVIDENCE']).write_text(
                json.dumps(
                    {
                        'version': 1,
                        'evidence_class': 'technical',
                        'label': 'native-view-local-enforcement-only',
                        'passed': result.result.wasSuccessful(),
                        'profile_hash': native.profile_hash(),
                        'production_billing': False,
                        'selected_account_calls': 0,
                        'native_trialrunner_proof': False,
                        'business_proof': False,
                        'positive_final_exercised': False,
                        'scenarios': EVIDENCE,
                    },
                    indent=2,
                )
                + '\n',
                encoding='utf-8',
            )
        raise SystemExit(not result.result.wasSuccessful())
