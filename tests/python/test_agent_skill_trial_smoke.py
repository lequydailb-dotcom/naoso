"""The developer smoke gates never discover auth and never query a model while these tests run."""

from _paths import ROOT, SERVER  # noqa: F401

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = ROOT / 'tools' / 'run_agent_skill_trial_smoke.py'


# Every test here runs the smoke script as a child process against stub adapters, so none of them
# ever discovers real auth or queries a model.
class TrialSmokeTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(SCRIPT.is_file(), 'Controlled synthetic feasibility smoke is missing')
        self.root = Path(tempfile.mkdtemp(prefix='trial-smoke-test-'))
        self.settings = self.root / 'settings.json'
        self.settings.write_text(
            json.dumps(
                {
                    'model': {
                        'main': {'provider': 'anthropic-cli', 'model': 'selected-model'},
                        'reasoning': 'medium',
                        'claude_auth': 'subscription',
                        'fast': False,
                    }
                }
            ),
            encoding='utf-8',
        )
        self.cli = self.root / 'unverified.exe'
        self.cli.write_bytes(b'not a verified executable')

    def command(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=30
        )

    def arguments(self, out_dir=None):
        return [
            '--settings',
            str(self.settings),
            '--cli',
            str(self.cli),
            '--output-root',
            str(out_dir or self.root / 'output'),
        ]

    def test_unverified_binary_is_unavailable_without_auth_query_or_trial_reservation(self):
        proc = self.command(*self.arguments())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        parsed = json.loads(proc.stdout)
        self.assertEqual(parsed['status'], 'unavailable')
        self.assertFalse(parsed['inference_attempted'])
        self.assertIsNone(parsed['trial'])
        self.assertEqual(parsed['requested']['model'], 'selected-model')
        self.assertEqual(parsed['requested']['reasoning'], 'medium')
        self.assertFalse((self.root / 'output' / 'state' / 'resonance.sqlite3').exists())
        self.assertEqual(self.cli.read_bytes(), b'not a verified executable')

    def test_cli_is_closed_and_all_host_paths_are_explicit_absolute(self):
        for extra in (
            ['--model', 'override'],
            ['--reasoning', 'max'],
            ['--provider', 'fallback'],
            ['--fake'],
            ['--li'],
            ['--timeout-seconds', '301'],
            ['--timeout-seconds', '0'],
        ):
            with self.subTest(extra=extra):
                self.assertNotEqual(self.command(*self.arguments(), *extra).returncode, 0)
        rel_args = self.arguments()
        rel_args[1] = 'settings.json'
        self.assertNotEqual(self.command(*rel_args).returncode, 0)
        self.assertFalse((self.root / 'output').exists())

    def test_existing_output_is_never_reused_or_overwritten(self):
        out_dir = self.root / 'existing'
        out_dir.mkdir()
        keep_file = out_dir / 'keep.txt'
        keep_file.write_text('owned history', encoding='utf-8')
        proc = self.command(*self.arguments(out_dir))
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(keep_file.read_text(encoding='utf-8'), 'owned history')
        self.assertEqual(list(out_dir.iterdir()), [keep_file])

    def test_sensitive_selection_is_unavailable_and_never_echoed_to_report(self):
        fake_key = 'sk-' + 'a' * 40
        self.settings.write_text(
            json.dumps(
                {
                    'model': {
                        'main': {'provider': 'anthropic-cli', 'model': fake_key},
                        'reasoning': 'medium',
                    }
                }
            ),
            encoding='utf-8',
        )
        proc = self.command(*self.arguments())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        parsed = json.loads(proc.stdout)
        self.assertEqual(parsed['status'], 'unavailable')
        self.assertNotIn(fake_key, proc.stdout)
        self.assertNotIn(
            fake_key, (self.root / 'output' / 'report.json').read_text(encoding='utf-8')
        )

    @unittest.skipUnless(os.name == 'nt', 'Windows legacy path budget')
    def test_deep_output_is_rejected_before_creation_selection_or_native_verification(self):
        # A real developer run failed at exactly this output-root depth: the legacy Windows path budget is
        # counted in UTF-16 units, so the test builds a directory sitting right at the 153 unit limit.
        utf16_units = len(str(self.root).encode('utf-16-le')) // 2
        out_dir = self.root / ('x' * (153 - utf16_units - 1))
        self.assertEqual(len(str(out_dir).encode('utf-16-le')) // 2, 153)
        script_body = """
def must_not_run(*args,**kwargs):raise AssertionError('deep output reached stub_selection or native verification')
smoke._selection_module=must_not_run
smoke._adapter_type=must_not_run
code=smoke.main(ARGV_TEXT)
assert code==2
assert not Path(OUTDIR_TEXT).exists()
""".replace('ARGV_TEXT', repr(self.arguments(out_dir))).replace('OUTDIR_TEXT', repr(str(out_dir)))
        parsed = self.child(script_body)
        self.assertEqual(parsed['reason'], 'smoke_output_path_too_long')
        self.assertFalse(parsed['engine_start_marked'])

    @unittest.skipUnless(os.name == 'nt', 'Windows UTF-16 path units')
    def test_windows_path_budget_counts_non_bmp_characters_as_two_units(self):
        script_body = """
path=Path('C:/'+chr(0x1F600)*60)
try:smoke._check_output_budget(path)
except ValueError as error:assert str(error)=='smoke_output_path_too_long'
else:raise AssertionError('UTF-16 path limit was counted as Unicode code points')
print(json.dumps({'units':smoke._windows_units('x'+chr(0x1F600))}))
"""
        parsed = self.child(script_body)
        self.assertEqual(parsed['units'], 3)

    def child(self, script_body):
        bootstrap_code = (
            'import importlib.util,sys,json; from pathlib import Path; '
            "spec=importlib.util.spec_from_file_location('smoke'," + repr(str(SCRIPT)) + '); '
            'smoke=importlib.util.module_from_spec(spec); spec.loader.exec_module(smoke)\n'
        )
        proc = subprocess.run(
            [sys.executable, '-c', bootstrap_code + script_body],
            capture_output=True,
            text=True,
            timeout=45,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_supported_dry_run_never_calls_adapter_verify_or_auth_and_retains_pin(self):
        script_body = """
from types import SimpleNamespace
stub_selection=SimpleNamespace(read_selection=lambda path: {'provider':'anthropic-cli','model':'selected-model','reasoning':'medium','auth_mode':'subscription','fast':False},
 create_pin=lambda settings,cli: {'model':'selected-model','reasoning':'medium','cli_hash':'a'*64,'profile_hash':'b'*64})
class StubAdapter:
 def __init__(self,*a,**kw): raise AssertionError('dry-run constructed auth adapter')
smoke._selection_module=lambda: stub_selection
smoke._adapter_type=lambda: StubAdapter
smoke.main(ARGV_TEXT)
""".replace('ARGV_TEXT', repr(self.arguments()))
        parsed = self.child(script_body)
        self.assertEqual(parsed['status'], 'dry_run')
        self.assertEqual(parsed['pin']['reasoning'], 'medium')
        self.assertFalse(parsed['inference_attempted'])
        self.assertFalse(parsed['runtime_capability']['verified'])
        self.assertIsNone(parsed['trial'])

    def test_selection_failure_does_not_echo_exception_details(self):
        script_body = """
from types import SimpleNamespace
def deny_read(path): raise ValueError('PRIVATE SYNTHETIC FAILURE Authorization: Bearer abcdefghijklmnop')
smoke._selection_module=lambda: SimpleNamespace(read_selection=deny_read)
smoke.main(ARGV_TEXT)
""".replace('ARGV_TEXT', repr(self.arguments()))
        parsed = self.child(script_body)
        self.assertEqual(parsed['status'], 'unavailable')
        self.assertNotIn('PRIVATE', json.dumps(parsed))
        self.assertNotIn('Bearer', json.dumps(parsed))

    def test_unavailable_preflight_cannot_reserve_even_when_live_branch_is_selected_programmatically(
        self,
    ):
        script_body = (
            """
from types import SimpleNamespace
stub_options=SimpleNamespace(settings=Path(SETTINGS_TEXT),cli=Path(CLI_TEXT),output_root=Path(OUTDIR_TEXT),timeout_seconds=300,live=True)
stub_selection=SimpleNamespace(read_selection=lambda path: {'provider':'anthropic-cli','model':'selected-model','reasoning':'medium','auth_mode':'subscription','fast':False},
 create_pin=lambda settings,cli: {'model':'selected-model','reasoning':'medium','cli_hash':'a'*64,'profile_hash':'b'*64})
class StubAdapter:
 def __init__(self,*a,**kw):pass
 def verify(self):return {'supported':False,'reason':'native_enforcement_unverified'}
smoke.parser=lambda:SimpleNamespace(parse_args=lambda argv:stub_options)
smoke._selection_module=lambda:stub_selection
smoke._adapter_type=lambda:StubAdapter
def must_not_run(*a,**kw):raise AssertionError('unavailable preflight reached stores/reservation')
smoke._run_one=must_not_run
smoke.main([])
""".replace('SETTINGS_TEXT', repr(str(self.settings)))
            .replace('CLI_TEXT', repr(str(self.cli)))
            .replace('OUTDIR_TEXT', repr(str(self.root / 'unavailable')))
        )
        parsed = self.child(script_body)
        self.assertEqual(parsed['status'], 'unavailable')
        self.assertEqual(parsed['runtime_capability']['reason'], 'native_enforcement_unverified')
        self.assertIsNone(parsed['trial'])
        self.assertFalse(parsed['inference_attempted'])

    def _synthetic_body(self):
        script_body = (
            """
import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import patch
stub_options=SimpleNamespace(settings=Path(SETTINGS_TEXT),cli=Path(CLI_TEXT),output_root=Path(OUTDIR_TEXT),timeout_seconds=300,live=False)
smoke._prepare_root(stub_options.output_root)
pin={'version':1,'provider':'anthropic-cli','engine_id':'claude-sdk','model':'selected-model','reasoning':'medium',
 'cli_path':CLI_TEXT,'cli_hash':'a'*64,'cli_version':'synthetic','sdk_version':'synthetic',
 'profile_version':'synthetic-no-inference','profile_hash':'b'*64}
class StubAdapter:
 def __init__(self,pin,*,workspace_root=None,before_engine_start=None): self.before=before_engine_start
 def verify(self): return {'supported':True,'capability_hash':'c'*64}
 async def execute(self,request,workspace):
  ident={k:workspace[k] for k in ('trial_id','attempt','input_hash')}
  def make_packet(n,t,**kw): return {'version':1,'sequence':n,'type':t,**ident,**kw}
  yield make_packet(1,'worker_ready',capability_hash='c'*64)
  await self.before()
  yield make_packet(2,'engine_start_requested')
  report_text='{"value":"alpha-3"}\\r\\n'
  events=[{'type':'observation','model':'selected-model','message_id':'test-request','session_id':'test-native-session',
    'usage':{'input_tokens':3,'output_tokens':2,'cache_read_input_tokens':0,'cache_creation_input_tokens':0}},
   {'type':'artifact','content':report_text,'hash':hashlib.sha256(report_text.encode()).hexdigest()},
   {'type':'terminal','subtype':'success','is_error':False,'artifact_status':'observed'}]
  for n,event in enumerate(events,3):yield make_packet(n,'engine_event',event=event)
  yield make_packet(6,'worker_complete',fixture_events=[],tool_denials=[])
import subprocess
original_popen=subprocess.Popen
def no_engine(command,*args,**kwargs):
 if Path(command[0]).name.lower() not in {'whoami','whoami.exe','icacls','icacls.exe'}:
  raise AssertionError('test adapter must not start an engine process')
 return original_popen(command,*args,**kwargs)
with patch('subprocess.Popen',side_effect=no_engine):
 report=smoke._run_one(stub_options,pin,{'supported':True,'capability_hash':'c'*64},selected_engine=lambda:dict(pin),
  adapter_factory=StubAdapter,synthetic_no_inference=True)
assert report['trial']['status']=='completed', report
assert report['trial']['variant']=='baseline' and report['trial']['repeat']==1
assert len(report['ledger'])==1 and report['ledger'][0]['status']=='ok'
assert report['usage']['tokens_in']==3 and report['usage']['tokens_out']==2
assert report['case_counts']=={'tuning':1,'qualification':1,'regression':1}
assert report['observed']['reasoning']['status']=='unknown'
assert report['encryption']['codec']=='Fernet'
fernet_key=(stub_options.output_root/'private'/'smoke.key').read_bytes()
from cryptography.fernet import Fernet
blobs=list((stub_options.output_root/'state'/'assets').rglob('*.enc'))
assert blobs
assert all(path.read_bytes().startswith(b'enc:') for path in blobs)
assert any(Fernet(fernet_key).decrypt(path.read_bytes()[4:]).startswith(b'revision-v1:') for path in blobs)
assert not any(fernet_key.decode() in str(value) for value in report.values())
assert report['evidence']['trace_count']==6
assert report['evidence']['evaluation']=={'verdict':'pass','mandatory_verdict':'pass','business_verdict':'pass','reason':'evaluated'}
assert report['evidence']['verdict']=='unknown'
assert report['evidence']['execution_checks']
assert all(set(item)=={'id','verdict','reason'} for item in report['evidence']['execution_checks'])
assert any(item['verdict']=='unknown' for item in report['evidence']['execution_checks'])
import base64
result_blob=next(path for path in blobs if path.stem==report['evidence']['results'][0]['blob_hash'])
decoded=json.loads(base64.b64decode(Fernet(fernet_key).decrypt(result_blob.read_bytes()[4:]).split(b':',1)[1]))
assert report['evidence']['evaluation']=={fernet_key:decoded['evaluation'][fernet_key] for fernet_key in ('verdict','mandatory_verdict','business_verdict','reason')}
assert report['evidence']['execution_checks']==[{fernet_key:row[fernet_key] for fernet_key in ('id','verdict','reason')} for row in decoded['mandatory']]
import sqlite3
with sqlite3.connect(stub_options.output_root/'state'/'resonance.sqlite3') as state_db:
 assert state_db.execute('SELECT COUNT(*) FROM goals').fetchone()[0]==0
 assert state_db.execute('SELECT COUNT(*) FROM improvement_qualification').fetchone()[0]==0
assert not (stub_options.output_root/'state'/'team.sqlite3').exists()
assert report['production_context_coverage']=='unavailable'
assert report['inference_attempted'] is False
report_text=smoke._write_report(stub_options.output_root,report)
assert json.loads(Fernet(fernet_key).decrypt((stub_options.output_root/'report.json.enc').read_bytes()[4:]))==json.loads(report_text)
print(report_text)
""".replace('SETTINGS_TEXT', repr(str(self.settings)))
            .replace('CLI_TEXT', repr(str(self.cli)))
            .replace('OUTDIR_TEXT', repr(str(self.root / 'synthetic')))
        )
        return script_body

    def test_real_encrypted_stores_runner_ledger_and_usage_with_no_inference_test_adapter(self):
        parsed = self.child(self._synthetic_body())
        self.assertEqual(parsed['surface'], 'controlled_synthetic_engine_feasibility')
        self.assertEqual(parsed['inference_kind'], 'synthetic_no_inference')

    def _main_recovery_body(self, failure_mode):
        script_body = self._synthetic_body().split(
            "with patch('subprocess.Popen',side_effect=no_engine):", 1
        )[0]
        script_body = script_body.replace(
            'smoke._prepare_root(stub_options.output_root)\n', ''
        ).replace('live=False)', 'live=True)')
        if failure_mode == 'cancel':
            script_body = script_body.replace(
                "  yield make_packet(2,'engine_start_requested')",
                "  yield make_packet(2,'engine_start_requested')\n  raise asyncio.CancelledError()",
            )
        script_body += """
smoke.parser=lambda:SimpleNamespace(parse_args=lambda argv:stub_options)
smoke._selection_module=lambda:SimpleNamespace(read_selection=lambda path:{'provider':'anthropic-cli','model':'selected-model','reasoning':'medium','auth_mode':'subscription','fast':False},create_pin=lambda *args:dict(pin))
smoke._adapter_type=lambda:StubAdapter
original_run=smoke._run_one
def controlled_run(*args,**kwargs):
 kwargs['synthetic_no_inference']=True
 __FAILURE_ACTION__
smoke._run_one=controlled_run
with patch('subprocess.Popen',side_effect=no_engine):
 try:code=smoke.main([],_synthetic_no_inference=True)
 except (asyncio.CancelledError,KeyboardInterrupt):code='escaped'
assert (stub_options.output_root/'report.json').is_file(), 'marked call escaped without a standalone report'
report=json.loads((stub_options.output_root/'report.json').read_text(encoding='utf-8'))
assert len(report['ledger'])==1 and report['ledger'][0]['engine_at'] is not None
assert report['engine_start_marked'] is True
assert report['inference_kind']=='synthetic_no_inference' and report['inference_attempted'] is False
assert (stub_options.output_root/'report.json.enc').is_file()
assert 'PRIVATE SYNTHETIC FAILURE' not in json.dumps(report)
ASSERTIONS
"""
        action_map = {
            'cancel': 'return original_run(*args,**kwargs)',
            'interrupt': 'original_run(*args,**kwargs)\n raise KeyboardInterrupt()',
            'usage': "import improvement_usage\n def unavailable(*a):raise OSError('PRIVATE SYNTHETIC FAILURE')\n improvement_usage.trial_usage=unavailable\n return original_run(*args,**kwargs)",
        }
        assertion_map = {
            'cancel': "assert report['status']=='cancelled' and code==130\nassert report['trial']['status']=='unknown'\nassert report['ledger'][0]['status']=='interrupted'\nassert report['usage']['tokens_in'] is None and report['usage']['tokens_out'] is None",
            'interrupt': "assert report['status']=='cancelled' and code==130\nassert report['trial']['status']=='completed'\nassert report['ledger'][0]['status']=='ok'\nassert report['usage']['tokens_in']==3 and report['usage']['tokens_out']==2",
            'usage': "assert report['usage'] is None and report['recovery_coverage']=='usage_unavailable'\nassert report['trial']['status']=='unknown'\nassert report['ledger'][0]['status']=='interrupted'",
        }[failure_mode]
        return script_body.replace('__FAILURE_ACTION__', action_map[failure_mode]).replace(
            'ASSERTIONS', assertion_map
        )

    def test_actual_marked_call_cancellation_writes_recoverable_report_and_nonzero_exit(self):
        self.child(self._main_recovery_body('cancel'))

    def test_keyboard_interrupt_after_marked_call_writes_report_and_nonzero_exit(self):
        self.child(self._main_recovery_body('interrupt'))

    def test_usage_recovery_failure_cannot_erase_durable_engine_marker_or_synthetic_label(self):
        self.child(self._main_recovery_body('usage'))


if __name__ == '__main__':
    unittest.main()
