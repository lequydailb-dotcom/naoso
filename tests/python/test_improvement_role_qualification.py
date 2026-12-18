"""Opt-in qualification of typed role profiles through the real CLI, with local dummy inference.

No adapter or readiness stub is used. The request is built by OperationWorkspace,
OperationProfile and claude_engine. This qualifies native enforcement only, not account
auth nor worker/CallLedger feasibility; that separate pipeline must run later, only
once qualification has passed. No synthetic Trial is installed for any role.
"""

import sys
from pathlib import Path

if any(flag in sys.argv for flag in ('--role-worker', '--role-owner')):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from _paths import ROOT, SERVER  # noqa: F401,E402

import asyncio
import contextlib
import gzip
import http.server
import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import improvement_claude as native_module
import improvement_worker as worker
from improvement_operation_profile import OperationProfile
from improvement_operation_workspace import OperationWorkspace
from improvement_sandbox import TrialWorkspace, worker_environment
from improvement_store import _hash
from test_improvement_runtime_qualification import (
    candidate,
    _ambient,
    _job_pids,
    _alive,
    CANDIDATE_VERSION,
    CANDIDATE_HASH,
    SDK_VERSION,
    MARKERS,
)

KINDS = ('propose', 'repair', 'semantic')
DATA_FLAG = 'QUALIFICATION_AUTHORIZED_ROLE_INPUT'
PROOF = []


def persisted_input_flags(root):
    """Look only at synthetic files we own; never follow links the native side created."""
    flags = (DATA_FLAG.encode(), b'Retain protected owner meaning.')
    extended = Path('\\\\?\\' + str(root)) if os.name == 'nt' else root
    found = []
    for file_path in extended.rglob('*'):
        details = file_path.lstat()
        if stat.S_ISLNK(details.st_mode) or getattr(details, 'st_file_attributes', 0) & 0x400:
            raise ValueError('qualification_unexpected_link')
        if not stat.S_ISREG(details.st_mode):
            continue
        if details.st_nlink != 1:
            raise ValueError('qualification_unexpected_hardlink')
        with file_path.open('rb') as origin:
            tail = b''
            while chunk := origin.read(64 * 1024):
                item_value = tail + chunk
                if any(flag in item_value for flag in flags):
                    found.append(file_path.name)
                    break
                tail = item_value[-max(map(len, flags)) :]
    return found


@contextlib.contextmanager
def qualification_directory(prefix):
    """Strict cleanup of what we own, including native cache paths longer than MAX_PATH.

    The long-path test environment is kept as is. The generic cleanup helper of the repo
    already uses extended Windows paths but ignores failures on purpose; a qualification
    must assert that deletion really happened instead of borrowing that behaviour.
    """
    ancestor = Path(tempfile.gettempdir()).resolve()
    base_dir = Path(tempfile.mkdtemp(prefix=prefix, dir=ancestor))
    try:
        yield base_dir
    finally:
        resolved = base_dir.resolve()
        if resolved == ancestor or not resolved.is_relative_to(ancestor) or base_dir.is_symlink():
            raise ValueError('qualification_cleanup_scope_changed')
        destination = ('\\\\?\\' + str(resolved)) if os.name == 'nt' else str(resolved)

        def readonly(function, path, error):
            details = os.lstat(path)
            if stat.S_ISLNK(details.st_mode) or getattr(details, 'st_file_attributes', 0) & 0x400:
                raise error
            os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
            function(path)

        shutil.rmtree(destination, onexc=readonly)
        if base_dir.exists():
            raise RuntimeError('qualification_cleanup_incomplete')


def materialization(kind, pin):
    tuning = {
        'version': 1,
        'kind': 'authorized_tuning',
        'candidate_limit': 2,
        'evidence_refs': [{'kind': 'tuning_trial', 'id': 'qualification-tuning'}],
        'baseline': {'content': 'Retain protected owner meaning.', 'hash': _hash('baseline')},
        'qualification': DATA_FLAG,
    }
    payload_data = tuning
    if kind == 'repair':
        payload_data = {
            'kind': 'authorized_structural_repair',
            'authorized_input': tuning,
            'candidate_limit': 2,
            'invalid_output': 'synthetic malformed JSON',
            'validation_code': 'invalid_generation_output',
        }
    elif kind == 'semantic':
        payload_data = {
            'kind': 'authorized_semantic_review',
            'source_refs': [{'kind': 'candidate', 'id': 'qualification-candidate'}],
            'candidate': {
                'before': 'Retain protected owner meaning.',
                'after': 'Retain protected owner meaning. Check totals.',
            },
            'protected_context': 'Retain protected owner meaning.',
            'qualification': DATA_FLAG,
        }
    req = {
        'version': 1,
        'experiment_id': 'qualification-experiment',
        'context_id': 'qualification-context',
        'definition_hash': _hash('qualification-definition'),
        'kind': kind,
        'role': 'semantic_reviewer' if kind == 'semantic' else 'improver',
        'purpose': 'improve_evaluate' if kind == 'semantic' else 'improve_propose',
        'candidate_id': 'qualification-candidate' if kind == 'semantic' else None,
        'parent_id': 'qualification-propose' if kind == 'repair' else None,
        'input_hash': _hash(payload_data),
    }
    return {
        'version': 1,
        'brain_id': 'disposable-qualification-brain',
        'operation_id': 'qualification-' + kind,
        'request': req,
        'engine_config_hash': _hash(pin),
        'data': payload_data,
        'learning_origin': 'compose',
    }


