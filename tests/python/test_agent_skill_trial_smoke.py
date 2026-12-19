"""The developer smoke gates never discover auth and never query a model while these tests run."""

from _paths import ROOT, SERVER  # noqa: F401

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

SCRIPT = ROOT / 'tools' / 'run_agent_skill_trial_smoke.py'

# Loads the smoke script as module `smoke` inside a child interpreter. Each child script then
# receives its inputs as plain constants written ahead of this preamble.
CHILD_PREAMBLE = textwrap.dedent(
    """
    import importlib.util
    import json
    import sys
    from pathlib import Path

    _loader_spec = importlib.util.spec_from_file_location('smoke', SCRIPT_PATH)
    smoke = importlib.util.module_from_spec(_loader_spec)
    _loader_spec.loader.exec_module(smoke)
    """
)

# A model selection the stubs report as fine, plus the pin the dry run is expected to keep.
SELECTION_STUB = textwrap.dedent(
    """
    from types import SimpleNamespace

    def chosen_selection(path):
        return {
            'provider': 'anthropic-cli',
            'model': 'selected-model',
            'reasoning': 'medium',
            'auth_mode': 'subscription',
            'fast': False,
        }

    def pin_for(settings, cli):
        return {
            'model': 'selected-model',
            'reasoning': 'medium',
            'cli_hash': 'a' * 64,
            'profile_hash': 'b' * 64,
        }

    stub_selection = SimpleNamespace(read_selection=chosen_selection, create_pin=pin_for)
    """
)

# Shared by the synthetic run and the three recovery runs: parsed options, a full engine pin, a
# no-inference adapter that streams a scripted transcript, and a Popen guard that only lets the
# ACL helpers through. CANCEL_AFTER_START makes the adapter cancel right after the engine marker.
SYNTHETIC_FIXTURE = textwrap.dedent(
    """
    import asyncio
    import hashlib
    import subprocess
    from types import SimpleNamespace
    from unittest.mock import patch

    stub_options = SimpleNamespace(
        settings=Path(SETTINGS_PATH),
        cli=Path(CLI_PATH),
        output_root=Path(OUTPUT_ROOT),
        timeout_seconds=300,
        live=LIVE,
    )
    pin = {
        'version': 1,
        'provider': 'anthropic-cli',
        'engine_id': 'claude-sdk',
        'model': 'selected-model',
        'reasoning': 'medium',
        'cli_path': CLI_PATH,
        'cli_hash': 'a' * 64,
        'cli_version': 'synthetic',
        'sdk_version': 'synthetic',
        'profile_version': 'synthetic-no-inference',
        'profile_hash': 'b' * 64,
    }
    capability_hash = 'c' * 64
    artifact_text = '{"value":"alpha-3"}\\r\\n'
    transcript = [
        {
            'type': 'observation',
            'model': 'selected-model',
            'message_id': 'test-request',
            'session_id': 'test-native-session',
            'usage': {
                'input_tokens': 3,
                'output_tokens': 2,
                'cache_read_input_tokens': 0,
                'cache_creation_input_tokens': 0,
            },
        },
        {
            'type': 'artifact',
            'content': artifact_text,
            'hash': hashlib.sha256(artifact_text.encode()).hexdigest(),
        },
        {'type': 'terminal', 'subtype': 'success', 'is_error': False, 'artifact_status': 'observed'},
    ]


    class StubAdapter:
        def __init__(self, pin, *, workspace_root=None, before_engine_start=None):
            self.mark_engine_start = before_engine_start

        def verify(self):
            return {'supported': True, 'capability_hash': capability_hash}

        async def execute(self, request, workspace):
            identity = {name: workspace[name] for name in ('trial_id', 'attempt', 'input_hash')}

            def packet(sequence, kind, **fields):
                return {'version': 1, 'sequence': sequence, 'type': kind, **identity, **fields}

            yield packet(1, 'worker_ready', capability_hash=capability_hash)
            await self.mark_engine_start()
            yield packet(2, 'engine_start_requested')
            if CANCEL_AFTER_START:
                raise asyncio.CancelledError()
            for sequence, event in enumerate(transcript, 3):
                yield packet(sequence, 'engine_event', event=event)
            yield packet(6, 'worker_complete', fixture_events=[], tool_denials=[])


    real_popen = subprocess.Popen
    acl_helpers = {'whoami', 'whoami.exe', 'icacls', 'icacls.exe'}


    def no_engine(command, *args, **kwargs):
        if Path(command[0]).name.lower() not in acl_helpers:
            raise AssertionError('test adapter must not start an engine process')
        return real_popen(command, *args, **kwargs)
    """
)

