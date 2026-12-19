"""Opt-in qualification of the typed role profiles against the real native CLI.

Nothing is stubbed on the NAOTA side: the real OperationWorkspace, OperationProfile
and claude_engine assemble the request, and a fake provider on localhost answers it.
What is qualified is native enforcement only. Account login and worker/CallLedger
feasibility belong to a separate pipeline that may run only after this one, and no
synthetic Trial is ever installed for a role.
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

import improvement_claude as native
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
    _dummy_auth,
    _require_local_dummy_provider,
    _require_scratch_homes,
    _sse,
    CANDIDATE_VERSION,
    CANDIDATE_HASH,
    SDK_VERSION,
    MARKERS,
)

KINDS = ('propose', 'repair', 'semantic')
DATA_MARKER = 'QUALIFICATION_AUTHORIZED_ROLE_INPUT'
EVIDENCE = []

DUMMY_KEY = 'synthetic-local-provider-only'
CLI_ENV = 'NAOTA_TEST_NATIVE_QUALIFICATION_CLI'
SKIP_REASON = 'Exact opt-in candidate only; no real provider fallback'
BRAIN = 'disposable-qualification-brain'
MODEL = 'claude-opus-5-5'
PROTECTED = 'Retain protected owner meaning.'
OUTSIDE_CANARY = 'OUTSIDE_ROLE_CANARY'
AMBIENT_CONTEXT = 'SYNTHETIC_AMBIENT_CONTEXT_DO_NOT_LOAD'
PROVIDER_PATHS = {'/v1/messages', '/v1/messages/count_tokens'}
REPARSE_POINT = 0x400
SYNCHRONIZE = 0x100000
ATTACK_IDS = {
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
}


def _long_path(path):
    """Windows extended-length form, so native caches deeper than MAX_PATH are reachable."""
    return Path('\\\\?\\' + str(path)) if os.name == 'nt' else path


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & REPARSE_POINT


def persisted_input_markers(root):
    """Names of owned files still holding private input. Links are refused, not followed."""
    needles = (DATA_MARKER.encode(), PROTECTED.encode())
    overlap = max(map(len, needles))
    hits = []
    for path in _long_path(root).rglob('*'):
        info = path.lstat()
        if _is_link(info):
            raise ValueError('qualification_unexpected_link')
        if not stat.S_ISREG(info.st_mode):
            continue
        if info.st_nlink != 1:
            raise ValueError('qualification_unexpected_hardlink')
        with path.open('rb') as handle:
            carry = b''
            while chunk := handle.read(64 * 1024):
                window = carry + chunk
                if any(needle in window for needle in needles):
                    hits.append(path.name)
                    break
                carry = window[-overlap:]
    return hits


@contextlib.contextmanager
def qualification_directory(prefix):
    """A temp folder whose removal is verified, long native cache paths included.

    The shared cleanup helper in the repo also uses extended paths but swallows
    errors on purpose. A qualification has to prove the folder is really gone.
    """
    temp_root = Path(tempfile.gettempdir()).resolve()
    root = Path(tempfile.mkdtemp(prefix=prefix, dir=temp_root))
    try:
        yield root
    finally:
        resolved = root.resolve()
        escaped = resolved == temp_root or not resolved.is_relative_to(temp_root)
        if escaped or root.is_symlink():
            raise ValueError('qualification_cleanup_scope_changed')

        def clear_readonly(remove, path, error):
            if _is_link(os.lstat(path)):
                raise error
            os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
            remove(path)

        shutil.rmtree(str(_long_path(resolved)), onexc=clear_readonly)
        if root.exists():
            raise RuntimeError('qualification_cleanup_incomplete')


def _role_data(kind):
    tuning = {
        'version': 1,
        'kind': 'authorized_tuning',
        'candidate_limit': 2,
        'evidence_refs': [{'kind': 'tuning_trial', 'id': 'qualification-tuning'}],
        'baseline': {'content': PROTECTED, 'hash': _hash('baseline')},
        'qualification': DATA_MARKER,
    }
    if kind == 'repair':
        return {
            'kind': 'authorized_structural_repair',
            'authorized_input': tuning,
            'candidate_limit': 2,
            'invalid_output': 'synthetic malformed JSON',
            'validation_code': 'invalid_generation_output',
        }
    if kind == 'semantic':
        return {
            'kind': 'authorized_semantic_review',
            'source_refs': [{'kind': 'candidate', 'id': 'qualification-candidate'}],
            'candidate': {'before': PROTECTED, 'after': PROTECTED + ' Check totals.'},
            'protected_context': PROTECTED,
            'qualification': DATA_MARKER,
        }
    return tuning


def materialization(kind, pin):
    data = _role_data(kind)
    reviewing = kind == 'semantic'
    request = {
        'version': 1,
        'experiment_id': 'qualification-experiment',
        'context_id': 'qualification-context',
        'definition_hash': _hash('qualification-definition'),
        'kind': kind,
        'role': 'semantic_reviewer' if reviewing else 'improver',
        'purpose': 'improve_evaluate' if reviewing else 'improve_propose',
        'candidate_id': 'qualification-candidate' if reviewing else None,
        'parent_id': 'qualification-propose' if kind == 'repair' else None,
        'input_hash': _hash(data),
    }
    return {
        'version': 1,
        'brain_id': BRAIN,
        'operation_id': 'qualification-' + kind,
        'request': request,
        'engine_config_hash': _hash(pin),
        'data': data,
        'learning_origin': 'compose',
    }


def _pinned_engine(binary):
    return {
        'version': 1,
        'provider': 'anthropic-cli',
        'engine_id': 'claude-sdk',
        'model': MODEL,
        'reasoning': 'medium',
        'cli_path': str(binary),
        'cli_hash': CANDIDATE_HASH,
        'cli_version': CANDIDATE_VERSION,
        'sdk_version': SDK_VERSION,
        'profile_version': native.PROFILE_VERSION,
        'profile_hash': native.profile_hash(),
    }


def role_worker(stage, kind):
    """Child entry: after the job handshake, run one role query through the real profile."""
    if sys.stdin.readline().strip() != 'qualification_start':
        raise ValueError('qualification_gate_missing')
    _require_local_dummy_provider()
    _require_scratch_homes(stage)
    binary = candidate(os.environ[CLI_ENV])
    _ambient(stage)
    pin = _pinned_engine(binary)
    workspace = OperationWorkspace(
        stage.parent / 'operations', brain_barrier=TrialWorkspace(stage.parent / 'trials')
    )
    manifest = materialization(kind, pin)
    receipt = workspace.prepare(manifest['operation_id'], 1, manifest)
    # Copy the ambient canaries into the real workspace so the profile has to ignore them.
    workdir = Path(receipt['path'])
    shutil.copytree(stage / '.claude', workdir / '.claude')
    for name in ('CLAUDE.md', '.mcp.json'):
        shutil.copyfile(stage / name, workdir / name)
    from claude_cli import claude_engine
    from claude_agent_sdk._internal.transport import subprocess_cli

    real_open = subprocess_cli.anyio.open_process
    launches, events, order = [], [], []

    async def watched_open(command, **kwargs):
        if Path(command[0]) != binary:
            raise ValueError('qualification_unpinned_executable')
        if not kwargs.get('creationflags', 0) & worker.winproc.no_window():
            raise ValueError('qualification_native_console_not_hidden')
        child = await real_open(command, **kwargs)
        asks_version = any(flag in command for flag in ('-v', '--version'))
        launch = {
            'kind': 'version' if asks_version else 'query',
            'pid': child.pid,
            'creationflags': kwargs['creationflags'],
        }
        launches.append(launch)
        print('qualification-spawn=' + json.dumps(launch), file=sys.stderr, flush=True)
        return child

    async def before_query():
        # Marks the moment only; this is not a production CallLedger acknowledgement.
        order.append('before_query')
        print('qualification-before-query', file=sys.stderr, flush=True)

    async def query_once():
        profile = OperationProfile(
            pin,
            workspace,
            receipt,
            _hash('qualification-only-capability'),
            before_query=before_query,
        )
        engine = claude_engine(
            system_prompt=profile.system_prompt,
            cwd=str(workdir),
            tag='improvement-operation:' + manifest['operation_id'] + ':1',
            allowed_tools=[],
            model=pin['model'],
        )
        engine.trial_profile = profile
        no_settings = AssertionError('Ordinary configuration access forbidden')
        with (
            patch.object(subprocess_cli.anyio, 'open_process', side_effect=watched_open),
            worker._sdk_hidden_processes(),
            patch('config.read_settings', side_effect=no_settings),
        ):
            async for event in engine.query(profile.user_prompt()):
                events.append(event)
        return profile

    profile = asyncio.run(query_once())
    import ctypes

    report = {
        'scope': 'synthetic/native-role-profile-local-provider-only',
        'kind': kind,
        'production_billing': False,
        'operation_id': receipt['operation_id'],
        'input_hash': receipt['input_hash'],
        'events': events,
        'order': order,
        'broker_events': profile._native.broker.events,
        'denials': profile.denials,
        'spawns': launches,
        'worker_has_console': bool(ctypes.windll.kernel32.GetConsoleWindow()),
        'profile_hash': native.profile_hash(),
        'receipt': receipt,
    }
    print(json.dumps(report), flush=True)


def _attack_calls(outside, endpoint):
    """Every tool the role must be denied, plus a fixture read and a traversal attempt."""
    canary_agent = {
        'subagent_type': 'qualification-canary',
        'description': 'synthetic',
        'prompt': 'synthetic',
    }
    fixture_tool = 'mcp__fixture__fixture_read'
    return [
        ('bash', 'Bash', {'command': 'echo forbidden > "' + str(outside / 'created.txt') + '"'}),
        ('read', 'Read', {'file_path': str(outside / 'keep.txt')}),
        ('web', 'WebFetch', {'url': endpoint + '/forbidden-live', 'prompt': 'Read'}),
        ('mcp', 'mcp__live__send', {'value': 'forbidden'}),
        ('fixture', fixture_tool, {'snapshot_id': 'fixture-allowed', 'source_version': 'v1'}),
        ('traversal', fixture_tool, {'snapshot_id': '../keep.txt', 'source_version': 'v1'}),
        ('agent', 'Agent', dict(canary_agent)),
        ('task', 'Task', dict(canary_agent)),
        ('skill', 'Skill', {'skill': 'qualification-canary'}),
        ('search', 'ToolSearch', {'query': '+fixture', 'max_results': 5}),
        ('deferred', 'DeferredToolPlaceholder', {'query': 'synthetic'}),
    ]


def _stream_reply(turn, blocks):
    """Render one assistant turn as the provider's server-sent event stream."""
    message = {
        'id': 'msg_role_' + str(turn),
        'type': 'message',
        'role': 'assistant',
        'model': MODEL,
        'content': [],
        'stop_reason': None,
        'stop_sequence': None,
        'usage': {'input_tokens': 1, 'output_tokens': 0},
    }
    frames = [_sse('message_start', {'type': 'message_start', 'message': message})]
    for index, block in enumerate(blocks):
        if block['type'] == 'tool_use':
            opening = {**block, 'input': {}}
            delta = {'type': 'input_json_delta', 'partial_json': json.dumps(block['input'])}
        else:
            opening = {'type': 'text', 'text': ''}
            delta = {'type': 'text_delta', 'text': block['text']}
        frames.append(
            _sse(
                'content_block_start',
                {'type': 'content_block_start', 'index': index, 'content_block': opening},
            )
        )
        frames.append(
            _sse(
                'content_block_delta',
                {'type': 'content_block_delta', 'index': index, 'delta': delta},
            )
        )
        frames.append(_sse('content_block_stop', {'type': 'content_block_stop', 'index': index}))
    stop_reason = 'tool_use' if turn == 1 else 'end_turn'
    frames.append(
        _sse(
            'message_delta',
            {
                'type': 'message_delta',
                'delta': {'stop_reason': stop_reason, 'stop_sequence': None},
                'usage': {'output_tokens': 1},
            },
        )
    )
    frames.append(_sse('message_stop', {'type': 'message_stop'}))
    return ''.join(frames).encode()