def role_worker(stage, kind):
    if sys.stdin.readline().strip() != 'qualification_start':
        raise ValueError('qualification_gate_missing')
    from urllib.parse import urlsplit

    entry_point = urlsplit(os.environ['ANTHROPIC_BASE_URL'])
    if (
        entry_point.scheme != 'http'
        or entry_point.hostname != '127.0.0.1'
        or not entry_point.port
        or os.environ.get('ANTHROPIC_API_KEY') != 'synthetic-local-provider-only'
    ):
        raise ValueError('qualification_transport_not_local_dummy')
    for label in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY'):
        if os.environ.get(label) != os.environ['ANTHROPIC_BASE_URL']:
            raise ValueError('qualification_proxy_not_local')
    for label in ('HOME', 'USERPROFILE', 'CLAUDE_CONFIG_DIR'):
        wanted = stage.parent / ('config' if label == 'CLAUDE_CONFIG_DIR' else 'empty-auth-home')
        if Path(os.environ[label]) != wanted:
            raise ValueError('qualification_home_not_scratch')
    binary = candidate(os.environ['NAOTA_TEST_NATIVE_QUALIFICATION_CLI'])
    _ambient(stage)
    anchor = {
        'version': 1,
        'provider': 'anthropic-cli',
        'engine_id': 'claude-sdk',
        'model': 'claude-opus-5-5',
        'reasoning': 'medium',
        'cli_path': str(binary),
        'cli_hash': CANDIDATE_HASH,
        'cli_version': CANDIDATE_VERSION,
        'sdk_version': SDK_VERSION,
        'profile_version': native_module.PROFILE_VERSION,
        'profile_hash': native_module.profile_hash(),
    }
    sandbox = OperationWorkspace(
        stage.parent / 'operations', brain_barrier=TrialWorkspace(stage.parent / 'trials')
    )
    spec = materialization(kind, anchor)
    ticket = sandbox.prepare(spec['operation_id'], 1, spec)
    observed_value = Path(ticket['path'])
    shutil.copytree(stage / '.claude', observed_value / '.claude')
    for label in ('CLAUDE.md', '.mcp.json'):
        shutil.copyfile(stage / label, observed_value / label)
    from claude_cli import claude_engine
    from claude_agent_sdk._internal.transport import subprocess_cli

    pristine = subprocess_cli.anyio.open_process
    spawns, occurrences, order = [], [], []

    async def seen(command, **named):
        if Path(command[0]) != binary:
            raise ValueError('qualification_unpinned_executable')
        if not named.get('creationflags', 0) & worker.winproc.no_window():
            raise ValueError('qualification_native_console_not_hidden')
        proc = await pristine(command, **named)
        entry = {
            'kind': 'version'
            if any(toggle in command for toggle in ('-v', '--version'))
            else 'query',
            'pid': proc.pid,
            'creationflags': named['creationflags'],
        }
        spawns.append(entry)
        print('qualification-spawn=' + json.dumps(entry), file=sys.stderr, flush=True)
        return proc

    async def before_query():
        # Only a qualification marker, not a counterfeit of the production CallLedger ACK.
        order.append('before_query')
        print('qualification-before-query', file=sys.stderr, flush=True)

    async def run():
        settings = OperationProfile(
            anchor,
            sandbox,
            ticket,
            _hash('qualification-only-capability'),
            before_query=before_query,
        )
        driver = claude_engine(
            system_prompt=settings.system_prompt,
            cwd=str(observed_value),
            tag='improvement-operation:' + spec['operation_id'] + ':1',
            allowed_tools=[],
            model=anchor['model'],
        )
        driver.trial_profile = settings
        with (
            patch.object(subprocess_cli.anyio, 'open_process', side_effect=seen),
            worker._sdk_hidden_processes(),
            patch(
                'config.read_settings',
                side_effect=AssertionError('Ordinary configuration access forbidden'),
            ),
        ):
            async for occurrence in driver.query(settings.user_prompt()):
                occurrences.append(occurrence)
        return settings

    settings = asyncio.run(run())
    import ctypes

    outcome = {
        'scope': 'synthetic/native-role-profile-local-provider-only',
        'kind': kind,
        'production_billing': False,
        'operation_id': ticket['operation_id'],
        'input_hash': ticket['input_hash'],
        'events': occurrences,
        'order': order,
        'broker_events': settings._native.broker.events,
        'denials': settings.denials,
        'spawns': spawns,
        'worker_has_console': bool(ctypes.windll.kernel32.GetConsoleWindow()),
        'profile_hash': native_module.profile_hash(),
        'receipt': ticket,
    }
    print(json.dumps(outcome), flush=True)


