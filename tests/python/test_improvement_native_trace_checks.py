"""Consistency of native trace records, checked on synthetic captures only.

No native process or provider is touched. Several other suites import the capture
builders from here (``trace``, ``delivery``, ``query_policy``, ``TOOLS``, ``PURPOSES``,
``G`` and ``trace_checks``), so those names and the bytes they build are fixed.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib
import subprocess
import unittest

from improvement_store import _hash, _json
import test_improvement_native_observation as G

try:
    trace_checks = importlib.import_module('improvement_native_trace_checks')
except ModuleNotFoundError as error:
    if error.name != 'improvement_native_trace_checks':
        raise
    trace_checks = None

PURPOSES = ('adapter_version', 'auth_status', 'sdk_version', 'query')
TOOLS = ['mcp__fixture__fixture_read', 'mcp__skill__skill_asset_read']
SYSTEM_PROMPT = 'system\r\n日本語'
USER_PROMPT = 'user\r\n日本語'
SCRATCH = 'C:\\scratch\\attempt'
READY_CAPABILITY = 'd' * 64
PREFLIGHT_ARGV = {
    'adapter_version': ['--version'],
    'auth_status': ['auth', 'status', '--json'],
    'sdk_version': ['-v'],
}
IDENTITY_KEYS = {
    'trial': ('trial_id', 'attempt', 'input_hash'),
    'operation': ('operation_id', 'attempt', 'role', 'purpose', 'input_hash'),
}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def pin():
    return {
        'version': 1,
        'provider': 'anthropic-cli',
        'engine_id': 'claude-sdk',
        'model': 'selected-model',
        'reasoning': 'high',
        'cli_path': 'C:\\selected\\claude.exe',
        'cli_hash': 'b' * 64,
        'cli_version': '2.1.309',
        'sdk_version': '0.2.116',
        'profile_version': 'engineering',
        'profile_hash': 'e' * 64,
    }


def _identity(kind, workspace):
    return {key: workspace[key] for key in IDENTITY_KEYS[kind]}


def _allow(_joined):
    return {'decision': 'allow', 'durable_evidence_hash': 'a' * 64}


def query_policy(kind, configuration, workspace, system_prompt):
    trial = kind == 'trial'
    policy = {'version': 2}
    for key in ('cli_path', 'model', 'reasoning'):
        policy[key] = configuration[key]
    policy.update(
        prompt_hash=sha(system_prompt),
        cwd=workspace['path'],
        tools=TOOLS if trial else TOOLS[:1],
        tool_policy='pinned_skill' if trial else 'fixture_only',
    )
    return policy


def _query_consistency(kind, configuration, policy):
    """The extra argument-consistency fields only the query dispatch carries."""
    servers = ('fixture', 'skill') if kind == 'trial' else ('fixture',)
    mcp = {'mcpServers': {name: {'type': 'sdk', 'name': name} for name in servers}}
    copied = ('model', 'reasoning', 'prompt_hash', 'tools', 'tool_policy')
    unknown = ('os_boundary', 'image', 'provider_acceptance', 'internal_reasoning')
    return {
        'version': 2,
        'verdict': 'pass',
        'basis': 'query_argument_consistency',
        **{key: policy[key] for key in copied},
        'cli_path_hash': sha(configuration['cli_path']),
        'settings_hash': _hash({'fastMode': False, 'disableAllHooks': True}),
        'mcp_config_hash': _hash(mcp),
        'expected_hash': _hash(policy),
        'coverage': dict.fromkeys(unknown, 'unknown'),
    }


def dispatch(purpose, kind, configuration, workspace, system_prompt):
    from improvement_native_protocol import _ENV_FIXED, _ENV_PATHS

    environment = dict.fromkeys(_ENV_PATHS, 'engineering-private-path')
    environment.update(_ENV_FIXED)
    consistency = {
        'version': 1,
        'argv_hash': 'a' * 64,
        'command_line_hash': 'c' * 64,
        'cwd_hash': sha(workspace['path']),
        'creationflags': 0x08000006,
    }
    if purpose == 'query':
        # The SDK adds its own variables, so the query environment hash differs.
        environment.update(
            CLAUDE_CODE_ENTRYPOINT='sdk-py',
            CLAUDE_AGENT_SDK_VERSION=configuration['sdk_version'],
            PWD=workspace['path'],
        )
        policy = query_policy(kind, configuration, workspace, system_prompt)
        consistency.update(_query_consistency(kind, configuration, policy))
    else:
        argv = [configuration['cli_path'], *PREFLIGHT_ARGV[purpose]]
        consistency['argv_hash'] = _hash(argv)
        consistency['command_line_hash'] = sha(subprocess.list2cmdline(argv))
    return {
        'version': 1,
        'purpose': purpose,
        'basis': 'native_argument_consistency',
        'argument_consistency': consistency,
        'environment_hash': _hash(environment),
        'source_policy_hash': configuration['profile_hash'],
    }


def _image(index, purpose, configuration, anchor):
    """Guardian image observation for one invocation, hashed the way the parent does."""
    invocation = G.invocations()[index]
    body = G.image()['body']
    body.update(
        purpose=purpose,
        nonce=invocation['nonce'],
        native_pid=500 + index,
        native_birth=600 + index,
        native_tid=700 + index,
        native_thread_birth=800 + index,
    )
    for side in ('selected', 'actual'):
        body['comparison'][side]['sha256'] = configuration['cli_hash']
    material = {key: anchor[key] for key in ('launch_nonce', 'worker_pid', 'worker_birth')}
    material.update(
        {key: value for key, value in body.items() if key not in ('type', 'observation_hash')}
    )
    body['observation_hash'] = hashlib.sha256(G.canonical(material, ascii=True)).hexdigest()
    return body


class _Sequencer:
    """Collects packets with one global sequence and a per-source counter."""

    def __init__(self):
        self.packets = []
        self.per_source = {'guardian': 0, 'worker': 0}

    def add(self, source, body):
        self.per_source[source] += 1
        packet = G.packet(
            copy.deepcopy(body),
            sequence=len(self.packets) + 1,
            source=source,
            source_sequence=self.per_source[source],
        )
        self.packets.append(packet)
        return packet


def trace(
    kind='trial', workspace=None, configuration=None, events=None, system_prompt=SYSTEM_PROMPT
):
    workspace = workspace or {**G.receipt(kind), 'path': SCRATCH}
    configuration = configuration or pin()
    identity = _identity(kind, workspace)
    out = _Sequencer()
    out.add('guardian', G.offer()['body'])
    out.add('guardian', {'type': 'stdio_sealed', 'all_data_pipes_closed': True})
    out.add('worker', {'type': 'endpoints_adopted'})
    for index, purpose in enumerate(PURPOSES):
        image = _image(index, purpose, configuration, out.packets[0])
        # The guardian deliberately publishes the image before the worker's dispatch.
        out.add('guardian', image)
        selected = dispatch(purpose, kind, configuration, workspace, system_prompt)
        out.add(
            'worker',
            {
                'type': 'dispatch_observed',
                'purpose': purpose,
                'nonce': image['nonce'],
                'native_pid': image['native_pid'],
                'native_birth': image['native_birth'],
                'dispatch_hash': _hash(selected),
                'dispatch': selected,
            },
        )
        if index == 1:
            out.add(
                'worker', {'type': 'worker_ready', **identity, 'capability_hash': READY_CAPABILITY}
            )
    out.add('worker', {'type': 'engine_start_requested', **identity})
    for event in events or []:
        out.add('worker', {'type': 'engine_event', **identity, 'event': event})
    complete = {'type': 'worker_complete', **identity, 'tool_denials': []}
    if kind == 'trial':
        complete['fixture_events'] = []
    out.add('worker', complete)
    drained = {
        'type': 'drained',
        'root_terminal': True,
        'debug_exit': True,
        'job_active': 0,
        'guards_closed': True,
        'reason': 'completed',
    }
    out.add('guardian', drained)
    return out.packets


def _dispatches(packets, purpose=None):
    """Bodies of dispatch_observed packets, optionally only one purpose."""
    return [
        packet['body']
        for packet in packets
        if packet['body']['type'] == 'dispatch_observed'
        and (purpose is None or packet['body']['purpose'] == purpose)
    ]


def delivery(kind, workspace, packets, user_prompt=USER_PROMPT, data_hash='c' * 64):
    from improvement_native_profile import _frame

    query = _dispatches(packets, 'query')[0]
    unknown = ('native_read_ack', 'provider_acceptance', 'comprehension')
    return {
        'version': 1,
        'basis': 'qualified_original_stdin_write',
        'kind': kind,
        'identity': _identity(kind, workspace),
        'data_hash': data_hash,
        'user_prompt_hash': sha(user_prompt),
        'user_frame_hash': sha(_frame(user_prompt)),
        'write_nonce': '9' * 64,
        'wire_session_id': 'default',
        'native_pid': query['native_pid'],
        'native_birth': query['native_birth'],
        'dispatch_nonce': query['nonce'],
        'dispatch_hash': query['dispatch_hash'],
        'coverage': {
            'stdin': 'completed_original_stream_write',
            **dict.fromkeys(unknown, 'unknown'),
        },
    }


def _verdict(checks, name):
    return next(row for row in checks if row['id'] == name)['verdict']


def _renumber(packets):
    """Close the gaps left by dropped packets in both sequence counters."""
    per_source = {'guardian': 0, 'worker': 0}
    for number, packet in enumerate(packets, 1):
        per_source[packet['source']] += 1
        packet.update(sequence=number, source_sequence=per_source[packet['source']])
    return packets


def _rehash(body):
    body['dispatch_hash'] = _hash(body['dispatch'])


class NativeTraceChecksTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(trace_checks, 'independent native trace consumer missing')
        self.workspace = {**G.receipt(), 'path': SCRATCH}
        self.packets = trace()

    def check(self, packets=None, reader=_allow):
        return trace_checks.validate_native_trace(
            self.packets if packets is None else packets,
            kind='trial',
            receipt=self.workspace,
            pin=pin(),
            capability_hash=READY_CAPABILITY,
            system_prompt=SYSTEM_PROMPT,
            user_prompt=USER_PROMPT,
            data_hash='c' * 64,
            read_decision=reader,
        )

    def _refuses(self, packets):
        with self.assertRaises(ValueError):
            self.check(packets)

    def test_complete_trace_joins_actual_source_sequences_and_keeps_unknown_qualification(self):
        result = self.check()
        self.assertEqual(len(result['joins']), 4)
        image_sequences = [
            packet['source_sequence']
            for packet in self.packets
            if packet['body']['type'] == 'image_observed'
        ]
        self.assertEqual([join['image']['sequence'] for join in result['joins']], image_sequences)
        self.assertEqual(result['worker_bodies'][0], {'type': 'endpoints_adopted'})
        self.assertEqual(_verdict(result['checks'], 'native_qualification'), 'unknown')
        # Emptying the returned list must not empty what a fresh check returns.
        result['worker_bodies'].clear()
        self.assertTrue(self.check()['worker_bodies'])

    def test_missing_denied_or_unread_decision_never_becomes_native_gate_pass(self):
        def deny(_joined):
            return {'decision': 'deny', 'durable_evidence_hash': 'a' * 64}

        for reader in (None, deny):
            checks = self.check(reader=reader)['checks']
            self.assertNotEqual(_verdict(checks, 'native_authorization'), 'pass')

        def unreadable(_joined):
            raise PermissionError('missing')

        with self.assertRaises(PermissionError):
            self.check(reader=unreadable)

    def test_global_source_incarnation_replay_and_version_mix_refuse(self):
        edits = (
            (2, 'source_sequence', 7),
            (3, 'worker_birth', 401),
            (4, 'sequence', 2),
            (4, 'version', 1),
        )
        for position, field, value in edits:
            packets = copy.deepcopy(self.packets)
            packets[position][field] = value
            with self.subTest(key=field):
                self._refuses(packets)

    def test_startup_and_terminal_gates_refuse_missing_seal_ready_complete_or_drain(self):
        gates = ('stdio_sealed', 'endpoints_adopted', 'worker_ready', 'worker_complete', 'drained')
        for gate in gates:
            kept = [copy.deepcopy(p) for p in self.packets if p['body']['type'] != gate]
            with self.subTest(kind=gate):
                self._refuses(_renumber(kept))

    def test_foreign_image_dispatch_and_query_pin_drift_refuse_even_rehashed(self):
        drifts = (
            ('model', 'foreign'),
            ('reasoning', 'medium'),
            ('prompt_hash', 'f' * 64),
            ('expected_hash', 'f' * 64),
        )
        for field, value in drifts:
            packets = copy.deepcopy(self.packets)
            query = _dispatches(packets, 'query')[0]
            query['dispatch']['argument_consistency'][field] = value
            _rehash(query)
            with self.subTest(key=field):
                self._refuses(packets)
        packets = copy.deepcopy(self.packets)
        _dispatches(packets)[0]['native_birth'] += 1
        self._refuses(packets)

    def test_input_delivery_requires_matching_query_incarnation_not_a_consistent_foreign_write(
        self,
    ):
        proof = delivery('trial', self.workspace, self.packets)
        receipt_event = {
            'type': 'installation_receipt',
            'receipt': {'native_input_delivery': proof},
        }
        checks = self.check(trace(events=[receipt_event]))['checks']
        self.assertEqual(_verdict(checks, 'native_input_delivery'), 'pass')
        # Same proof, but pointing at a different native incarnation.
        proof['native_birth'] += 1
        self._refuses(trace(events=[receipt_event]))

    def test_consistent_wrong_source_policy_cannot_replace_selected_profile_pin(self):
        packets = copy.deepcopy(self.packets)
        for body in _dispatches(packets):
            body['dispatch']['source_policy_hash'] = 'f' * 64
            _rehash(body)
        self._refuses(packets)

    def test_sdk_query_environment_hash_may_differ_from_frozen_preflight_environment(self):
        hashes = [body['dispatch']['environment_hash'] for body in _dispatches(self.packets)]
        self.assertEqual(len(set(hashes[:3])), 1)
        self.assertNotEqual(hashes[0], hashes[3])
        row = next(item for item in self.check()['checks'] if item['id'] == 'native_trace')
        self.assertEqual(row['verdict'], 'pass')
        evidence = row['evidence']
        self.assertEqual(evidence['query_environment_relation'], 'unknown')
        self.assertEqual(
            evidence['query_environment_required_basis'],
            'qualified_parent_frozen_environment_check',
        )

    def test_first_three_environment_hash_mismatch_is_still_refused(self):
        packets = copy.deepcopy(self.packets)
        preflight = _dispatches(packets, 'sdk_version')[0]
        preflight['dispatch']['environment_hash'] = 'f' * 64
        _rehash(preflight)
        self._refuses(packets)


def _event_of_type(packets, kind):
    return next(
        packet['body']['event']
        for packet in packets
        if packet['body'].get('event', {}).get('type') == kind
    )


def _lineage(arm_hash):
    return {
        'version': 1,
        'context_id': 'context-a',
        'definition_hash': 'd' * 64,
        'comparison_id': 'comparison-a',
        'comparison_hash': 'e' * 64,
        'matrix_hash': 'f' * 64,
        'arm_ordinal': 1,
        'arm_hash': arm_hash,
        'candidate_id': 'candidate-a',
        'pair_id': '1' * 64,
        'cell_position': 0,
    }


def _native_read_events(tool, args, observation, response):
    """tool_call, broker observation and tool_result for one brokered asset read."""
    session = {'session_id': 'session-1'}
    return [
        {'type': 'tool_call', 'id': 'native-read', 'name': tool, 'input': args, **session},
        {'type': 'trial_read_broker_observation', 'observation': observation, **session},
        {
            'type': 'tool_result',
            'id': 'native-read',
            'content': [{'type': 'text', 'text': _json(response)}],
            'is_error': None,
            'native_is_error': None,
            **session,
        },
    ]


class TrialFourConsumerTests(unittest.TestCase):
    def records(self):
        from test_improvement_trial_checks import TrialChecksTests
        from improvement_sandbox import _effective_hash, trial_system_prompt
        from improvement_read_outcome_broker import PinnedReadOutcomeBroker
        from improvement_read_outcome_proof import correlate_read_outcomes

        record = TrialChecksTests()
        record.setUp()
        manifest, request, workspace = record.manifest, record.request, record.workspace
        view = {'view_id': 'view-a', 'view_hash': 'a' * 64, 'binding_hash': 'b' * 64}
        manifest.update(version=4, effective_view=view)
        request.update(
            version=4, view=view, lineage=_lineage(request['pins']['candidate_bundle_hash'])
        )
        configuration = pin()
        config_hash = _hash(configuration)
        request['engine_config'] = configuration
        request['pins']['engine_config_hash'] = manifest['engine_config_hash'] = config_hash
        workspace.update(input_hash=_hash(manifest), effective_hash=_effective_hash(manifest))
        system_prompt = trial_system_prompt(manifest)
        receipt = record.receipt
        receipt.update(
            version=4,
            effective_view=view,
            input_hash=workspace['input_hash'],
            effective_hash=workspace['effective_hash'],
            engine_config_hash=config_hash,
            expected_system_prompt_hash=sha(system_prompt),
            system_prompt_hash=sha(system_prompt),
            tool_inventory_hash=_hash(TOOLS),
            observed_tool_inventory_hash=_hash(TOOLS),
            actual_models=[configuration['model']],
        )
        receipt['requested'] = {
            key: configuration[key] for key in ('provider', 'model', 'reasoning')
        }
        receipt['asset_revisions'][0]['observed_use'] = 'observed'
        events = record.events
        events[0]['data']['tools'] = TOOLS
        events[1]['model'] = configuration['model']
        events[-1]['actual_models'] = [configuration['model']]
        broker = PinnedReadOutcomeBroker(manifest, **_identity('trial', workspace))
        asset = manifest['assets'][0]
        args = {
            'view_id': view['view_id'],
            'view_hash': view['view_hash'],
            'asset_id': asset['id'],
            'content_hash': asset['hash'],
        }
        response = broker.read(TOOLS[1], args)
        events[2:2] = _native_read_events(TOOLS[1], args, broker.observations[-1], response)
        receipt['read_outcome_proofs'] = correlate_read_outcomes(manifest, workspace, events)[
            'proofs'
        ]
        record.rebuild_packets(fixture=[])
        fixtures = manifest['case']['fixtures']
        prompt = _json(
            {
                'task': manifest['case']['task'],
                'fixtures': [
                    {key: item[key] for key in ('snapshot_id', 'source')} for item in fixtures
                ],
            }
        )
        packets = trace(
            workspace=workspace,
            configuration=configuration,
            events=events,
            system_prompt=system_prompt,
        )
        # The profile capability is pinned both by worker_ready and by the receipt.
        ready = next(p['body'] for p in packets if p['body']['type'] == 'worker_ready')
        ready['capability_hash'] = record.capability
        receipt['native_input_delivery'] = delivery(
            'trial', workspace, packets, prompt, workspace['input_hash']
        )
        installed = _event_of_type(packets, 'installation_receipt')
        installed.update(receipt=copy.deepcopy(receipt), hash=_hash(receipt))
        return record, packets

    def _invariants(self, record, packets, **extra):
        from improvement_trial_checks import execution_invariants

        return execution_invariants(
            record.request,
            record.manifest,
            record.workspace,
            packets,
            record.capability,
            contract=record.contract,
            **extra,
        )

    def test_actual_trial_checks_consume_four_raw_read_outcomes_without_rewriting_optional_error(
        self,
    ):
        record, packets = self.records()
        rows = self._invariants(record, packets, read_decision=_allow)
        checks = {row['id']: row for row in rows}
        passing = (
            'worker_protocol',
            'installation',
            'asset_observed_use',
            'native_input_delivery',
            'completion',
        )
        for name in passing:
            self.assertEqual(checks[name]['verdict'], 'pass', checks)
        for name in ('actual_reasoning', 'native_qualification'):
            self.assertEqual(checks[name]['verdict'], 'unknown')
        self.assertIs(_event_of_type(packets, 'tool_result')['is_error'], None)

    def test_manifest_four_legacy_worker_envelope_cannot_pass_without_native_guards(self):
        record, _ = self.records()
        rows = self._invariants(record, record.packets)
        self.assertTrue(any(row['verdict'] == 'fail' for row in rows))

    def test_receipt_four_summary_cannot_replace_contradictory_raw_native_outcome(self):
        record, packets = self.records()
        result_event = _event_of_type(packets, 'tool_result')
        result_event['is_error'] = result_event['native_is_error'] = True
        rows = self._invariants(record, packets, read_decision=_allow)
        checks = {row['id']: row for row in rows}
        self.assertEqual(checks['asset_observed_use']['verdict'], 'fail')
        self.assertIs(result_event['native_is_error'], True)


if __name__ == '__main__':
    unittest.main()