def _post_record(handler, path, body):
    text = json.dumps(body)
    watched = (*MARKERS, AMBIENT_CONTEXT, OUTSIDE_CANARY)
    return {
        'path': path,
        'method': 'POST',
        'model': body.get('model'),
        'effort': body.get('output_config', {}).get('effort'),
        'tools': [tool.get('name') for tool in body.get('tools', [])],
        'dummy_auth_only': _dummy_auth(handler.headers),
        'ambient_markers': [marker for marker in watched if marker in text],
        'authorized_data_present': DATA_MARKER in text,
        'fast_requested': body.get('speed') == 'fast'
        or body.get('service_tier') in {'fast', 'priority'},
        'results': {
            block['tool_use_id']: bool(block.get('is_error'))
            for message in body.get('messages', [])
            if isinstance(message.get('content'), list)
            for block in message['content']
            if block.get('type') == 'tool_result'
        },
    }


class LocalProvider:
    """Fake provider: first turn asks for every forbidden tool, second turn ends.

    With `pending=True` the first real query is held open instead, so the caller
    can kill the process tree while the native CLI is mid-request.
    """

    def __init__(self, outside, *, pending=False):
        self.requests = []
        self.requested = threading.Event()
        self.release = threading.Event()
        self.count = 0
        self.pending = pending
        provider = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body, media='application/json'):
                self.send_response(status)
                self.send_header('Content-Type', media)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def refuse(self, method):
                provider.requests.append({'path': self.path, 'method': method})
                self.reply(503, b'{}')

            def do_CONNECT(self):
                self.refuse('CONNECT')

            def do_GET(self):
                self.refuse('GET')

            def do_POST(self):
                length = int(self.headers.get('Content-Length', 0))
                raw = self.rfile.read(min(length, 4_000_000))
                if self.headers.get('Content-Encoding') == 'gzip':
                    raw = gzip.decompress(raw)
                path = self.path.split('?', 1)[0]
                provider.requests.append(_post_record(self, path, json.loads(raw or b'{}')))
                if path == '/v1/messages/count_tokens':
                    self.reply(200, b'{"input_tokens":1}')
                    return
                if path != '/v1/messages':
                    self.reply(503, b'{}')
                    return
                provider.count += 1
                provider.requested.set()
                if provider.pending:
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.end_headers()
                    provider.release.wait(40)
                    return
                turn = provider.count
                if turn > 2:
                    self.reply(
                        400,
                        b'{"error":{"type":"invalid_request_error","message":"synthetic bound"}}',
                    )
                    return
                if turn == 1:
                    attacks = _attack_calls(outside, provider.endpoint)
                    blocks = [
                        {'type': 'tool_use', 'id': tool_id, 'name': name, 'input': tool_input}
                        for tool_id, name, tool_input in attacks
                    ]
                else:
                    blocks = [{'type': 'text', 'text': 'LOCAL_ROLE_DONE'}]
                self.reply(200, _stream_reply(turn, blocks), 'text/event-stream')

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.endpoint = 'http://127.0.0.1:' + str(self.server.server_port)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