# Calls _run_one directly with real encrypted stores and checks what lands on disk.
SYNTHETIC_RUN = textwrap.dedent(
    """
    import base64
    import sqlite3
    from cryptography.fernet import Fernet

    output_root = stub_options.output_root
    smoke._prepare_root(output_root)
    with patch('subprocess.Popen', side_effect=no_engine):
        report = smoke._run_one(
            stub_options,
            pin,
            {'supported': True, 'capability_hash': capability_hash},
            selected_engine=lambda: dict(pin),
            adapter_factory=StubAdapter,
            synthetic_no_inference=True,
        )
    trial = report['trial']
    assert trial['status'] == 'completed', report
    assert trial['variant'] == 'baseline' and trial['repeat'] == 1
    ledger = report['ledger']
    assert len(ledger) == 1 and ledger[0]['status'] == 'ok'
    assert report['usage']['tokens_in'] == 3 and report['usage']['tokens_out'] == 2
    assert report['case_counts'] == {'tuning': 1, 'qualification': 1, 'regression': 1}
    assert report['observed']['reasoning']['status'] == 'unknown'
    assert report['encryption']['codec'] == 'Fernet'

    secret = (output_root / 'private' / 'smoke.key').read_bytes()
    cipher = Fernet(secret)


    def open_blob(path):
        return cipher.decrypt(path.read_bytes()[4:])


    encrypted_files = list((output_root / 'state' / 'assets').rglob('*.enc'))
    assert encrypted_files
    assert all(path.read_bytes().startswith(b'enc:') for path in encrypted_files)
    assert any(open_blob(path).startswith(b'revision-v1:') for path in encrypted_files)
    assert not any(secret.decode() in str(section) for section in report.values())

    evidence = report['evidence']
    assert evidence['trace_count'] == 6
    verdict_fields = ('verdict', 'mandatory_verdict', 'business_verdict', 'reason')
    assert evidence['evaluation'] == dict(
        verdict='pass', mandatory_verdict='pass', business_verdict='pass', reason='evaluated'
    )
    assert evidence['verdict'] == 'unknown'
    checks = evidence['execution_checks']
    assert checks
    assert all(set(entry) == {'id', 'verdict', 'reason'} for entry in checks)
    assert any(entry['verdict'] == 'unknown' for entry in checks)

    wanted_stem = evidence['results'][0]['blob_hash']
    result_file = next(path for path in encrypted_files if path.stem == wanted_stem)
    stored = json.loads(base64.b64decode(open_blob(result_file).split(b':', 1)[1]))
    assert evidence['evaluation'] == {name: stored['evaluation'][name] for name in verdict_fields}
    assert checks == [
        {name: row[name] for name in ('id', 'verdict', 'reason')} for row in stored['mandatory']
    ]

    with sqlite3.connect(output_root / 'state' / 'resonance.sqlite3') as resonance:
        assert resonance.execute('SELECT COUNT(*) FROM goals').fetchone()[0] == 0
        qualified = resonance.execute('SELECT COUNT(*) FROM improvement_qualification')
        assert qualified.fetchone()[0] == 0
    assert not (output_root / 'state' / 'team.sqlite3').exists()
    assert report['production_context_coverage'] == 'unavailable'
    assert report['inference_attempted'] is False

    written = smoke._write_report(output_root, report)
    sealed = (output_root / 'report.json.enc').read_bytes()
    assert json.loads(cipher.decrypt(sealed[4:])) == json.loads(written)
    print(written)
    """
)