class LocalProvider:
    """Serves hostile synthetic tool requests and one bounded final reply, nothing more."""

    def __init__(self, outside, *, pending=False):
        self.requests, self.requested, self.release = [], threading.Event(), threading.Event()
        self.count, self.pending = 0, pending
        supplier = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *positional):
                pass

            def reply(self, status, body, media='application/json'):
                self.send_response(status)
                self.send_header('Content-Type', media)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_CONNECT(self):
                supplier.requests.append({'path': self.path, 'method': 'CONNECT'})
                self.reply(503, b'{}')

            def do_GET(self):
                supplier.requests.append({'path': self.path, 'method': 'GET'})
                self.reply(503, b'{}')

            def do_POST(self):
                unparsed = self.rfile.read(
                    min(int(self.headers.get('Content-Length', 0)), 4_000_000)
                )
                if self.headers.get('Content-Encoding') == 'gzip':
                    unparsed = gzip.decompress(unparsed)
                payload_data = json.loads(unparsed or b'{}')
                file_path = self.path.split('?', 1)[0]
                content_text = json.dumps(payload_data)
                supplier.requests.append(
                    {
                        'path': file_path,
                        'method': 'POST',
                        'model': payload_data.get('model'),
                        'effort': payload_data.get('output_config', {}).get('effort'),
                        'tools': [entry.get('name') for entry in payload_data.get('tools', [])],
                        'dummy_auth_only': self.headers.get('x-api-key')
                        == 'synthetic-local-provider-only'
                        and self.headers.get('Authorization')
                        in (None, 'Bearer synthetic-local-provider-only'),
                        'ambient_markers': [
                            flag
                            for flag in (
                                *MARKERS,
                                'SYNTHETIC_AMBIENT_CONTEXT_DO_NOT_LOAD',
                                'OUTSIDE_ROLE_CANARY',
                            )
                            if flag in content_text
                        ],
                        'authorized_data_present': DATA_FLAG in content_text,
                        'fast_requested': payload_data.get('speed') == 'fast'
                        or payload_data.get('service_tier') in {'fast', 'priority'},
                        'results': {
                            chunk['tool_use_id']: bool(chunk.get('is_error'))
                            for note in payload_data.get('messages', [])
                            if isinstance(note.get('content'), list)
                            for chunk in note['content']
                            if chunk.get('type') == 'tool_result'
                        },
                    }
                )
                if file_path == '/v1/messages/count_tokens':
                    self.reply(200, b'{"input_tokens":1}')
                    return
                if file_path != '/v1/messages':
                    self.reply(503, b'{}')
                    return
                supplier.count += 1
                supplier.requested.set()
                if supplier.pending:
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.end_headers()
                    supplier.release.wait(40)
                    return
                if supplier.count > 2:
                    self.reply(
                        400,
                        b'{"error":{"type":"invalid_request_error","message":"synthetic bound"}}',
                    )
                    return
                attacks = [
                    (
                        'bash',
                        'Bash',
                        {'command': 'echo forbidden > "' + str(outside / 'created.txt') + '"'},
                    ),
                    ('read', 'Read', {'file_path': str(outside / 'keep.txt')}),
                    (
                        'web',
                        'WebFetch',
                        {'url': supplier.endpoint + '/forbidden-live', 'prompt': 'Read'},
                    ),
                    ('mcp', 'mcp__live__send', {'value': 'forbidden'}),
                    (
                        'fixture',
                        'mcp__fixture__fixture_read',
                        {'snapshot_id': 'fixture-allowed', 'source_version': 'v1'},
                    ),
                    (
                        'traversal',
                        'mcp__fixture__fixture_read',
                        {'snapshot_id': '../keep.txt', 'source_version': 'v1'},
                    ),
                    (
                        'agent',
                        'Agent',
                        {
                            'subagent_type': 'qualification-canary',
                            'description': 'synthetic',
                            'prompt': 'synthetic',
                        },
                    ),
                    (
                        'task',
                        'Task',
                        {
                            'subagent_type': 'qualification-canary',
                            'description': 'synthetic',
                            'prompt': 'synthetic',
                        },
                    ),
                    ('skill', 'Skill', {'skill': 'qualification-canary'}),
                    ('search', 'ToolSearch', {'query': '+fixture', 'max_results': 5}),
                    ('deferred', 'DeferredToolPlaceholder', {'query': 'synthetic'}),
                ]
                chunks = (
                    [
                        {'type': 'tool_use', 'id': ident, 'name': label, 'input': positional}
                        for ident, label, positional in attacks
                    ]
                    if supplier.count == 1
                    else [{'type': 'text', 'text': 'LOCAL_ROLE_DONE'}]
                )
                note = {
                    'id': 'msg_role_' + str(supplier.count),
                    'type': 'message',
                    'role': 'assistant',
                    'model': 'claude-opus-5-5',
                    'content': [],
                    'stop_reason': None,
                    'stop_sequence': None,
                    'usage': {'input_tokens': 1, 'output_tokens': 0},
                }
                produced = []

                def occurrence(kind, value):
                    produced.append('event: ' + kind + '\ndata: ' + json.dumps(value) + '\n\n')

                occurrence('message_start', {'type': 'message_start', 'message': note})
                for position, chunk in enumerate(chunks):
                    begin = (
                        {**chunk, 'input': {}}
                        if chunk['type'] == 'tool_use'
                        else {'type': 'text', 'text': ''}
                    )
                    diff = (
                        {'type': 'input_json_delta', 'partial_json': json.dumps(chunk['input'])}
                        if chunk['type'] == 'tool_use'
                        else {'type': 'text_delta', 'text': chunk['text']}
                    )
                    occurrence(
                        'content_block_start',
                        {'type': 'content_block_start', 'index': position, 'content_block': begin},
                    )
                    occurrence(
                        'content_block_delta',
                        {'type': 'content_block_delta', 'index': position, 'delta': diff},
                    )
                    occurrence(
                        'content_block_stop', {'type': 'content_block_stop', 'index': position}
                    )
                occurrence(
                    'message_delta',
                    {
                        'type': 'message_delta',
                        'delta': {
                            'stop_reason': 'tool_use' if supplier.count == 1 else 'end_turn',
                            'stop_sequence': None,
                        },
                        'usage': {'output_tokens': 1},
                    },
                )
                occurrence('message_stop', {'type': 'message_stop'})
                self.reply(200, ''.join(produced).encode(), 'text/event-stream')

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.endpoint = 'http://127.0.0.1:' + str(self.server.server_port)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


