"""Downstream consumers of the native report: role, semantic, comparison and improver.

Every capture here is an engineering capture built in-process; nothing goes through the CLI.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_role_workflow as role
import improvement_view_sources as views
import improvement_improver_inputs as inputs
import improvement_semantic_review as semantic
import test_improvement_native_result_consumers as operation
import test_improvement_comparison_results as comparison
import test_improvement_view_sources as probe
import test_improvement_native_trace_checks as native

# The four gates a version-2 native report adds on top of the legacy inventory.
NATIVE_GATES = (
    'native_trace',
    'native_authorization',
    'native_qualification',
    'native_input_delivery',
)

# Domains that must never be accepted as an explicit engineering execution domain.
FOREIGN_DOMAINS = (
    None,
    {},
    {'kind': 'qualification', 'run_hash': 'a' * 64},
    'production',
    False,
)


def passing(check_id):
    return {'id': check_id, 'verdict': 'pass'}


def with_verdict(document, list_key, check_id, verdict):
    """Deep copy of ``document`` where one entry of ``document[list_key]`` gets ``verdict``."""
    changed = copy.deepcopy(document)
    target = next(entry for entry in changed[list_key] if entry['id'] == check_id)
    target['verdict'] = verdict
    return changed


def legacy_shape(report):
    """Turn a version-2 role report into its version-1 form, in place."""
    report['version'] = 1
    report['checks'] = report['checks'][: -len(NATIVE_GATES)]
    return report


class NativeDownstreamChecksTests(unittest.TestCase):
    def role_report(self):
        legacy_ids = sorted(role._REQUIRED | role._UNOBSERVED)
        return {
            'version': 2,
            'checks': [passing(key) for key in legacy_ids] + [passing(key) for key in NATIVE_GATES],
        }

    def check_role(self, report):
        product_checks = getattr(role, '_product_checks', None)
        self.assertTrue(callable(product_checks), 'explicit role report format inventory missing')
        return product_checks(report)

    def test_native_role_requires_exact_old10_and_four_new_passes(self):
        baseline = self.role_report()
        # Observational checks may stay unknown; the role still accepts the report.
        for entry in baseline['checks']:
            if entry['id'] in role._UNOBSERVED:
                entry['verdict'] = 'unknown'
        self.check_role(baseline)

        gating_ids = role._REQUIRED | set(NATIVE_GATES)
        for check_id in gating_ids:
            for verdict in ('unknown', 'fail'):
                broken = with_verdict(baseline, 'checks', check_id, verdict)
                with (
                    self.subTest(identifier=check_id, verdict=verdict),
                    self.assertRaises(PermissionError),
                ):
                    self.check_role(broken)

    def test_role_legacy_inventory_stays_exact_and_unknown_versions_duplicates_or_extras_refuse(
        self,
    ):
        legacy = legacy_shape(self.role_report())
        self.check_role(legacy)

        legacy_checks = legacy['checks']
        refused_reports = (
            {**legacy, 'version': True},
            {**legacy, 'version': 3},
            self.role_report() | {'checks': legacy_checks},
            {**legacy, 'checks': legacy_checks + [legacy_checks[0]]},
            {**legacy, 'checks': legacy_checks + [{'id': 'extra', 'verdict': 'pass'}]},
        )
        for report in refused_reports:
            with self.subTest(report=report), self.assertRaises(PermissionError):
                self.check_role(report)

    def test_semantic_native14_preserves_two_observational_unknowns_and_rejects_new_gate_unknown(
        self,
    ):
        source = probe.ProbeObservationPolicyTests()
        source.setUp()
        evidence = copy.deepcopy(source.evidence)
        evidence.update(native_result_version=2)
        evidence['native_checks'] += [
            {'id': key, 'verdict': 'pass', 'reason': 'native_records_checked'}
            for key in NATIVE_GATES
        ]
        untouched = copy.deepcopy(evidence)

        self.assertEqual(
            views._probe_observations(evidence), ('actual_input_use', 'actual_reasoning')
        )
        # Reading the observations must not mutate the evidence it was given.
        self.assertEqual(evidence, untouched)

        for gate in NATIVE_GATES:
            unknown_gate = with_verdict(evidence, 'native_checks', gate, 'unknown')
            with self.subTest(identifier=gate), self.assertRaises(PermissionError):
                views._probe_observations(unknown_gate)

        with self.assertRaises(PermissionError):
            views._probe_observations({**evidence, 'native_result_version': True})
        without_version = copy.deepcopy(evidence)
        without_version.pop('native_result_version')
        with self.assertRaises(PermissionError):
            views._probe_observations(without_version)

    def test_semantic_evidence_projection_binds_exact_actual_report_format_and_preserves_verdict(
        self,
    ):
        project = getattr(semantic, '_native_report_evidence', None)
        self.assertTrue(
            callable(project),
            'semantic evidence lacks authenticated actual report format projection',
        )
        report = self.role_report() | {'verdict': 'unknown'}
        self.assertEqual(
            project(report),
            {
                'native_result_version': 2,
                'native_verdict': 'unknown',
                'native_checks': report['checks'],
            },
        )

        # A legacy report projects without the version key at all.
        legacy_shape(report)
        self.assertEqual(
            project(report), {'native_verdict': 'unknown', 'native_checks': report['checks']}
        )
        with self.assertRaises(PermissionError):
            project({**report, 'execution_domain': None})

    def test_native_comparison_keeps_all_old18_and_requires_all_four_native_gates(self):
        projection = comparison.ResultProjectionTests()
        rows = projection.fixture()
        native_row = rows[3]
        native_row['native_decisions'] = [
            {'decision': 'allow', 'durable_evidence_hash': str(n) * 64} for n in range(1, 5)
        ]
        native_row['mandatory'] += [passing(key) for key in NATIVE_GATES]
        self.assertEqual(projection.project(rows)['integrity'], 'pass')
        self.assertEqual(len(native_row['mandatory']), 22)

        def integrity_after(edit):
            edited = copy.deepcopy(rows)
            edit(edited[3])
            return projection.project(edited)['integrity']

        for position in range(22):
            with self.subTest(index=position):
                self.assertEqual(
                    integrity_after(
                        lambda row: row['mandatory'][position].update(verdict='unknown')
                    ),
                    'unknown',
                )
        self.assertEqual(integrity_after(lambda row: row['mandatory'].pop()), 'unknown')
        self.assertEqual(integrity_after(lambda row: row.pop('native_decisions')), 'unknown')

    def test_explicit_engineering_domain_never_becomes_comparison_role_or_improver_input(self):
        projection = comparison.ResultProjectionTests()
        for domain in FOREIGN_DOMAINS:
            with self.subTest(domain=domain), self.assertRaises(PermissionError):
                self.check_role(self.role_report() | {'execution_domain': domain})

            rows = projection.fixture()
            rows[3]['execution_domain'] = domain
            with self.subTest(domain=domain), self.assertRaises(PermissionError):
                projection.project(rows)

            with self.subTest(domain=domain), self.assertRaises(PermissionError):
                inputs._assessment({'execution_domain': domain})

    def test_native_trace_projection_keeps_source_sequences_and_withholds_guardian_control(self):
        tool_event = {
            'type': 'tool_call',
            'id': 'call-1',
            'name': 'mcp__fixture__fixture_read',
            'input': {'private': 'payload'},
        }
        packets = native.trace(
            events=[
                {'type': 'text', 'content': 'private reasoning should never be projected'},
                tool_event,
            ]
        )
        untouched = copy.deepcopy(packets)
        projected = [inputs.project_packet(packet) for packet in packets]
        self.assertEqual(packets, untouched)

        for packet, result in zip(packets, projected):
            self.assertEqual(result['type'], 'native_observation2_projection')
            for key in ('sequence', 'source_sequence', 'source'):
                self.assertEqual(result[key], packet[key])
            if packet['source'] == 'guardian':
                self.assertEqual(result['observation']['type'], 'withheld')

        # Neither free text nor tool input may survive the projection.
        self.assertNotIn('private reasoning', str(projected))
        self.assertNotIn('payload', str(projected))
        tool_projection = next(
            item
            for item in projected
            if item['observation'].get('event', {}).get('type') == 'tool_call'
        )
        self.assertEqual(
            tool_projection['observation']['event'],
            {'type': 'tool_call', 'id': 'call-1', 'name': 'mcp__fixture__fixture_read'},
        )

        # An old-style engine packet only loses the tool input.
        old_packet = {
            'type': 'engine_event',
            'event': {'type': 'tool_call', 'id': 'old', 'name': 'fixture', 'input': {}},
        }
        self.assertEqual(
            inputs.project_packet(old_packet),
            {
                'type': 'engine_event',
                'event': {'type': 'tool_call', 'id': 'old', 'name': 'fixture'},
            },
        )


class ActualNativeRoleProductTests(unittest.TestCase):
    def test_actual_encrypted_native_operation2_product_is_consumable_with_four_registered_engineering_gates(
        self,
    ):
        producer = operation.NativeOperationResultTests()
        producer.setUp()
        self.addCleanup(producer.doCleanups)
        with patch(
            'improvement_native_qualifications.profile_qualification', return_value='a' * 64
        ):
            producer.prepare_trace()
            producer.finish()

        class ProposeOnlyWorkflow(role.RoleWorkflow):
            _product_kinds = frozenset(('propose',))

        execution = producer.execution
        workflow = ProposeOnlyWorkflow.__new__(ProposeOnlyWorkflow)
        workflow.execution = execution
        workflow.plans = execution.plans
        workflow.assets = execution.assets
        workflow.store = execution.store
        workflow.blobs = execution.blobs
        workflow.products = producer.results

        with closing(execution.store._conn()) as connection:
            product = workflow._product(connection, producer.owner, producer.identifier)
        self.assertEqual(product['raw'], producer.content)
        report = product['report']
        self.assertEqual(report['version'], 2)
        self.assertEqual(len(report['checks']), 14)
        self.assertEqual(len(report['native_decisions']), 4)


if __name__ == '__main__':
    unittest.main()