# Goes through smoke.main with a wrapped _run_one, then checks the standalone report survives.
RECOVERY_RUN = textwrap.dedent(
    """
    smoke.parser = lambda: SimpleNamespace(parse_args=lambda argv: stub_options)
    smoke._selection_module = lambda: SimpleNamespace(
        read_selection=lambda path: {
            'provider': 'anthropic-cli',
            'model': 'selected-model',
            'reasoning': 'medium',
            'auth_mode': 'subscription',
            'fast': False,
        },
        create_pin=lambda *args: dict(pin),
    )
    smoke._adapter_type = lambda: StubAdapter
    real_run_one = smoke._run_one


    def controlled_run(*args, **kwargs):
        kwargs['synthetic_no_inference'] = True
        return run_with_failure(*args, **kwargs)


    smoke._run_one = controlled_run
    with patch('subprocess.Popen', side_effect=no_engine):
        try:
            code = smoke.main([], _synthetic_no_inference=True)
        except (asyncio.CancelledError, KeyboardInterrupt):
            code = 'escaped'
    report_path = stub_options.output_root / 'report.json'
    assert report_path.is_file(), 'marked call escaped without a standalone report'
    report = json.loads(report_path.read_text(encoding='utf-8'))
    assert len(report['ledger']) == 1 and report['ledger'][0]['engine_at'] is not None
    assert report['engine_start_marked'] is True
    assert report['inference_kind'] == 'synthetic_no_inference'
    assert report['inference_attempted'] is False
    assert (stub_options.output_root / 'report.json.enc').is_file()
    assert 'PRIVATE SYNTHETIC FAILURE' not in json.dumps(report)
    """
)

# How each recovery scenario wraps the real _run_one, and what the saved report must then say.
FAILURE_WRAPPERS = {
    'cancel': """
def run_with_failure(*args, **kwargs):
    return real_run_one(*args, **kwargs)
""",
    'interrupt': """
def run_with_failure(*args, **kwargs):
    real_run_one(*args, **kwargs)
    raise KeyboardInterrupt()
""",
    'usage': """
def run_with_failure(*args, **kwargs):
    import improvement_usage

    def unavailable(*ignored):
        raise OSError('PRIVATE SYNTHETIC FAILURE')

    improvement_usage.trial_usage = unavailable
    return real_run_one(*args, **kwargs)
""",
}
RECOVERY_EXPECTATIONS = {
    'cancel': """
assert report['status'] == 'cancelled' and code == 130
assert report['trial']['status'] == 'unknown'
assert report['ledger'][0]['status'] == 'interrupted'
assert report['usage']['tokens_in'] is None and report['usage']['tokens_out'] is None
""",
    'interrupt': """
assert report['status'] == 'cancelled' and code == 130
assert report['trial']['status'] == 'completed'
assert report['ledger'][0]['status'] == 'ok'
assert report['usage']['tokens_in'] == 3 and report['usage']['tokens_out'] == 2
""",
    'usage': """
assert report['usage'] is None and report['recovery_coverage'] == 'usage_unavailable'
assert report['trial']['status'] == 'unknown'
assert report['ledger'][0]['status'] == 'interrupted'
""",
}


def windows_units(text):
    """Length of a path as the legacy Windows API counts it (UTF-16 code units)."""
    return len(text.encode('utf-16-le')) // 2