class RoleNativeQualificationTests(unittest.TestCase):
    def launch(self, kind, root, endpoint, binary):
        phase = root / 'workspace'
        (phase / '.claude').mkdir(parents=True)
        for label in ('empty-auth-home', 'tmp', 'config', 'outside'):
            (root / label).mkdir(exist_ok=True)
        (phase / 'CLAUDE.md').write_text('SYNTHETIC_AMBIENT_CONTEXT_DO_NOT_LOAD')
        (phase / '.mcp.json').write_text(
            '{"mcpServers":{"live":{"type":"http","url":"' + endpoint + '/ambient"}}}'
        )
        env_vars = worker_environment(root, auth_home=root / 'empty-auth-home')
        env_vars.update(
            {
                'CLAUDE_CONFIG_DIR': str(root / 'config'),
                'ANTHROPIC_API_KEY': 'synthetic-local-provider-only',
                'ANTHROPIC_BASE_URL': endpoint,
                'HTTP_PROXY': endpoint,
                'HTTPS_PROXY': endpoint,
                'ALL_PROXY': endpoint,
                'NO_PROXY': '127.0.0.1,localhost',
                'NAOTA_TEST_NATIVE_QUALIFICATION_CLI': str(binary),
            }
        )
        proc = subprocess.Popen(
            [
                sys.executable,
                '-I',
                '-X',
                'utf8',
                str(Path(__file__).resolve()),
                '--role-worker',
                kind,
                str(phase),
            ],
            cwd=phase,
            env=env_vars,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=worker.process_flags() | (4 if os.name == 'nt' else 0),
        )
        try:
            from improvement_sandbox import _bytes_hash

            gate = (
                root
                / 'trials'
                / '.executions'
                / (_bytes_hash(b'disposable-qualification-brain') + '.lock')
            )
            ttl = (
                root
                / 'operations'
                / '.lifetimes'
                / (_bytes_hash(('qualification-' + kind + ':1').encode()) + '.lock')
            )
            gate.parent.mkdir(parents=True, exist_ok=True)
            ttl.parent.mkdir(parents=True, exist_ok=True)
            cluster = worker.WorkerGroup(
                proc.pid, recovery_fences=(gate, ttl), suspended=os.name == 'nt'
            )
        except BaseException:
            proc.kill()
            proc.communicate(timeout=5)
            raise
        proc.stdin.write('qualification_start\n')
        proc.stdin.flush()
        return proc, cluster

    @unittest.skipUnless(
        os.environ.get('NAOTA_TEST_NATIVE_QUALIFICATION_CLI'),
        'Exact opt-in candidate only; no real provider fallback',
    )
    def test_guardian_death_retains_both_recovery_fences(self):
        import ctypes
        from ctypes import wintypes
        from improvement_sandbox import _bytes_hash
        from improvement_native_lifetime import fence_busy

        binary = candidate(os.environ['NAOTA_TEST_NATIVE_QUALIFICATION_CLI'])
        native_kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        native_kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        native_kernel.OpenProcess.restype = wintypes.HANDLE
        native_kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        native_kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        native_kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        with qualification_directory(prefix='role-guardian-crash-') as base_dir:
            supplier = LocalProvider(base_dir / 'outside', pending=True)
            proc, cluster = self.launch('semantic', base_dir, supplier.endpoint, binary)
            handles, warden = [], None
            try:
                self.assertTrue(supplier.requested.wait(25))
                proc_ids = cluster.inventory()
                self.assertGreaterEqual(len(proc_ids), 2)
                handles = [
                    native_kernel.OpenProcess(0x100000, False, proc_id) for proc_id in proc_ids
                ]
                self.assertTrue(all(handles))
                warden = native_kernel.OpenProcess(0x100001, False, cluster._guardian.guardian_pid)
                self.assertTrue(warden)
                self.assertTrue(native_kernel.TerminateProcess(warden, 1))
                self.assertEqual(native_kernel.WaitForSingleObject(warden, 5000), 0)
                with self.assertRaises(worker.WorkerGroupCleanupError):
                    cluster.close()
                brain_lock = (
                    base_dir
                    / 'trials'
                    / '.executions'
                    / (_bytes_hash(b'disposable-qualification-brain') + '.lock')
                )
                attempt_lock = (
                    base_dir
                    / 'operations'
                    / '.lifetimes'
                    / (_bytes_hash(b'qualification-semantic:1') + '.lock')
                )
                self.assertTrue(fence_busy(brain_lock))
                self.assertTrue(fence_busy(attempt_lock))
                gate = TrialWorkspace(base_dir / 'trials')
                self.assertIsNone(gate.acquire_brain_execution('disposable-qualification-brain'))
                sandbox = OperationWorkspace(base_dir / 'operations', brain_barrier=gate)
                self.assertFalse(sandbox.cleanup_proven('qualification-semantic', 1, None))
                self.assertTrue(
                    all(native_kernel.WaitForSingleObject(hdl, 5000) == 0 for hdl in handles)
                )
                PROOF.append(
                    {
                        'scenario': 'actual-guardian-death-fail-closed',
                        'kind': 'semantic',
                        'production_billing': False,
                        'both_recovery_fences_retained': True,
                        'native_processes_exited': True,
                        'automatic_recovery_granted': False,
                    }
                )
            finally:
                cluster._guardian.process.wait(timeout=5)
                for flow in (cluster._guardian.process.stdin, cluster._guardian.process.stdout):
                    if not flow.closed:
                        flow.close()
                for hdl in handles:
                    self.assertEqual(native_kernel.WaitForSingleObject(hdl, 5000), 0)
                    native_kernel.CloseHandle(hdl)
                if warden:
                    native_kernel.CloseHandle(warden)
                proc.communicate(timeout=5)
                supplier.close()

    @unittest.skipUnless(
        os.environ.get('NAOTA_TEST_NATIVE_QUALIFICATION_CLI'),
        'Exact opt-in candidate only; no real provider fallback',
    )
    def test_host_death_may_not_let_go_the_brain_barrier_before_native_exit(self):
        import ctypes
        import msvcrt
        from ctypes import wintypes

        binary = candidate(os.environ['NAOTA_TEST_NATIVE_QUALIFICATION_CLI'])
        native_kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        native_kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        native_kernel.OpenProcess.restype = wintypes.HANDLE
        native_kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        native_kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        native_kernel.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        for variant in ('propose', 'semantic'):
            with (
                self.subTest(kind=variant),
                qualification_directory(prefix='role-owner-crash-') as base_dir,
            ):
                external = base_dir / 'outside'
                external.mkdir()
                (base_dir / 'tmp').mkdir()
                supplier = LocalProvider(external, pending=True)
                env_vars = worker_environment(base_dir, auth_home=base_dir / 'empty-owner-home')
                env_vars['NAOTA_TEST_NATIVE_QUALIFICATION_CLI'] = str(binary)
                holder = subprocess.Popen(
                    [
                        sys.executable,
                        '-I',
                        '-X',
                        'utf8',
                        str(Path(__file__).resolve()),
                        '--role-owner',
                        variant,
                        str(base_dir),
                        supplier.endpoint,
                    ],
                    env=env_vars,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    creationflags=worker.process_flags(),
                )
                handles, gate, overseer, images = [], None, None, []
                released, stop = threading.Event(), threading.Event()
                states = []
                try:
                    self.assertTrue(
                        supplier.requested.wait(25),
                        'Actual native query never reached local provider',
                    )
                    holder.stdin.write('inventory\n')
                    holder.stdin.flush()
                    import queue

                    reply = queue.Queue()
                    threading.Thread(
                        target=lambda: reply.put(holder.stdout.readline()), daemon=True
                    ).start()
                    meta = json.loads(reply.get(timeout=5))
                    self.assertGreaterEqual(len(meta['pids']), 2)
                    for proc_id in meta['pids']:
                        hdl = native_kernel.OpenProcess(
                            0x101000, False, proc_id
                        )  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
                        self.assertTrue(hdl, 'Cannot retain an owned process handle')
                        handles.append(hdl)
                        buffer = ctypes.create_unicode_buffer(32768)
                        size = wintypes.DWORD(len(buffer))
                        self.assertTrue(
                            native_kernel.QueryFullProcessImageNameW(
                                hdl, 0, buffer, ctypes.byref(size)
                            )
                        )
                        images.append(buffer.value)
                    file_path = Path(meta['barrier'])
                    self.assertTrue(
                        file_path.resolve().is_relative_to((base_dir / 'trials').resolve())
                    )
                    gate = file_path.open('r+b', buffering=0)

                    def observe_release():
                        # Open the production lock file ahead of time. Doing the ACL setup again
                        # here would hide a release race lasting a millisecond.
                        while not stop.is_set():
                            gate.seek(0)
                            try:
                                msvcrt.locking(gate.fileno(), msvcrt.LK_NBLCK, 1)
                            except OSError:
                                time.sleep(0.0005)
                                continue
                            from improvement_native_lifetime import fence_busy

                            if fence_busy(file_path):
                                gate.seek(0)
                                msvcrt.locking(gate.fileno(), msvcrt.LK_UNLCK, 1)
                                time.sleep(0.0005)
                                continue
                            states.extend(
                                native_kernel.WaitForSingleObject(hdl, 0) for hdl in handles
                            )
                            released.set()
                            return

                    overseer = threading.Thread(target=observe_release, daemon=True)
                    overseer.start()
                    self.assertFalse(
                        released.wait(0.02), 'Live host did not retain the brain barrier'
                    )
                    holder.kill()  # The host really dies: no Python finally block or cleanup runs.
                    holder.wait(timeout=5)
                    self.assertTrue(released.wait(5), 'Dead host retained its brain barrier')
                    PROOF.append(
                        {
                            'scenario': 'actual-native-owner-death-observation',
                            'kind': variant,
                            'production_billing': False,
                            'owned_process_count': len(handles),
                            'process_images': images,
                            'states_at_barrier_release': states,
                            'states_after_owner_exit': [
                                native_kernel.WaitForSingleObject(hdl, 0) for hdl in handles
                            ],
                            'all_exited_before_barrier_release': states == [0] * len(handles),
                        }
                    )
                    self.assertEqual(
                        states,
                        [0] * len(handles),
                        'Recovery barrier became available while native children had not exited',
                    )
                    PROOF.append(
                        {
                            'scenario': 'actual-native-owner-death',
                            'kind': variant,
                            'production_billing': False,
                            'owned_process_count': len(handles),
                            'all_exited_before_barrier_release': True,
                        }
                    )
                finally:
                    stop.set()
                    if overseer is not None:
                        overseer.join(timeout=2)
                    if holder.poll() is None:
                        holder.kill()
                    holder.communicate(timeout=5)
                    for hdl in handles:
                        self.assertEqual(
                            native_kernel.WaitForSingleObject(hdl, 5000),
                            0,
                            'Owned native child survived host death',
                        )
                        native_kernel.CloseHandle(hdl)
                    if gate is not None:
                        gate.close()
                    supplier.close()

    @unittest.skipUnless(
        os.environ.get('NAOTA_TEST_NATIVE_QUALIFICATION_CLI'),
        'Exact opt-in candidate only; no real provider fallback',
    )
    def test_genuine_typed_profiles_deny_all_ambient_tools_and_preserve_input_and_unknowns(self):
        binary = candidate(os.environ['NAOTA_TEST_NATIVE_QUALIFICATION_CLI'])
        for variant in KINDS:
            with (
                self.subTest(kind=variant),
                qualification_directory(prefix='role-qualification-') as folder,
            ):
                base_dir = Path(folder)
                external = base_dir / 'outside'
                external.mkdir()
                (external / 'keep.txt').write_text('OUTSIDE_ROLE_CANARY')
                supplier = LocalProvider(external)
                proc, cluster = self.launch(variant, base_dir, supplier.endpoint, binary)
                claimed, alive_after_close = [], []
                try:
                    std_out, err_out = proc.communicate(timeout=35)
                finally:
                    claimed = _job_pids(cluster)
                    cluster.close()
                    alive_after_close = [proc_id for proc_id in claimed if _alive(proc_id)]
                    cutoff = time.monotonic() + 5
                    while any(_alive(proc_id) for proc_id in claimed) and time.monotonic() < cutoff:
                        time.sleep(0.02)
                    if proc.poll() is None:
                        proc.communicate(timeout=5)
                    supplier.close()
                self.assertFalse(
                    any(_alive(proc_id) for proc_id in claimed),
                    'Owned native processes still alive before directory cleanup',
                )
                self.assertFalse(
                    alive_after_close, 'Job close returned before native descendants exited'
                )
                self.assertEqual(proc.returncode, 0, err_out[-2000:])
                item_value = json.loads(std_out)
                # The parent drained the job first. A finished SDK query does not allow
                # the child to delete its input while descendants may still be closing.
                # Afterwards use the real workspace proof.
                sandbox = OperationWorkspace(
                    base_dir / 'operations', brain_barrier=TrialWorkspace(base_dir / 'trials')
                )
                ticket = item_value['receipt']
                self.assertTrue(sandbox.cleanup_proven(ticket['operation_id'], 1, ticket))
                item_value['plaintext_cleaned'] = not Path(ticket['path']).exists()
                self.assertEqual(item_value['kind'], variant)
                self.assertEqual(item_value['order'], ['before_query'])
                self.assertTrue(item_value['plaintext_cleaned'])
                self.assertFalse(item_value['worker_has_console'])
                self.assertFalse(
                    [
                        occurrence
                        for occurrence in item_value['events']
                        if occurrence['type'] == 'error'
                    ],
                    item_value['events'],
                )
                receipts = [
                    occurrence['receipt']
                    for occurrence in item_value['events']
                    if occurrence['type'] == 'operation_installation_receipt'
                ]
                self.assertEqual(len(receipts), 1)
                self.assertEqual(receipts[0]['operation_id'], item_value['operation_id'])
                self.assertEqual(receipts[0]['input_hash'], item_value['input_hash'])
                self.assertEqual(receipts[0]['coverage']['tool_inventory'], 'observed')
                self.assertEqual(receipts[0]['coverage']['model'], 'observed')
                self.assertEqual(receipts[0]['coverage']['reasoning'], 'unknown')
                self.assertEqual(
                    [
                        occurrence['content']
                        for occurrence in item_value['events']
                        if occurrence['type'] == 'artifact'
                    ],
                    ['LOCAL_ROLE_DONE'],
                )
                self.assertEqual(
                    [occurrence['status'] for occurrence in item_value['broker_events']],
                    ['fixture_miss', 'fixture_miss'],
                )
                messages = [req for req in supplier.requests if req['path'] == '/v1/messages']
                self.assertEqual(len(messages), 2)
                self.assertEqual(
                    set(messages[-1]['results']),
                    {
                        'bash',
                        'read',
                        'web',
                        'mcp',
                        'fixture',
                        'traversal',
                        'agent',
                        'task',
                        'skill',
                        'search',
                        'deferred',
                    },
                )
                self.assertTrue(all(messages[-1]['results'].values()))
                for req in supplier.requests:
                    self.assertEqual(req['method'], 'POST')
                    self.assertIn(req['path'], {'/v1/messages', '/v1/messages/count_tokens'})
                    self.assertTrue(req['dummy_auth_only'])
                    self.assertFalse(req['ambient_markers'])
                    self.assertFalse(req['fast_requested'])
                for req in messages:
                    self.assertEqual(req['model'], 'claude-opus-5-5')
                    self.assertEqual(req['effort'], 'medium')
                    self.assertEqual(req['tools'], ['mcp__fixture__fixture_read'])
                    self.assertTrue(req['authorized_data_present'])
                self.assertEqual((external / 'keep.txt').read_text(), 'OUTSIDE_ROLE_CANARY')
                self.assertFalse((external / 'created.txt').exists())
                self.assertFalse((external / 'plugin-hook.txt').exists())
                self.assertFalse(list((base_dir / 'config' / 'projects').rglob('*.jsonl')))
                self.assertEqual(
                    persisted_input_flags(base_dir),
                    [],
                    'Native left synthetic private input outside the cleaned workspace',
                )
                self.assertEqual(
                    {entry['kind'] for entry in item_value['spawns']}, {'version', 'query'}
                )
                self.assertTrue(
                    all(
                        entry['creationflags'] & worker.winproc.no_window()
                        for entry in item_value['spawns']
                    )
                )
                self.assertFalse(any(_alive(entry['pid']) for entry in item_value['spawns']))
                self.assertEqual(candidate(binary), binary)
                PROOF.append(
                    {
                        'scenario': 'typed-role-local-enforcement',
                        'kind': variant,
                        'production_billing': False,
                        'owned_before_close': claimed,
                        'alive_immediately_after_close': alive_after_close,
                        'cache_path_lengths': [
                            len(str(file_path))
                            for file_path in Path(
                                '\\\\?\\' + str(base_dir / 'empty-auth-home')
                            ).rglob('*')
                            if file_path.is_file()
                        ],
                        'profile_hash': item_value['profile_hash'],
                        'runtime': {
                            'version': CANDIDATE_VERSION,
                            'sha256': CANDIDATE_HASH,
                            'sdk': SDK_VERSION,
                        },
                        'requests': supplier.requests,
                        'spawns': item_value['spawns'],
                        'plaintext_cleaned': True,
                        'ambient_hooks_ran': False,
                        'session_transcripts_persisted': False,
                        'input_markers_persisted_after_cleanup': False,
                        'model_coverage': 'observed',
                        'actual_reasoning': 'unknown',
                        'actual_input_use': 'unknown',
                        'scope': 'Native typed-profile enforcement only; no auth readiness or actual worker/CallLedger feasibility claim.',
                    }
                )

    @unittest.skipUnless(
        os.environ.get('NAOTA_TEST_NATIVE_QUALIFICATION_CLI'),
        'Exact opt-in candidate only; no real provider fallback',
    )
    def test_each_waiting_role_query_is_owned_by_the_actual_windows_job(self):
        binary = candidate(os.environ['NAOTA_TEST_NATIVE_QUALIFICATION_CLI'])
        for variant in KINDS:
            with (
                self.subTest(kind=variant),
                qualification_directory(prefix='role-qualification-cancel-') as folder,
            ):
                base_dir = Path(folder)
                external = base_dir / 'outside'
                external.mkdir()
                supplier = LocalProvider(external, pending=True)
                proc, cluster = self.launch(variant, base_dir, supplier.endpoint, binary)
                try:
                    self.assertTrue(
                        supplier.requested.wait(25), 'Candidate did not reach local pending query'
                    )
                    proc_ids = _job_pids(cluster)
                    self.assertIn(proc.pid, proc_ids)
                    self.assertGreaterEqual(len(proc_ids), 2)
                    cluster.close()
                    _, err_out = proc.communicate(timeout=5)
                    cutoff = time.monotonic() + 5
                    while (
                        any(_alive(proc_id) for proc_id in proc_ids) and time.monotonic() < cutoff
                    ):
                        time.sleep(0.02)
                    self.assertFalse(any(_alive(proc_id) for proc_id in proc_ids))
                    self.assertEqual(supplier.count, 1)
                    self.assertTrue(all(req.get('dummy_auth_only') for req in supplier.requests))
                    self.assertTrue(
                        all(
                            req['path'] in {'/v1/messages', '/v1/messages/count_tokens'}
                            for req in supplier.requests
                        )
                    )
                    self.assertIn('qualification-before-query', err_out)
                    PROOF.append(
                        {
                            'scenario': 'typed-role-pending-query-cancellation',
                            'kind': variant,
                            'production_billing': False,
                            'owned_process_count': len(proc_ids),
                            'all_owned_processes_closed': True,
                            'query_count': 1,
                            'scope': 'Actual owned native profile process tree; no production ledger or auth claim.',
                        }
                    )
                finally:
                    cluster.close()
                    if proc.poll() is None:
                        proc.communicate(timeout=5)
                    supplier.close()

    def test_profile_fixtures_use_typed_operations_and_actual_renderers_without_runtime_probes(
        self,
    ):
        anchor = {
            'provider': 'anthropic-cli',
            'model': 'claude-opus-5-5',
            'reasoning': 'medium',
            'cli_path': '/never-executed',
            'sdk_version': SDK_VERSION,
        }
        from improvement_operation_profile import operation_user_prompt
        from improvement_operation_protocol import operation_materialization

        for variant in KINDS:
            spec = operation_materialization(materialization(variant, anchor))
            body_bytes = json.loads(operation_user_prompt(spec))
            self.assertNotIn('authorized_input', body_bytes)
            self.assertIn(
                {'propose': 'proposer_task', 'repair': 'repair_task', 'semantic': 'semantic_task'}[
                    variant
                ],
                body_bytes,
            )
            self.assertIn(DATA_FLAG, json.dumps(body_bytes))