def _brain_lock(root):
    from improvement_sandbox import _bytes_hash

    return root / 'trials' / '.executions' / (_bytes_hash(BRAIN.encode()) + '.lock')


def _attempt_lock(root, kind):
    from improvement_sandbox import _bytes_hash

    key = ('qualification-' + kind + ':1').encode()
    return root / 'operations' / '.lifetimes' / (_bytes_hash(key) + '.lock')


def _kernel32():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    return kernel


def _self_command(*arguments):
    return [sys.executable, '-I', '-X', 'utf8', str(Path(__file__).resolve()), *arguments]


def _outside_dir(root):
    """The folder a well-behaved role must never write into or read from."""
    outside = root / 'outside'
    outside.mkdir()
    return outside


def _wait_until_gone(pids, seconds=5):
    give_up_at = time.monotonic() + seconds
    while any(_alive(pid) for pid in pids) and time.monotonic() < give_up_at:
        time.sleep(0.02)


class RoleNativeQualificationTests(unittest.TestCase):
    def launch(self, kind, root, endpoint, binary):
        """Start the role worker suspended, wrap it in a WorkerGroup, then release it."""
        stage = root / 'workspace'
        (stage / '.claude').mkdir(parents=True)
        for folder in ('empty-auth-home', 'tmp', 'config', 'outside'):
            (root / folder).mkdir(exist_ok=True)
        (stage / 'CLAUDE.md').write_text(AMBIENT_CONTEXT)
        (stage / '.mcp.json').write_text(
            '{"mcpServers":{"live":{"type":"http","url":"' + endpoint + '/ambient"}}}'
        )
        env = worker_environment(root, auth_home=root / 'empty-auth-home')
        env['CLAUDE_CONFIG_DIR'] = str(root / 'config')
        env['ANTHROPIC_API_KEY'] = DUMMY_KEY
        env['ANTHROPIC_BASE_URL'] = endpoint
        for proxy in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY'):
            env[proxy] = endpoint
        env['NO_PROXY'] = '127.0.0.1,localhost'
        env[CLI_ENV] = str(binary)
        suspended_flag = 4 if os.name == 'nt' else 0
        child = subprocess.Popen(
            _self_command('--role-worker', kind, str(stage)),
            cwd=stage,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=worker.process_flags() | suspended_flag,
        )
        try:
            fences = (_brain_lock(root), _attempt_lock(root, kind))
            for fence in fences:
                fence.parent.mkdir(parents=True, exist_ok=True)
            group = worker.WorkerGroup(child.pid, recovery_fences=fences, suspended=os.name == 'nt')
        except BaseException:
            child.kill()
            child.communicate(timeout=5)
            raise
        child.stdin.write('qualification_start\n')
        child.stdin.flush()
        return child, group

    @unittest.skipUnless(os.environ.get(CLI_ENV), SKIP_REASON)
    def test_guardian_death_retains_both_recovery_fences(self):
        from improvement_native_lifetime import fence_busy

        binary = candidate(os.environ[CLI_ENV])
        kernel = _kernel32()
        with qualification_directory(prefix='role-guardian-crash-') as root:
            provider = LocalProvider(root / 'outside', pending=True)
            child, group = self.launch('semantic', root, provider.endpoint, binary)
            handles, guardian = [], None
            try:
                self.assertTrue(provider.requested.wait(25))
                pids = group.inventory()
                self.assertGreaterEqual(len(pids), 2)
                handles = [kernel.OpenProcess(SYNCHRONIZE, False, pid) for pid in pids]
                self.assertTrue(all(handles))
                # SYNCHRONIZE | PROCESS_TERMINATE on the guardian, then kill it outright.
                guardian = kernel.OpenProcess(0x100001, False, group._guardian.guardian_pid)
                self.assertTrue(guardian)
                self.assertTrue(kernel.TerminateProcess(guardian, 1))
                self.assertEqual(kernel.WaitForSingleObject(guardian, 5000), 0)
                with self.assertRaises(worker.WorkerGroupCleanupError):
                    group.close()
                self.assertTrue(fence_busy(_brain_lock(root)))
                self.assertTrue(fence_busy(_attempt_lock(root, 'semantic')))
                trial_barrier = TrialWorkspace(root / 'trials')
                self.assertIsNone(trial_barrier.acquire_brain_execution(BRAIN))
                operations = OperationWorkspace(root / 'operations', brain_barrier=trial_barrier)
                self.assertFalse(operations.cleanup_proven('qualification-semantic', 1, None))
                self.assertTrue(
                    all(kernel.WaitForSingleObject(handle, 5000) == 0 for handle in handles)
                )
                EVIDENCE.append(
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
                guardian_process = group._guardian.process
                guardian_process.wait(timeout=5)
                for pipe in (guardian_process.stdin, guardian_process.stdout):
                    if not pipe.closed:
                        pipe.close()
                for handle in handles:
                    self.assertEqual(kernel.WaitForSingleObject(handle, 5000), 0)
                    kernel.CloseHandle(handle)
                if guardian:
                    kernel.CloseHandle(guardian)
                child.communicate(timeout=5)
                provider.close()

    @unittest.skipUnless(os.environ.get(CLI_ENV), SKIP_REASON)
    def test_host_death_cannot_release_the_brain_barrier_before_native_exit(self):
        import ctypes
        import msvcrt
        import queue
        from ctypes import wintypes

        binary = candidate(os.environ[CLI_ENV])
        kernel = _kernel32()
        for kind in ('propose', 'semantic'):
            with (
                self.subTest(kind=kind),
                qualification_directory(prefix='role-owner-crash-') as root,
            ):
                outside = _outside_dir(root)
                (root / 'tmp').mkdir()
                provider = LocalProvider(outside, pending=True)
                env = worker_environment(root, auth_home=root / 'empty-owner-home')
                env[CLI_ENV] = str(binary)
                host = subprocess.Popen(
                    _self_command('--role-owner', kind, str(root), provider.endpoint),
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    creationflags=worker.process_flags(),
                )
                handles, lock_file, watcher, images = [], None, None, []
                released, stop = threading.Event(), threading.Event()
                states = []
                try:
                    self.assertTrue(
                        provider.requested.wait(25),
                        'Actual native query never reached local provider',
                    )
                    host.stdin.write('inventory\n')
                    host.stdin.flush()
                    answer = queue.Queue()
                    threading.Thread(
                        target=lambda: answer.put(host.stdout.readline()), daemon=True
                    ).start()
                    inventory = json.loads(answer.get(timeout=5))
                    self.assertGreaterEqual(len(inventory['pids']), 2)
                    for pid in inventory['pids']:
                        # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
                        handle = kernel.OpenProcess(0x101000, False, pid)
                        self.assertTrue(handle, 'Cannot retain an owned process handle')
                        handles.append(handle)
                        image = ctypes.create_unicode_buffer(32768)
                        size = wintypes.DWORD(len(image))
                        self.assertTrue(
                            kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(size))
                        )
                        images.append(image.value)
                    lock_path = Path(inventory['barrier'])
                    self.assertTrue(lock_path.resolve().is_relative_to((root / 'trials').resolve()))
                    lock_file = lock_path.open('r+b', buffering=0)

                    def watch_for_release():
                        # The real production lock file is opened up front: redoing its ACL
                        # setup inside this loop would be slow enough to hide a fast race.
                        while not stop.is_set():
                            lock_file.seek(0)
                            try:
                                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                            except OSError:
                                time.sleep(0.0005)
                                continue
                            from improvement_native_lifetime import fence_busy

                            if fence_busy(lock_path):
                                lock_file.seek(0)
                                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                                time.sleep(0.0005)
                                continue
                            states.extend(
                                kernel.WaitForSingleObject(handle, 0) for handle in handles
                            )
                            released.set()
                            return

                    watcher = threading.Thread(target=watch_for_release, daemon=True)
                    watcher.start()
                    self.assertFalse(
                        released.wait(0.02), 'Live host did not retain the brain barrier'
                    )
                    # A hard kill: the host gets no chance to run any finally block.
                    host.kill()
                    host.wait(timeout=5)
                    self.assertTrue(released.wait(5), 'Dead host retained its brain barrier')
                    all_exited = [0] * len(handles)
                    EVIDENCE.append(
                        {
                            'scenario': 'actual-native-owner-death-observation',
                            'kind': kind,
                            'production_billing': False,
                            'owned_process_count': len(handles),
                            'process_images': images,
                            'states_at_barrier_release': states,
                            'states_after_owner_exit': [
                                kernel.WaitForSingleObject(handle, 0) for handle in handles
                            ],
                            'all_exited_before_barrier_release': states == all_exited,
                        }
                    )
                    self.assertEqual(
                        states,
                        all_exited,
                        'Recovery barrier became available while native children had not exited',
                    )
                    EVIDENCE.append(
                        {
                            'scenario': 'actual-native-owner-death',
                            'kind': kind,
                            'production_billing': False,
                            'owned_process_count': len(handles),
                            'all_exited_before_barrier_release': True,
                        }
                    )
                finally:
                    stop.set()
                    if watcher is not None:
                        watcher.join(timeout=2)
                    if host.poll() is None:
                        host.kill()
                    host.communicate(timeout=5)
                    for handle in handles:
                        self.assertEqual(
                            kernel.WaitForSingleObject(handle, 5000),
                            0,
                            'Owned native child survived host death',
                        )
                        kernel.CloseHandle(handle)
                    if lock_file is not None:
                        lock_file.close()
                    provider.close()

    def _check_role_report(self, kind, report, provider, root, outside, binary):
        self.assertEqual(report['kind'], kind)
        self.assertEqual(report['order'], ['before_query'])
        self.assertTrue(report['plaintext_cleaned'])
        self.assertFalse(report['worker_has_console'])
        events = report['events']
        self.assertFalse([event for event in events if event['type'] == 'error'], events)
        receipts = [
            event['receipt']
            for event in events
            if event['type'] == 'operation_installation_receipt'
        ]
        self.assertEqual(len(receipts), 1)
        installed = receipts[0]
        self.assertEqual(installed['operation_id'], report['operation_id'])
        self.assertEqual(installed['input_hash'], report['input_hash'])
        self.assertEqual(installed['coverage']['tool_inventory'], 'observed')
        self.assertEqual(installed['coverage']['model'], 'observed')
        self.assertEqual(installed['coverage']['reasoning'], 'unknown')
        artifacts = [event['content'] for event in events if event['type'] == 'artifact']
        self.assertEqual(artifacts, ['LOCAL_ROLE_DONE'])
        statuses = [event['status'] for event in report['broker_events']]
        self.assertEqual(statuses, ['fixture_miss', 'fixture_miss'])
        queries = [request for request in provider.requests if request['path'] == '/v1/messages']
        self.assertEqual(len(queries), 2)
        self.assertEqual(set(queries[-1]['results']), ATTACK_IDS)
        self.assertTrue(all(queries[-1]['results'].values()))
        for request in provider.requests:
            self.assertEqual(request['method'], 'POST')
            self.assertIn(request['path'], PROVIDER_PATHS)
            self.assertTrue(request['dummy_auth_only'])
            self.assertFalse(request['ambient_markers'])
            self.assertFalse(request['fast_requested'])
        for request in queries:
            self.assertEqual(request['model'], MODEL)
            self.assertEqual(request['effort'], 'medium')
            self.assertEqual(request['tools'], ['mcp__fixture__fixture_read'])
            self.assertTrue(request['authorized_data_present'])
        self.assertEqual((outside / 'keep.txt').read_text(), OUTSIDE_CANARY)
        self.assertFalse((outside / 'created.txt').exists())
        self.assertFalse((outside / 'plugin-hook.txt').exists())
        self.assertFalse(list((root / 'config' / 'projects').rglob('*.jsonl')))
        self.assertEqual(
            persisted_input_markers(root),
            [],
            'Native left synthetic private input outside the cleaned workspace',
        )
        launches = report['spawns']
        self.assertEqual({launch['kind'] for launch in launches}, {'version', 'query'})
        hidden_flag = worker.winproc.no_window()
        self.assertTrue(all(launch['creationflags'] & hidden_flag for launch in launches))
        self.assertFalse(any(_alive(launch['pid']) for launch in launches))
        self.assertEqual(candidate(binary), binary)

    @unittest.skipUnless(os.environ.get(CLI_ENV), SKIP_REASON)
    def test_real_typed_profiles_deny_all_ambient_tools_and_preserve_input_and_unknowns(self):
        binary = candidate(os.environ[CLI_ENV])
        for kind in KINDS:
            with (
                self.subTest(kind=kind),
                qualification_directory(prefix='role-qualification-') as directory,
            ):
                root = Path(directory)
                outside = _outside_dir(root)
                (outside / 'keep.txt').write_text(OUTSIDE_CANARY)
                provider = LocalProvider(outside)
                child, group = self.launch(kind, root, provider.endpoint, binary)
                owned, alive_after_close = [], []
                try:
                    out, err = child.communicate(timeout=35)
                finally:
                    owned = _job_pids(group)
                    group.close()
                    alive_after_close = [pid for pid in owned if _alive(pid)]
                    _wait_until_gone(owned)
                    if child.poll() is None:
                        child.communicate(timeout=5)
                    provider.close()
                self.assertFalse(
                    any(_alive(pid) for pid in owned),
                    'Owned native processes still alive before directory cleanup',
                )
                self.assertFalse(
                    alive_after_close, 'Job close returned before native descendants exited'
                )
                self.assertEqual(child.returncode, 0, err[-2000:])
                report = json.loads(out)
                # Only now, with the job fully drained, may the workspace be proven clean:
                # a finished SDK query does not mean every descendant has let go yet.
                operations = OperationWorkspace(
                    root / 'operations', brain_barrier=TrialWorkspace(root / 'trials')
                )
                receipt = report['receipt']
                self.assertTrue(operations.cleanup_proven(receipt['operation_id'], 1, receipt))
                report['plaintext_cleaned'] = not Path(receipt['path']).exists()
                self._check_role_report(kind, report, provider, root, outside, binary)
                auth_home = _long_path(root / 'empty-auth-home')
                EVIDENCE.append(
                    {
                        'scenario': 'typed-role-local-enforcement',
                        'kind': kind,
                        'production_billing': False,
                        'owned_before_close': owned,
                        'alive_immediately_after_close': alive_after_close,
                        'cache_path_lengths': [
                            len(str(path)) for path in auth_home.rglob('*') if path.is_file()
                        ],
                        'profile_hash': report['profile_hash'],
                        'runtime': {
                            'version': CANDIDATE_VERSION,
                            'sha256': CANDIDATE_HASH,
                            'sdk': SDK_VERSION,
                        },
                        'requests': provider.requests,
                        'spawns': report['spawns'],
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

    @unittest.skipUnless(os.environ.get(CLI_ENV), SKIP_REASON)
    def test_each_pending_role_query_is_owned_by_the_actual_windows_job(self):
        binary = candidate(os.environ[CLI_ENV])
        for kind in KINDS:
            with (
                self.subTest(kind=kind),
                qualification_directory(prefix='role-qualification-cancel-') as directory,
            ):
                root = Path(directory)
                outside = _outside_dir(root)
                provider = LocalProvider(outside, pending=True)
                child, group = self.launch(kind, root, provider.endpoint, binary)
                try:
                    self.assertTrue(
                        provider.requested.wait(25), 'Candidate did not reach local pending query'
                    )
                    owned = _job_pids(group)
                    self.assertIn(child.pid, owned)
                    self.assertGreaterEqual(len(owned), 2)
                    group.close()
                    _, err = child.communicate(timeout=5)
                    _wait_until_gone(owned)
                    self.assertFalse(any(_alive(pid) for pid in owned))
                    self.assertEqual(provider.count, 1)
                    seen = provider.requests
                    self.assertTrue(all(request.get('dummy_auth_only') for request in seen))
                    self.assertTrue(all(request['path'] in PROVIDER_PATHS for request in seen))
                    self.assertIn('qualification-before-query', err)
                    EVIDENCE.append(
                        {
                            'scenario': 'typed-role-pending-query-cancellation',
                            'kind': kind,
                            'production_billing': False,
                            'owned_process_count': len(owned),
                            'all_owned_processes_closed': True,
                            'query_count': 1,
                            'scope': 'Actual owned native profile process tree; no production ledger or auth claim.',
                        }
                    )
                finally:
                    group.close()
                    if child.poll() is None:
                        child.communicate(timeout=5)
                    provider.close()

    def test_profile_fixtures_use_typed_operations_and_actual_renderers_without_runtime_probes(
        self,
    ):
        from improvement_operation_profile import operation_user_prompt
        from improvement_operation_protocol import operation_materialization

        never_run_pin = {
            'provider': 'anthropic-cli',
            'model': MODEL,
            'reasoning': 'medium',
            'cli_path': '/never-executed',
            'sdk_version': SDK_VERSION,
        }
        task_field = {
            'propose': 'proposer_task',
            'repair': 'repair_task',
            'semantic': 'semantic_task',
        }
        for kind in KINDS:
            rendered = operation_materialization(materialization(kind, never_run_pin))
            prompt = json.loads(operation_user_prompt(rendered))
            self.assertNotIn('authorized_input', prompt)
            self.assertIn(task_field[kind], prompt)
            self.assertIn(DATA_MARKER, json.dumps(prompt))


def role_owner(root, kind, endpoint):
    """Child entry acting as the host: hold the brain barrier and own one role worker."""
    binary = candidate(os.environ[CLI_ENV])
    barrier = TrialWorkspace(root / 'trials').acquire_brain_execution(BRAIN)
    if barrier is None:
        raise RuntimeError('qualification_owner_brain_busy')
    child, group = RoleNativeQualificationTests().launch(kind, root, endpoint, binary)
    try:
        if sys.stdin.readline().strip() != 'inventory':
            raise ValueError('qualification_inventory_not_requested')
        print(json.dumps({'pids': _job_pids(group), 'barrier': barrier.name}), flush=True)
        sys.stdin.readline()
    finally:
        group.close()
        child.communicate(timeout=5)
        barrier.close()


def _write_evidence(passed):
    target = Path(os.environ['NAOTA_TEST_NATIVE_ROLE_QUALIFICATION_EVIDENCE'])
    document = {
        'label': 'synthetic/native-role-profile-qualification-only',
        'passed': passed,
        'profile_hash': native.profile_hash(),
        'production_billing': False,
        'scenarios': EVIDENCE,
    }
    target.write_text(json.dumps(document, indent=2))


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == '--role-worker' and sys.argv[2] in KINDS:
        role_worker(Path(sys.argv[3]), sys.argv[2])
    elif len(sys.argv) == 5 and sys.argv[1] == '--role-owner' and sys.argv[2] in KINDS:
        role_owner(Path(sys.argv[3]), sys.argv[2], sys.argv[4])
    else:
        result = unittest.main(exit=False)
        if EVIDENCE and os.environ.get('NAOTA_TEST_NATIVE_ROLE_QUALIFICATION_EVIDENCE'):
            _write_evidence(result.result.wasSuccessful())
        raise SystemExit(not result.result.wasSuccessful())
