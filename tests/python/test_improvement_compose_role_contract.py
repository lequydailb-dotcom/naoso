"""The composer role carried through the existing operation components, without dispatch.

The workspace and CallLedger controls below are synthetic and never executed. Nothing here
claims a compose consent service, native, account or model readiness, or a new bundle.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_ledger import CallLedger
import improvement_operation_protocol as protocol
import improvement_operation_profile as profile
import improvement_store as IM
import improvement_usage as usage
import usage_store
from resonance_store import GoalStore
import test_improvement_compose_protocol as compose
import test_improvement_operation_workspace as workspace

OPERATION_ID = 'operation-1'

# Historical request kinds: (kind, role, purpose, candidate_id, parent_id).
HISTORICAL_KINDS = (
    ('propose', 'improver', 'improve_propose', None, None),
    ('repair', 'improver', 'improve_propose', None, 'io_original'),
    ('semantic', 'semantic_reviewer', 'improve_evaluate', 'isc_original', None),
)


class ComposeRoleContractTests(unittest.TestCase):
    @staticmethod
    def request(data=None):
        hashed_input = {'task': 'schema control'} if data is None else data
        return {
            'version': 2,
            'experiment_id': 'experiment-one',
            'context_id': 'context-one',
            'definition_hash': 'd' * 64,
            'kind': 'compose',
            'role': 'composer',
            'purpose': 'improve_compose',
            'candidate_id': None,
            'parent_id': None,
            'input_hash': IM._hash(hashed_input),
            'compose_authorization_id': 'ica_explicit_consent',
        }

    def workspace_fixture(self):
        """Start the shared workspace fixture and insist its cleanup succeeds."""
        fixture = workspace.OperationWorkspaceTests()
        fixture.setUp()
        self.addCleanup(
            lambda: self.assertTrue(fixture.doCleanups(), 'Workspace fixture cleanup failed')
        )
        return fixture

    def prepare_receipt(self, area, materialization):
        receipt = area.prepare(OPERATION_ID, 1, materialization)
        self.addCleanup(area.cleanup_proven, OPERATION_ID, 1, receipt)
        return receipt

    def test_closed_new_compose_req_obj_requires_distinct_role_and_consent_identifier(self):
        valid = self.request()
        self.assertEqual(protocol.operation_request(valid), valid)

        overrides = (
            {'version': 1},
            {'version': True},
            {'role': 'improver'},
            {'purpose': 'improve_propose'},
            {'parent_id': 'io_repair'},
            {'candidate_id': 'isc_inherited'},
            {'compose_authorization_id': None},
            {'compose_authorization_id': '../foreign'},
            {'owner_ready': True},
        )
        rejected = [{**valid, **override} for override in overrides]
        without_consent = {
            key: value for key, value in valid.items() if key != 'compose_authorization_id'
        }
        rejected.append(without_consent)
        for candidate in rejected:
            with self.subTest(changed=candidate), self.assertRaises(ValueError):
                protocol.operation_request(candidate)

    def test_historical_requests_stay_closed_version_one_without_consent_or_role_upgrading(self):
        for kind, role, purpose, candidate_id, parent_id in HISTORICAL_KINDS:
            historical = self.request()
            del historical['compose_authorization_id']
            historical.update(
                version=1,
                kind=kind,
                role=role,
                purpose=purpose,
                candidate_id=candidate_id,
                parent_id=parent_id,
            )
            self.assertEqual(protocol.operation_request(historical), historical)
            # Neither a consent id nor version 2 may be grafted onto an old request.
            for upgrade in ({'compose_authorization_id': 'ica_hidden'}, {'version': 2}):
                with self.subTest(kind=kind, changes=upgrade), self.assertRaises(ValueError):
                    protocol.operation_request({**historical, **upgrade})

    def test_worker_envelope_binds_composer_purpose_input_and_operation_without_additional_authority(
        self,
    ):
        ready_packet = {
            'version': 1,
            'sequence': 1,
            'type': 'worker_ready',
            'operation_id': 'io_compose',
            'attempt': 1,
            'role': 'composer',
            'purpose': 'improve_compose',
            'input_hash': 'a' * 64,
            'capability_hash': 'c' * 64,
        }
        parsed, wire_text = protocol.operation_packet(ready_packet)
        self.assertEqual(parsed, ready_packet)
        self.assertEqual(json.loads(wire_text), ready_packet)

        tampered = (
            {'purpose': 'improve_propose'},
            {'role': 'improver'},
            {'attempt': 3},
            {'native_ready': True},
        )
        for override in tampered:
            with self.subTest(changes=override), self.assertRaises(ValueError):
                protocol.operation_packet({**ready_packet, **override})

    def test_actual_composer_work_area_keeps_input_and_receipt_identity_and_requires_native_format_two(
        self,
    ):
        fixture = self.workspace_fixture()
        materialization = workspace.materialization()
        materialization.update(version=2, request=self.request(materialization['data']))
        self.assertEqual(protocol.operation_materialization(materialization), materialization)
        with self.assertRaises(ValueError):
            protocol.operation_materialization({**materialization, 'version': 1})

        area = fixture.workspace()
        receipt = self.prepare_receipt(area, materialization)
        self.assertEqual((receipt['role'], receipt['purpose']), ('composer', 'improve_compose'))
        self.assertEqual(area.validate(receipt), materialization)
        # Preparing the same operation again hands back the identical receipt.
        self.assertEqual(area.prepare(OPERATION_ID, 1, materialization), receipt)
        with self.assertRaises((ValueError, PermissionError)):
            area.validate({**receipt, 'purpose': 'improve_propose'})

    def test_actual_profile_renders_unchanged_upstream_method_and_preserves_exact_authorized_projection(
        self,
    ):
        source = compose.ComposeProtocolTests()
        source.setUp()
        self.addCleanup(source.doCleanups)
        data = copy.deepcopy(source.data)
        manifest = {'version': 2, 'request': self.request(data), 'data': data}
        import improvement_harness2_compose as upstream

        with patch.object(upstream, 'compose_round', wraps=upstream.compose_round) as round_spy:
            prompt = json.loads(profile.operation_user_prompt(manifest))
        round_spy.assert_called_once()
        self.assertEqual(round_spy.call_args.kwargs, {'t': 1, 'k': 1})

        task = prompt['compose_task']
        self.assertEqual(prompt['request'], manifest['request'])
        self.assertEqual(task['evidence_projection'], data)
        self.assertEqual(task['output_contract']['candidate_limit'], 1)
        self.assertIn('checkpoint 1 of 1', task['upstream_method'])
        self.assertEqual(manifest['data'], data)

    def test_actual_legacy_worker_refuses_composer_before_verifier_engine_or_receipt(self):
        from improvement_operation_worker import run_request

        fixture = self.workspace_fixture()
        area = fixture.workspace()
        config_pin = {
            'version': 1,
            'provider': 'anthropic-cli',
            'engine_id': 'claude-sdk',
            'model': 'synthetic-unexecuted',
            'reasoning': 'medium',
            'cli_path': str(fixture.root / 'never-launch.exe'),
            'cli_hash': 'a' * 64,
            'cli_version': 'engineering',
            'sdk_version': '0.2.116',
            'profile_version': 'engineering',
            'profile_hash': 'b' * 64,
        }
        materialization = workspace.materialization()
        materialization.update(
            version=2,
            request=self.request(materialization['data']),
            engine_config_hash=IM._hash(config_pin),
        )
        receipt = self.prepare_receipt(area, materialization)

        # Every hook fails the test: the legacy worker must refuse before touching any of them.
        async def acknowledge():
            self.fail('Legacy composer reached ACK')

        async def emit(event):
            self.fail('Legacy composer emitted readiness')

        def forbidden_factory(*args, **kwargs):
            self.fail('Legacy composer reached verifier or engine factory')

        worker_request = {
            'version': 1,
            'config_pin': config_pin,
            'workspace_root': str(area.root),
            'receipt': receipt,
            'capability_hash': 'c' * 64,
        }
        with self.assertRaisesRegex(ValueError, 'operation_native_worker_required'):
            asyncio.run(
                run_request(
                    worker_request,
                    acknowledge,
                    emit,
                    adapter_factory=forbidden_factory,
                    engine_factory=forbidden_factory,
                )
            )

    def test_existing_ledger_reserves_composer_and_usage_keeps_actual_unobserved_attempt(self):
        with tempfile.TemporaryDirectory(prefix='compose-role-ledger-') as scratch:
            root = Path(scratch)
            ledger = CallLedger(GoalStore(root / 'resonance.sqlite3'))
            call_id = ledger.reserve(
                purpose='improve_compose',
                reason_ref='improvement_operation:io_compose:attempt:1',
                context_ref='improvement:experiment-one',
                mirror_ref='improvement_operation:io_compose',
                brain_id='brain-schema-control',
                obligation=True,
                attempt=1,
            )
            self.assertIsNotNone(call_id)
            self.assertIsNone(ledger.get(call_id)['engine_at'])
            self.assertTrue(ledger.mark_engine(call_id, 'synthetic_storage_fixture', 'unexecuted'))
            self.assertTrue(ledger.settle(call_id, 'ok'))
            # A settled call can no longer be refunded.
            self.assertFalse(ledger.refund(call_id))

            with patch.object(usage_store, '_PATH', root / 'usage.json'):
                self.assertEqual(
                    usage._operation_references('experiment-one', 'io_compose'),
                    ({('improvement_operation:io_compose', 1)}, ['resonance.sqlite3'], 0),
                )
                for experiment, operation in (
                    ('foreign-experiment', 'io_compose'),
                    ('experiment-one', 'foreign-operation'),
                ):
                    self.assertEqual(usage._operation_references(experiment, operation)[0], set())


if __name__ == '__main__':
    unittest.main()