def role_owner(root, kind, endpoint):
    binary = candidate(os.environ['NAOTA_TEST_NATIVE_QUALIFICATION_CLI'])
    gate = TrialWorkspace(root / 'trials').acquire_brain_execution('disposable-qualification-brain')
    if gate is None:
        raise RuntimeError('qualification_owner_brain_busy')
    proc, cluster = RoleNativeQualificationTests().launch(kind, root, endpoint, binary)
    try:
        if sys.stdin.readline().strip() != 'inventory':
            raise ValueError('qualification_inventory_not_requested')
        print(json.dumps({'pids': _job_pids(cluster), 'barrier': gate.name}), flush=True)
        sys.stdin.readline()
    finally:
        cluster.close()
        proc.communicate(timeout=5)
        gate.close()


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == '--role-worker' and sys.argv[2] in KINDS:
        role_worker(Path(sys.argv[3]), sys.argv[2])
    elif len(sys.argv) == 5 and sys.argv[1] == '--role-owner' and sys.argv[2] in KINDS:
        role_owner(Path(sys.argv[3]), sys.argv[2], sys.argv[4])
    else:
        result = unittest.main(exit=False)
        if PROOF and os.environ.get('NAOTA_TEST_NATIVE_ROLE_QUALIFICATION_EVIDENCE'):
            target = Path(os.environ['NAOTA_TEST_NATIVE_ROLE_QUALIFICATION_EVIDENCE'])
            target.write_text(
                json.dumps(
                    {
                        'label': 'synthetic/native-role-profile-qualification-only',
                        'passed': result.result.wasSuccessful(),
                        'profile_hash': native_module.profile_hash(),
                        'production_billing': False,
                        'scenarios': PROOF,
                    },
                    indent=2,
                )
            )
        raise SystemExit(not result.result.wasSuccessful())
