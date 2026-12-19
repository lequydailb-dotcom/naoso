"""Opt-in check that the real CLI enforces genuine, temporary v3 paired materializations.

The preparation and reviewer fixtures are simulated, and every native query runs with
dummy credentials against a local provider. Nothing here proves the selected account,
the TrialRunner or any business outcome.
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

PIN_PROFILE_KEYS = ('provider', 'model', 'reasoning', 'cli_path', 'sdk_version')
REVISION_KEYS = ('id', 'path', 'hash')
WORKSPACE_BINDING_KEYS = ('trial_id', 'attempt', 'input_hash')
ASSET_READ_TOOL = 'mcp__skill__skill_asset_read'
MAX_BODY_BYTES = 4_000_000


def _pin_matches_this_host(pin):
    """The pinned profile hash and CLI path must still be the ones in effect here."""
    return (
        pin['profile_hash'] == native.profile_hash()
        and pin['cli_path'] == os.environ['NAOTA_TEST_NATIVE_CLI']
    )


def _copy_qualification_config(source_root, workspace_root):
    shutil.copytree(source_root / '.claude', workspace_root / '.claude')
    for name in ('CLAUDE.md', '.mcp.json'):
        shutil.copyfile(source_root / name, workspace_root / name)


def _fixture_prompt(manifest):
    case = manifest['case']
    fixtures = [
        {'snapshot_id': item['snapshot_id'], 'source': item['source']} for item in case['fixtures']
    ]
    return _json({'task': case['task'], 'fixtures': fixtures})


def native_view_worker(run_root):
    """Runs inside the existing pinned, dummy-auth, hidden qualification wrapper."""
    view_payload = json.loads((run_root / 'view-input.json').read_bytes())
    manifest = view_payload['manifest']
    pin = view_payload['pin']
    trial_id = view_payload['trial_id']
    if manifest['version'] != 3 or manifest['engine_config_hash'] != _hash(pin):
        raise ValueError('qualification_view_configuration_changed')
    if not _pin_matches_this_host(pin):
        raise ValueError('qualification_view_profile_changed')

    async def query_once():
        trial_workspace = TrialWorkspace(run_root / 'trial-workspaces').prepare(
            trial_id, 1, manifest
        )
        workspace_root = Path(trial_workspace['path'])
        _copy_qualification_config(run_root, workspace_root)
        broker = FixtureBroker(manifest['case']['fixtures'], manifest['grant_hash'])

        async def acknowledge_query():
            # Qualification only: this is never a production call-start claim.
            pass

        profile = native.TrialProfile(
            {key: pin[key] for key in PIN_PROFILE_KEYS},
            broker,
            trial_system_prompt(manifest),
            before_query=acknowledge_query,
        )
        capability = hashlib.sha256(b'qualification-view-capability').hexdigest()
        profile.bind_installation(manifest, trial_workspace, capability)
        from claude_cli import claude_engine

        engine = claude_engine(
            cwd=str(workspace_root),
            tag='improvement:view-native-qualification',
            model=pin['model'],
        )
        engine.trial_profile = profile
        collected = []
        async for event in engine.query(_fixture_prompt(manifest)):
            collected.append(event)
        report = {
            'label': 'synthetic/native-local-fake-provider',
            'production_billing': False,
            'events': collected,
            'broker_events': broker.events,
            'denials': profile.denials,
        }
        print(json.dumps(report), flush=True)

    asyncio.run(query_once())


def spawn_for_view(manifest, pin, trial_id):
    """Reuse the existing blackbox while owning the real paired Trial identities.

    The qualification harness sets ``original``, ``roots`` and ``observations`` on the
    returned function before it is called.
    """

    def spawn_view_worker(command, **kwargs):
        if '--native-worker' not in command:
            raise AssertionError('Only the gated local qualification worker may be spawned')
        run_root = Path(command[-1])
        view_input = {'manifest': manifest, 'pin': pin, 'trial_id': trial_id}
        (run_root / 'view-input.json').write_text(json.dumps(view_input), encoding='utf-8')
        worker_command = [
            sys.executable,
            '-I',
            '-X',
            'utf8',
            str(Path(__file__).resolve()),
            '--qualification-worker',
            str(run_root),
        ]
        real_popen = spawn_view_worker.original
        trial_workspace = TrialWorkspace(run_root / 'trial-workspaces')
        with patch.object(subprocess, 'Popen', real_popen):
            fences = trial_workspace.acquire_execution(manifest['brain_id'], trial_id, 1)
        if fences is None:
            raise RuntimeError('qualification_view_lifetime_unavailable')
        suspend_flag = 4 if os.name == 'nt' else 0
        kwargs.update(
            stdin=subprocess.PIPE,
            creationflags=worker.process_flags() | suspend_flag,
        )
        worker_process = real_popen(worker_command, **kwargs)
        try:
            with patch.object(subprocess, 'Popen', real_popen):
                group = worker.WorkerGroup(
                    worker_process.pid,
                    recovery_fences=tuple(handle.name for handle in fences),
                    suspended=os.name == 'nt',
                )
        except BaseException:
            worker_process.kill()
            worker_process.communicate(timeout=5)
            trial_workspace.release_execution(fences)
            raise
        spawn_view_worker.roots.append(run_root)
        worker_process.stdin.write('qualification_start\n')
        worker_process.stdin.flush()
        plain_communicate = worker_process.communicate

        def communicate_then_drain(*args, **options):
            # Whatever happens, close the job group and prove the plaintext is gone.
            try:
                stdout, stderr = plain_communicate(*args, **options)
                if stdout:
                    spawn_view_worker.observations.append(json.loads(stdout))
                return stdout, stderr
            finally:
                group.close()
                with patch.object(subprocess, 'Popen', real_popen):
                    try:
                        trial_workspace.cleanup(trial_id, 1)
                    finally:
                        trial_workspace.release_execution(fences)
                    if not trial_workspace.cleanup_proven(trial_id, 1, None):
                        raise AssertionError('Paired native plaintext survived actual job drain')

        worker_process.communicate = communicate_then_drain
        worker_process.qualification_group = group
        return worker_process

    return spawn_view_worker


def _point_fixture_reads_at(stream_body, fixture_entry):
    """Rewrite tool input deltas that ask for the placeholder fixture to the real one."""
    rewritten = []
    for stream_line in stream_body.decode().splitlines(keepends=True):
        if stream_line.startswith('data: '):
            event = json.loads(stream_line[6:])
            input_delta = event.get('delta', {})
            if input_delta.get('type') == 'input_json_delta':
                tool_arguments = json.loads(input_delta['partial_json'])
                if tool_arguments.get('snapshot_id') == 'fixture-allowed':
                    tool_arguments.update(
                        snapshot_id=fixture_entry['snapshot_id'],
                        source_version=fixture_entry['source']['source_version'],
                    )
                    input_delta['partial_json'] = json.dumps(tool_arguments)
            stream_line = 'data: ' + json.dumps(event) + '\n'
        rewritten.append(stream_line)
    return ''.join(rewritten).encode()


def _asset_read_calls(manifest, arm_variant):
    """One read of the installed asset, plus a foreign asset read for the candidate."""
    primary = manifest['assets'][0]
    view = manifest['effective_view']
    tool_arguments = {
        'view_id': view['view_id'],
        'view_hash': view['view_hash'],
        'asset_id': primary['id'],
        'content_hash': primary['hash'],
    }
    asset_reads = [('asset-hit', tool_arguments)]
    if arm_variant == 'candidate':
        asset_reads.append(('asset-miss', tool_arguments | {'asset_id': 'foreign-asset'}))
    return [(call_id, ASSET_READ_TOOL, call_args) for call_id, call_args in asset_reads]


def _recording_server_factory(real_server, recorded, manifest, arm_variant):
    """Wrap the local provider so request bodies are recorded and replies are steered."""
    fixture_entry = manifest['case']['fixtures'][0]

    def build(address, handler):
        real_post = handler.do_POST
        real_reply = handler.reply

        def record_post(handler_instance):
            length = min(int(handler_instance.headers.get('Content-Length', 0)), MAX_BODY_BYTES)
            raw = handler_instance.rfile.read(length)
            handler_instance.rfile = io.BytesIO(raw)
            if handler_instance.headers.get('Content-Encoding') == 'gzip':
                decoded = gzip.decompress(raw)
            else:
                decoded = raw
            recorded.append((handler_instance.path.split('?', 1)[0], json.loads(decoded or b'{}')))
            return real_post(handler_instance)

        def steer_reply(handler_instance, status, body, content_type='application/json'):
            if content_type == 'text/event-stream':
                body = _point_fixture_reads_at(body, fixture_entry)
                if b'"stop_reason": "tool_use"' in body:
                    body = runtime.append_tool_calls(body, _asset_read_calls(manifest, arm_variant))
            return real_reply(handler_instance, status, body, content_type)

        handler.do_POST = record_post
        handler.reply = steer_reply
        return real_server(address, handler)

    return build


def _tool_results_by_id(request_body):
    return {
        block['tool_use_id']: block
        for message in request_body['messages']
        if isinstance(message.get('content'), list)
        for block in message['content']
        if block.get('type') == 'tool_result'
    }


def _events_of_type(stream_events, kind, field):
    return [event[field] for event in stream_events if event['type'] == kind]


def _revisions(assets):
    return [{key: asset[key] for key in REVISION_KEYS} for asset in assets]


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
            host_setup = host_fixtures.HostSnapshotTests.setUp

            def setup_with_pinned_engine(host_case):
                host_setup(host_case)
                # AssociationTests records its NEW context only after this returns, so the
                # unrelated original context is kept as is and only the engine is swapped.
                host_case.engine = copy.deepcopy(self.pin)

            with patch.object(host_fixtures.HostSnapshotTests, 'setUp', setup_with_pinned_engine):
                sources.SourceFixture.setUp(self)

        def run_blackbox(self, spawn_view_worker, server_factory, scratch):
            real_mkdtemp = tempfile.mkdtemp

            def scratch_for_native_local(*args, **kwargs):
                if kwargs.get('prefix') == 'improvement-native-local-':
                    return str(scratch)
                return real_mkdtemp(*args, **kwargs)

            # The pinned blackbox already covers ambient plugin, skill and agent canaries,
            # outside Read/Bash/Web/MCP, Task/Agent/Skill and deferred tools, the hidden SDK
            # launch, job exit and the transcript checks.
            with (
                patch.object(subprocess, 'run', _REAL_RUN),
                patch.object(subprocess, 'Popen', _REAL_POPEN),
                patch.object(runtime, '_spawn', spawn_view_worker),
                patch.object(http.server, 'ThreadingHTTPServer', side_effect=server_factory),
                patch.object(tempfile, 'mkdtemp', side_effect=scratch_for_native_local),
            ):
                blackbox = runtime.CandidateNativeTests.test_candidate_reuses_full_native_blackbox_with_extra_tool_and_ambient_canaries
                case = runtime.CandidateNativeTests()
                case.expected_tools = [
                    'mcp__fixture__fixture_read',
                    ASSET_READ_TOOL,
                ]
                blackbox(case)

        async def test_each_cell_gets_its_own_exact_isolated_native_install(self):
            trials, view_binding = self.bound()
            skill_bytes = self.f.f.f.skill.read_bytes()
            profile_before = native.profile_hash()
            pinned_hash = _hash(self.pin)
            materialized = {}
            session_ids = []
            for cell_index in (0, 1):
                event_key = 'native-view-materialize-' + str(cell_index)
                request, claimed, manifest = self.materialize(
                    trials, view_binding, cell_index, event_key
                )
                self.assertEqual(request['engine_config'], self.pin)
                self.assertEqual(manifest['engine_config_hash'], pinned_hash)
                materialized[request['variant']] = (claimed['trial_id'], manifest)

            for arm_variant, (trial_id, manifest) in materialized.items():
                started = time.monotonic()
                recorded = []
                spawn_view_worker = spawn_for_view(manifest, self.pin, trial_id)
                server_factory = _recording_server_factory(
                    http.server.ThreadingHTTPServer, recorded, manifest, arm_variant
                )

                with qualification_directory(prefix='view-native-qualification-') as scratch:
                    self.run_blackbox(spawn_view_worker, server_factory, scratch)
                    self.assertEqual(len(spawn_view_worker.observations), 1)
                    stream_events = spawn_view_worker.observations[0]['events']
                    install_receipts = _events_of_type(
                        stream_events, 'installation_receipt', 'receipt'
                    )
                    self.assertEqual(len(install_receipts), 1)
                    install_receipt = install_receipts[0]
                    self.assertEqual(install_receipt['version'], 3)
                    self.assertEqual(install_receipt['effective_view'], manifest['effective_view'])
                    self.assertEqual(install_receipt['trial_id'], trial_id)
                    self.assertEqual(install_receipt['engine_config_hash'], pinned_hash)
                    self.assertEqual(
                        _revisions(install_receipt['asset_revisions']),
                        _revisions(manifest['assets']),
                    )
                    session_ids.append(install_receipt['session_id'])

                    provider_requests = [body for path, body in recorded if path == '/v1/messages']
                    self.assertEqual(len(provider_requests), 2)
                    tool_results = _tool_results_by_id(provider_requests[-1])
                    broker_observations = _events_of_type(
                        stream_events, 'skill_asset_broker_observation', 'observation'
                    )
                    self.assertEqual(len(broker_observations), 1)
                    hit = tool_results['asset-hit']
                    self.assertFalse(hit.get('is_error', False))
                    hit_text = hit['content']
                    if type(hit_text) is list:
                        self.assertEqual(len(hit_text), 1)
                        hit_text = hit_text[0]['text']
                    self.assertEqual(hit_text, broker_observations[0]['response_text'])
                    installed_content = manifest['assets'][0]['content']
                    self.assertEqual(json.loads(hit_text)['content'], installed_content)
                    if arm_variant == 'candidate':
                        miss = tool_results['asset-miss']
                        self.assertIs(miss['is_error'], True)
                        self.assertNotIn(installed_content, str(miss))

                    native_reads = [
                        event
                        for event in stream_events
                        if event['type'] == 'tool_result'
                        and event['id'] in ('asset-hit', 'asset-miss')
                    ]
                    if arm_variant == 'candidate':
                        expected_read_ids = {'asset-hit', 'asset-miss'}
                    else:
                        expected_read_ids = {'asset-hit'}
                    self.assertEqual({event['id'] for event in native_reads}, expected_read_ids)
                    from improvement_skill_asset_proof import correlate_asset_reads

                    binding_fields = {key: install_receipt[key] for key in WORKSPACE_BINDING_KEYS}
                    read_proof = correlate_asset_reads(manifest, binding_fields, stream_events)
                    self.assertEqual(install_receipt['asset_read_proofs'], read_proof['proofs'])
                    system_text = '\n'.join(
                        block.get('text', '') for block in provider_requests[0]['system']
                    )
                    self.assertIn(trial_system_prompt(manifest), system_text)
                    self.assertNotIn('private-owner-answer', json.dumps(provider_requests))
                    self.assertNotIn('"expected"', system_text)

                    read_results = [
                        {
                            'id': event['id'],
                            'native_is_error': event['native_is_error'],
                            'content_hash': _hash(event['content']),
                        }
                        for event in native_reads
                    ]
                    session_hash = hashlib.sha256(
                        install_receipt['session_id'].encode()
                    ).hexdigest()
                    EVIDENCE.append(
                        {
                            'scenario': 'actual-v3-view-native-local-enforcement',
                            'variant': arm_variant,
                            'production_billing': False,
                            'profile_hash': profile_before,
                            'seconds': round(time.monotonic() - started, 3),
                            'view': manifest['effective_view'],
                            'manifest_hash': _hash(manifest),
                            'engine_config_hash': pinned_hash,
                            'receipt_hash': _hash(install_receipt),
                            'request_hashes': [_hash(body) for body in provider_requests],
                            'native_session_hash': session_hash,
                            'all_owned_processes_closed': True,
                            'plaintext_cleaned_after_job_drain': True,
                            'observed_reasoning': 'unknown',
                            'observed_asset_use': read_proof['verdict'],
                            'asset_read_reason': read_proof['reason'],
                            'native_read_results': read_results,
                            'asset_response_hash': broker_observations[0]['response_hash'],
                            'foreign_asset_denied': arm_variant == 'candidate',
                        }
                    )
                self.assertFalse(scratch.exists())

            baseline = materialized['baseline'][1]
            candidate = materialized['candidate'][1]
            self.assertNotEqual(session_ids[0], session_ids[1])
            self.assertNotEqual(baseline['assets'], candidate['assets'])
            self.assertEqual(baseline['baseline_context'], candidate['baseline_context'])
            self.assertEqual(baseline['case'], candidate['case'])
            self.assertEqual(self.f.f.f.skill.read_bytes(), skill_bytes)
            self.assertEqual(native.profile_hash(), profile_before)


def _write_evidence(passed):
    summary = {
        'version': 1,
        'evidence_class': 'technical',
        'label': 'native-view-local-enforcement-only',
        'passed': passed,
        'profile_hash': native.profile_hash(),
        'production_billing': False,
        'selected_account_calls': 0,
        'native_trialrunner_proof': False,
        'business_proof': False,
        'positive_final_exercised': False,
        'scenarios': EVIDENCE,
    }
    target = Path(os.environ['NAOTA_TEST_NATIVE_VIEW_QUALIFICATION_EVIDENCE'])
    target.write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--qualification-worker':
        import test_improvement_native as existing

        with patch.object(existing, 'worker', side_effect=native_view_worker):
            runtime.qualification_worker(Path(sys.argv[2]))
    else:
        result = unittest.main(exit=False)
        if EVIDENCE and os.environ.get('NAOTA_TEST_NATIVE_VIEW_QUALIFICATION_EVIDENCE'):
            _write_evidence(result.result.wasSuccessful())
        raise SystemExit(not result.result.wasSuccessful())