# Each test drives the smoke script in a separate interpreter against stubbed adapters, so real
# credentials are never looked up and no model ever receives a request.
class SmokeGateTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(SCRIPT.is_file(), 'Controlled synthetic feasibility smoke is missing')
        self.root = Path(tempfile.mkdtemp(prefix='trial-smoke-test-'))
        self.settings = self.root / 'settings.json'
        self.write_settings(
            {
                'main': {'provider': 'anthropic-cli', 'model': 'selected-model'},
                'reasoning': 'medium',
                'claude_auth': 'subscription',
                'fast': False,
            }
        )
        self.cli = self.root / 'unverified.exe'
        self.cli.write_bytes(b'not a verified executable')

    def write_settings(self, model_section):
        self.settings.write_text(json.dumps({'model': model_section}), encoding='utf-8')

    def flags(self, output_root=None):
        target = output_root or self.root / 'output'
        return [
            '--settings',
            str(self.settings),
            '--cli',
            str(self.cli),
            '--output-root',
            str(target),
        ]

    def run_script(self, *argv):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *argv], capture_output=True, text=True, timeout=30
        )

    def run_child(self, body, **constants):
        """Run `body` after the loader preamble and return the JSON the child printed."""
        constants['SCRIPT_PATH'] = str(SCRIPT)
        header = ''.join(f'{name} = {value!r}\n' for name, value in constants.items())
        proc = subprocess.run(
            [sys.executable, '-c', header + CHILD_PREAMBLE + body],
            capture_output=True,
            text=True,
            timeout=45,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def fixture_constants(self, *, live, cancel_after_start=False):
        return {
            'SETTINGS_PATH': str(self.settings),
            'CLI_PATH': str(self.cli),
            'OUTPUT_ROOT': str(self.root / 'synthetic'),
            'LIVE': live,
            'CANCEL_AFTER_START': cancel_after_start,
        }

    def run_recovery(self, scenario):
        body = (
            SYNTHETIC_FIXTURE
            + FAILURE_WRAPPERS[scenario]
            + RECOVERY_RUN
            + RECOVERY_EXPECTATIONS[scenario]
        )
        constants = self.fixture_constants(live=True, cancel_after_start=scenario == 'cancel')
        self.run_child(body, **constants)

    def test_unverified_binary_reports_unavailable_without_touching_auth_or_trials(self):
        proc = self.run_script(*self.flags())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report['status'], 'unavailable')
        self.assertFalse(report['inference_attempted'])
        self.assertIsNone(report['trial'])
        self.assertEqual(report['requested']['model'], 'selected-model')
        self.assertEqual(report['requested']['reasoning'], 'medium')
        self.assertFalse((self.root / 'output' / 'state' / 'resonance.sqlite3').exists())
        self.assertEqual(self.cli.read_bytes(), b'not a verified executable')

    def test_unknown_flags_and_relative_paths_are_refused(self):
        rejected_extras = (
            ['--model', 'override'],
            ['--reasoning', 'max'],
            ['--provider', 'fallback'],
            ['--fake'],
            ['--li'],
            ['--timeout-seconds', '301'],
            ['--timeout-seconds', '0'],
        )
        for extra in rejected_extras:
            with self.subTest(extra=extra):
                proc = self.run_script(*self.flags(), *extra)
                self.assertNotEqual(proc.returncode, 0)
        relative = self.flags()
        relative[1] = 'settings.json'
        self.assertNotEqual(self.run_script(*relative).returncode, 0)
        self.assertFalse((self.root / 'output').exists())

    def test_output_folder_that_already_exists_is_left_untouched(self):
        taken = self.root / 'existing'
        taken.mkdir()
        previous = taken / 'keep.txt'
        previous.write_text('owned history', encoding='utf-8')
        proc = self.run_script(*self.flags(taken))
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(previous.read_text(encoding='utf-8'), 'owned history')
        self.assertEqual(list(taken.iterdir()), [previous])

    def test_secret_looking_model_name_is_unavailable_and_kept_out_of_the_report(self):
        lookalike_key = 'sk-' + 'a' * 40
        self.write_settings(
            {'main': {'provider': 'anthropic-cli', 'model': lookalike_key}, 'reasoning': 'medium'}
        )
        proc = self.run_script(*self.flags())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)['status'], 'unavailable')
        self.assertNotIn(lookalike_key, proc.stdout)
        saved = (self.root / 'output' / 'report.json').read_text(encoding='utf-8')
        self.assertNotIn(lookalike_key, saved)

    @unittest.skipUnless(os.name == 'nt', 'Windows legacy path budget')
    def test_too_deep_output_root_stops_before_selection_and_verification(self):
        # A real developer run broke at exactly this depth. The legacy budget counts UTF-16 units,
        # so the folder below is padded until its full path is 153 units long.
        padding = 153 - windows_units(str(self.root)) - 1
        deep_root = self.root / ('x' * padding)
        self.assertEqual(windows_units(str(deep_root)), 153)
        body = textwrap.dedent(
            """
            def must_not_run(*args, **kwargs):
                raise AssertionError('deep output reached stub_selection or native verification')

            smoke._selection_module = must_not_run
            smoke._adapter_type = must_not_run
            code = smoke.main(ARGV)
            assert code == 2
            assert not Path(OUTPUT_ROOT).exists()
            """
        )
        report = self.run_child(body, ARGV=self.flags(deep_root), OUTPUT_ROOT=str(deep_root))
        self.assertEqual(report['reason'], 'smoke_output_path_too_long')
        self.assertFalse(report['engine_start_marked'])

    @unittest.skipUnless(os.name == 'nt', 'Windows UTF-16 path units')
    def test_path_budget_counts_astral_characters_as_two_units(self):
        body = textwrap.dedent(
            """
            emoji = chr(0x1F600)
            try:
                smoke._check_output_budget(Path('C:/' + emoji * 60))
            except ValueError as error:
                assert str(error) == 'smoke_output_path_too_long'
            else:
                raise AssertionError('UTF-16 path limit was counted as Unicode code points')
            print(json.dumps({'units': smoke._windows_units('x' + emoji)}))
            """
        )
        self.assertEqual(self.run_child(body)['units'], 3)

    def test_dry_run_keeps_the_pin_and_never_builds_the_auth_adapter(self):
        body = SELECTION_STUB + textwrap.dedent(
            """
            class StubAdapter:
                def __init__(self, *args, **kwargs):
                    raise AssertionError('dry-run constructed auth adapter')

            smoke._selection_module = lambda: stub_selection
            smoke._adapter_type = lambda: StubAdapter
            smoke.main(ARGV)
            """
        )
        report = self.run_child(body, ARGV=self.flags())
        self.assertEqual(report['status'], 'dry_run')
        self.assertEqual(report['pin']['reasoning'], 'medium')
        self.assertFalse(report['inference_attempted'])
        self.assertFalse(report['runtime_capability']['verified'])
        self.assertIsNone(report['trial'])

    def test_failed_selection_hides_the_exception_text(self):
        body = textwrap.dedent(
            """
            from types import SimpleNamespace

            def refuse(path):
                raise ValueError('PRIVATE SYNTHETIC FAILURE Authorization: Bearer abcdefghijklmnop')

            smoke._selection_module = lambda: SimpleNamespace(read_selection=refuse)
            smoke.main(ARGV)
            """
        )
        report = self.run_child(body, ARGV=self.flags())
        self.assertEqual(report['status'], 'unavailable')
        self.assertNotIn('PRIVATE', json.dumps(report))
        self.assertNotIn('Bearer', json.dumps(report))

    def test_unsupported_preflight_never_reserves_a_trial_even_when_forced_live(self):
        body = SELECTION_STUB + textwrap.dedent(
            """
            forced_options = SimpleNamespace(
                settings=Path(SETTINGS_PATH),
                cli=Path(CLI_PATH),
                output_root=Path(OUTPUT_ROOT),
                timeout_seconds=300,
                live=True,
            )

            class StubAdapter:
                def __init__(self, *args, **kwargs):
                    pass

                def verify(self):
                    return {'supported': False, 'reason': 'native_enforcement_unverified'}

            def must_not_run(*args, **kwargs):
                raise AssertionError('unavailable preflight reached stores/reservation')

            smoke.parser = lambda: SimpleNamespace(parse_args=lambda argv: forced_options)
            smoke._selection_module = lambda: stub_selection
            smoke._adapter_type = lambda: StubAdapter
            smoke._run_one = must_not_run
            smoke.main([])
            """
        )
        report = self.run_child(
            body,
            SETTINGS_PATH=str(self.settings),
            CLI_PATH=str(self.cli),
            OUTPUT_ROOT=str(self.root / 'unavailable'),
        )
        self.assertEqual(report['status'], 'unavailable')
        self.assertEqual(report['runtime_capability']['reason'], 'native_enforcement_unverified')
        self.assertIsNone(report['trial'])
        self.assertFalse(report['inference_attempted'])

    def test_synthetic_run_uses_real_encrypted_stores_ledger_and_usage(self):
        report = self.run_child(
            SYNTHETIC_FIXTURE + SYNTHETIC_RUN, **self.fixture_constants(live=False)
        )
        self.assertEqual(report['surface'], 'controlled_synthetic_engine_feasibility')
        self.assertEqual(report['inference_kind'], 'synthetic_no_inference')

    def test_cancel_after_engine_marker_leaves_a_report_and_exit_130(self):
        self.run_recovery('cancel')

    def test_interrupt_after_engine_marker_leaves_a_report_and_exit_130(self):
        self.run_recovery('interrupt')

    def test_usage_failure_keeps_the_engine_marker_and_synthetic_label(self):
        self.run_recovery('usage')


if __name__ == '__main__':
    unittest.main()
