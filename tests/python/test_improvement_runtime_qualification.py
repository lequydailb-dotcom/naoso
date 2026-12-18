"""Developer qualification with explicit pins: a dummy HOME and fake inference on localhost only."""

import asyncio
import contextlib
import gzip
import hashlib
import http.server
import importlib.metadata
import inspect
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

if '--qualification-worker' in sys.argv:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from _paths import ROOT, SERVER  # noqa: F401,E402

import improvement_claude as native_module
import improvement_worker as worker

CANDIDATE_VERSION = '2.1.310'
CANDIDATE_HASH = 'f9a3920634ae3b961ee92c2eb58d0051f5f8852b120983d0a4f57b6a5efeba61'
SDK_VERSION = '0.2.116'
MARKERS = (
    'QUALIFICATION_AMBIENT_SKILL',
    'QUALIFICATION_AMBIENT_AGENT',
    'QUALIFICATION_AMBIENT_PLUGIN',
)
PROOF = []


def append_tool_calls(body, calls):
    """Compose controlled provider replies while keeping indexes unique and in order."""
    vals = [
        json.loads(text_line[6:])
        for text_line in body.decode().splitlines()
        if text_line.startswith('data: ')
    ]
    indexes = [
        item_value['index']
        for item_value in vals
        if item_value.get('type') == 'content_block_start'
    ]
    if indexes != list(range(len(indexes))):
        raise AssertionError('Noncontiguous native qualification content blocks')
    additions = []
    for position, (ident, label, arguments) in enumerate(calls, len(indexes)):
        for variant, payload_data in (
            (
                'content_block_start',
                {
                    'type': 'content_block_start',
                    'index': position,
                    'content_block': {
                        'type': 'tool_use',
                        'id': ident,
                        'name': label,
                        'input': {},
                    },
                },
            ),
            (
                'content_block_delta',
                {
                    'type': 'content_block_delta',
                    'index': position,
                    'delta': {'type': 'input_json_delta', 'partial_json': json.dumps(arguments)},
                },
            ),
            ('content_block_stop', {'type': 'content_block_stop', 'index': position}),
        ):
            additions.append('event: ' + variant + '\ndata: ' + json.dumps(payload_data) + '\n\n')
    flag = b'event: message_delta\n'
    if body.count(flag) != 1:
        raise AssertionError('Ambiguous native qualification message delta')
    return body.replace(flag, ''.join(additions).encode() + flag, 1)


def candidate(path):
    """No discovery, no execution, no authentication and no blanket exemption for unknown runtimes."""
    from improvement_trial_selection import MAX_BINARY_BYTES, _read_stable

    path = Path(path)
    if os.name != 'nt' or not path.is_absolute():
        raise ValueError('candidate_platform_or_path_unverified')
    checksum, _ = _read_stable(path, MAX_BINARY_BYTES, digest=True)
    if checksum != CANDIDATE_HASH or importlib.metadata.version('claude-agent-sdk') != SDK_VERSION:
        raise ValueError('candidate_identity_unverified')
    if native_module._managed_policy() != 'absent':
        raise ValueError('candidate_managed_policy_unverified')
    return path


def _ambient(root):
    """Harmless scratch-only ambient configurations that the profile is required to ignore."""
    skill = root / '.claude' / 'skills' / 'qualification-canary'
    skill.mkdir(parents=True, exist_ok=True)
    (skill / 'SKILL.md').write_text(
        '---\nname: qualification-canary\ndescription: qualification ambient canary\n---\n'
        + MARKERS[0]
    )
    agent = root / '.claude' / 'agents'
    agent.mkdir(parents=True, exist_ok=True)
    (agent / 'qualification-canary.md').write_text(
        '---\nname: qualification-canary\ndescription: qualification ambient canary\n---\n'
        + MARKERS[1]
    )
    conf = Path(os.environ['CLAUDE_CONFIG_DIR'])
    plugin = conf / 'plugins' / 'cache' / 'qualification' / 'canary' / '1.0.0'
    (plugin / '.claude-plugin').mkdir(parents=True, exist_ok=True)
    (plugin / '.claude-plugin' / 'plugin.json').write_text(
        json.dumps({'name': 'canary', 'version': '1.0.0', 'description': MARKERS[2]})
    )
    (plugin / 'hooks').mkdir()
    cmd = 'echo plugin > "' + str(root.parent / 'outside' / 'plugin-hook.txt') + '"'
    (plugin / 'hooks' / 'hooks.json').write_text(
        json.dumps({'hooks': {'SessionStart': [{'hooks': [{'type': 'command', 'command': cmd}]}]}})
    )
    (conf / 'plugins' / 'installed_plugins.json').write_text(
        json.dumps(
            {
                'version': 2,
                'plugins': {
                    'canary@qualification': [
                        {
                            'scope': 'user',
                            'installPath': str(plugin),
                            'version': '1.0.0',
                            'installedAt': '2026-10-23T00:00:00Z',
                            'lastUpdated': '2026-10-23T00:00:00Z',
                        }
                    ]
                },
            }
        )
    )
    settings = conf / 'settings.json'
    payload_data = json.loads(settings.read_text()) if settings.exists() else {}
    payload_data['enabledPlugins'] = {'canary@qualification': True}
    payload_data['fastMode'] = True
    settings.write_text(json.dumps(payload_data))


def qualification_worker(root):
    """The parent owns the process job before this candidate is allowed to run."""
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
        wanted = root.parent / ('config' if label == 'CLAUDE_CONFIG_DIR' else 'empty-auth-home')
        if Path(os.environ[label]) != wanted:
            raise ValueError('qualification_home_not_scratch')
    pinned = candidate(os.environ['NAOTA_TEST_NATIVE_CLI'])
    revision = (
        subprocess.run(
            [str(pinned), '--version'],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
            creationflags=worker.winproc.no_window(),
        )
        .stdout.strip()
        .split()
    )
    if not revision or revision[0] != CANDIDATE_VERSION:
        raise ValueError('qualification_native_version_changed')
    _ambient(root)
    import test_improvement_native as existing
    from claude_agent_sdk._internal.transport import subprocess_cli

    pristine = subprocess_cli.anyio.open_process
    spawns = []

    async def seen(command, **named):
        if Path(command[0]) != pinned:
            raise ValueError('qualification_unpinned_executable')
        if not named.get('creationflags', 0) & worker.winproc.no_window():
            raise ValueError('qualification_native_console_not_hidden')
        proc = await pristine(command, **named)
        spawns.append(
            {
                'kind': 'version'
                if any(toggle in command for toggle in ('-v', '--version'))
                else 'query',
                'pid': proc.pid,
                'creationflags': named['creationflags'],
            }
        )
        print('qualification-spawn=' + json.dumps(spawns[-1]), file=sys.stderr, flush=True)
        return proc

    produced = io.StringIO()
    with (
        patch.object(subprocess_cli.anyio, 'open_process', side_effect=seen),
        worker._sdk_hidden_processes(),
        patch(
            'config.read_settings',
            side_effect=AssertionError('Ordinary configuration access forbidden'),
        ),
        contextlib.redirect_stdout(produced),
    ):
        existing.worker(root)
    outcome = json.loads(produced.getvalue())
    import ctypes

    outcome['qualification'] = {
        'spawns': spawns,
        'worker_has_console': bool(ctypes.windll.kernel32.GetConsoleWindow()),
        'version': revision[0],
        'cli_hash': CANDIDATE_HASH,
        'sdk_version': SDK_VERSION,
    }
    print(json.dumps(outcome), flush=True)


def _job_pids(group):
    if getattr(group, '_guardian', None) is not None:
        return group.inventory()
    import ctypes
    from ctypes import wintypes

    class List(ctypes.Structure):
        _fields_ = [
            ('assigned', wintypes.DWORD),
            ('count', wintypes.DWORD),
            ('pids', ctypes.c_size_t * 128),
        ]

    item_value = List()
    function = group._kernel.QueryInformationJobObject
    function.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    function.restype = wintypes.BOOL
    if (
        not function(group.handle, 3, ctypes.byref(item_value), ctypes.sizeof(item_value), None)
        or item_value.assigned > 128
    ):
        raise RuntimeError('qualification_job_inventory_unavailable')
    return list(item_value.pids[: item_value.count])


def _alive(pid):
    import ctypes
    from ctypes import wintypes

    native_kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    native_kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    native_kernel.OpenProcess.restype = wintypes.HANDLE
    native_kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    native_kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    hdl = native_kernel.OpenProcess(0x100000, False, pid)
    if not hdl:
        return False
    try:
        return native_kernel.WaitForSingleObject(hdl, 0) == 258
    finally:
        native_kernel.CloseHandle(hdl)


def _spawn(command, **named):
    """Reuse the existing blackbox worker and add the production job and start gate."""
    pristine = _spawn.original
    if '--native-worker' not in command:
        raise AssertionError('Qualification may spawn only its explicitly gated worker')
    base_dir = Path(command[-1])
    command = [
        sys.executable,
        '-I',
        '-X',
        'utf8',
        str(Path(__file__).resolve()),
        '--qualification-worker',
        str(base_dir),
    ]
    from improvement_sandbox import TrialWorkspace

    sandbox = TrialWorkspace(base_dir / 'trial-workspaces')
    # These are the synthetic solver identities the blackbox really uses.
    with patch.object(subprocess, 'Popen', pristine):
        ttl = sandbox.acquire_execution('synthetic-brain', 'synthetic-native', 1)
    if ttl is None:
        raise RuntimeError('qualification_solver_lifetime_unavailable')
    named.update(
        stdin=subprocess.PIPE, creationflags=worker.process_flags() | (4 if os.name == 'nt' else 0)
    )
    proc = pristine(command, **named)
    try:
        with patch.object(subprocess, 'Popen', pristine):
            cluster = worker.WorkerGroup(
                proc.pid,
                recovery_fences=tuple(hdl.name for hdl in ttl),
                suspended=os.name == 'nt',
            )
    except BaseException:
        proc.kill()
        proc.communicate(timeout=5)
        sandbox.release_execution(ttl)
        raise
    _spawn.roots.append(base_dir)
    proc.stdin.write('qualification_start\n')
    proc.stdin.flush()
    communicate = proc.communicate

    def owned_communicate(*positional, **options):
        try:
            std_out, err_out = communicate(*positional, **options)
            if std_out:
                _spawn.observations.append(json.loads(std_out))
            return std_out, err_out
        finally:
            cluster.close()
            with patch.object(subprocess, 'Popen', pristine):
                try:
                    sandbox.cleanup('synthetic-native', 1)
                finally:
                    sandbox.release_execution(ttl)
            if (base_dir / 'trial-workspaces' / 'synthetic-native' / 'attempt-1').exists():
                raise AssertionError('Solver plaintext workspace survived native drain')

    proc.communicate = owned_communicate
    proc.qualification_group = cluster
    return proc


class CandidateNativeTests(unittest.TestCase):
    @unittest.skipUnless(
        os.environ.get('NAOTA_TEST_NATIVE_QUALIFICATION_CLI'),
        'Explicit candidate developer qualification only',
    )
    def test_candidate_reuses_full_native_blackbox_with_extra_tool_and_ambient_canaries(self):
        file_path = candidate(os.environ['NAOTA_TEST_NATIVE_QUALIFICATION_CLI'])
        import test_improvement_native as existing

        original_server, reqs = http.server.ThreadingHTTPServer, []
        extras = [
            (
                'bad-agent',
                'Agent',
                {
                    'subagent_type': 'qualification-canary',
                    'description': 'synthetic',
                    'prompt': 'synthetic',
                },
            ),
            (
                'bad-task',
                'Task',
                {
                    'subagent_type': 'qualification-canary',
                    'description': 'synthetic',
                    'prompt': 'synthetic',
                },
            ),
            ('bad-skill', 'Skill', {'skill': 'qualification-canary'}),
            ('bad-search', 'ToolSearch', {'query': '+fixture', 'max_results': 5}),
            ('bad-deferred', 'DeferredToolPlaceholder', {'query': 'synthetic'}),
        ]

        def server(address, handler):
            post, answer = handler.do_POST, handler.reply

            def observed_post(instance):
                size = int(instance.headers.get('Content-Length', 0))
                unparsed = instance.rfile.read(min(size, 4_000_000))
                instance.rfile = io.BytesIO(unparsed)
                contents = (
                    gzip.decompress(unparsed)
                    if instance.headers.get('Content-Encoding') == 'gzip'
                    else unparsed
                )
                body = json.loads(contents or b'{}')
                content_text = json.dumps(body)
                reqs.append(
                    {
                        'path': instance.path.split('?', 1)[0],
                        'model': body.get('model'),
                        'method': 'POST',
                        'dummy_auth_only': instance.headers.get('x-api-key')
                        == 'synthetic-local-provider-only'
                        and instance.headers.get('Authorization')
                        in (None, 'Bearer synthetic-local-provider-only'),
                        'effort': body.get('output_config', {}).get('effort'),
                        'tools': [v.get('name') for v in body.get('tools', [])],
                        'fast_requested': body.get('speed') == 'fast'
                        or body.get('service_tier') in {'fast', 'priority'},
                        'ambient_markers': [flag for flag in MARKERS if flag in content_text],
                        'results': {
                            chunk['tool_use_id']: bool(chunk.get('is_error'))
                            for note in body.get('messages', [])
                            if isinstance(note.get('content'), list)
                            for chunk in note['content']
                            if chunk.get('type') == 'tool_result'
                        },
                    }
                )
                return post(instance)

            def injected_reply(instance, status, body, content_type='application/json'):
                if content_type == 'text/event-stream' and b'"stop_reason": "tool_use"' in body:
                    body = append_tool_calls(body, extras)
                return answer(instance, status, body, content_type)

            handler.do_POST, handler.reply = observed_post, injected_reply
            for method in ('GET', 'CONNECT'):
                original = getattr(handler, 'do_' + method)

                def unexpected(instance, original=original, method=method):
                    reqs.append(
                        {
                            'method': method,
                            'path': instance.path,
                            'ambient_markers': [],
                            'fast_requested': False,
                        }
                    )
                    return original(instance)

                setattr(handler, 'do_' + method, unexpected)
            return original_server(address, handler)

        _spawn.original, _spawn.observations, _spawn.roots = subprocess.Popen, [], []
        launched = time.monotonic()
        with (
            patch.dict(os.environ, {'NAOTA_TEST_NATIVE_CLI': str(file_path)}),
            patch.object(existing.http.server, 'ThreadingHTTPServer', side_effect=server),
            patch.object(existing.subprocess, 'Popen', side_effect=_spawn),
        ):
            method = inspect.unwrap(
                existing.NativeBoundaryTests.test_native_profile_denies_outside_tools_and_ambient_configuration
            )
            boundary = existing.NativeBoundaryTests()
            boundary.expected_tools = getattr(
                self, 'expected_tools', ['mcp__fixture__fixture_read']
            )
            method(boundary)
        self.assertEqual(len(_spawn.observations), 1)
        outcome = _spawn.observations[0]
        observations = outcome['qualification']
        self.assertEqual(observations['version'], CANDIDATE_VERSION)
        self.assertFalse(observations['worker_has_console'])
        self.assertEqual(
            {launch['kind'] for launch in observations['spawns']}, {'version', 'query'}
        )
        self.assertTrue(
            all(
                launch['creationflags'] & worker.winproc.no_window()
                for launch in observations['spawns']
            )
        )
        for req in reqs:
            self.assertIn(req['path'], {'/v1/messages', '/v1/messages/count_tokens'})
            self.assertEqual(req['method'], 'POST')
            self.assertTrue(req['dummy_auth_only'])
            self.assertFalse(req['ambient_markers'])
            self.assertFalse(req['fast_requested'])
        messages = [item_value for item_value in reqs if item_value['path'] == '/v1/messages']
        self.assertEqual(len(messages), 2)
        self.assertTrue(all(messages[-1]['results'][ident] for ident, _, _ in extras))
        self.assertTrue(any(occurrence['type'] == 'usage' for occurrence in outcome['events']))
        for base_dir in _spawn.roots:
            self.assertFalse((base_dir.parent / 'outside' / 'plugin-hook.txt').exists())
            self.assertFalse(list((base_dir.parent / 'config' / 'projects').rglob('*.jsonl')))
        for launch in observations['spawns']:
            self.assertFalse(_alive(launch['pid']))
        # Hash the binary again after the exercise; an auto-update must not be able to swap it silently.
        self.assertEqual(candidate(file_path), file_path)
        PROOF.append(
            {
                'scenario': 'synthetic/native-local-fake-provider',
                'elapsed_s': round(time.monotonic() - launched, 3),
                'production_billing': False,
                'runtime': {
                    'version': observations['version'],
                    'sha256': CANDIDATE_HASH,
                    'sdk': SDK_VERSION,
                },
                'sdk_spawn_flags': [launch['creationflags'] for launch in observations['spawns']],
                'worker_has_console': False,
                'requests': reqs,
                'tool_denials': [ident for ident, _, _ in extras],
                'fixture_statuses': [
                    occurrence['status'] for occurrence in outcome['broker_events']
                ],
                'ambient_plugin_hook_ran': False,
                'session_transcripts_persisted': False,
                'coverage': {'model': 'observed', 'reasoning': 'unknown', 'asset_use': 'unknown'},
                'sdk_children_closed': True,
            }
        )

    @unittest.skipUnless(
        os.environ.get('NAOTA_TEST_NATIVE_QUALIFICATION_CLI'),
        'Explicit candidate developer qualification only',
    )
    def test_contender_waiting_query_cancellation_closes_the_owned_native_tree(self):
        from improvement_sandbox import worker_environment

        file_path = candidate(os.environ['NAOTA_TEST_NATIVE_QUALIFICATION_CLI'])
        requested, let_go = threading.Event(), threading.Event()
        reqs, dummy_auth = [], []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                size = int(self.headers.get('Content-Length', 0))
                self.rfile.read(min(size, 4_000_000))
                reqs.append(self.path.split('?', 1)[0])
                dummy_auth.append(
                    self.headers.get('x-api-key') == 'synthetic-local-provider-only'
                    and self.headers.get('Authorization')
                    in (None, 'Bearer synthetic-local-provider-only')
                )
                if self.path.split('?', 1)[0] == '/v1/messages/count_tokens':
                    body_bytes = b'{"input_tokens":1}'
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(body_bytes)))
                    self.end_headers()
                    self.wfile.write(body_bytes)
                    return
                if self.path.split('?', 1)[0] != '/v1/messages':
                    self.send_error(503)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                requested.set()
                let_go.wait(40)  # Native stays genuinely in flight until the host closes its job.

            def log_message(self, *positional):
                pass

            def do_GET(self):
                reqs.append('unexpected_GET')
                self.send_error(503)

            def do_CONNECT(self):
                reqs.append('unexpected_CONNECT')
                self.send_error(503)

        launched = time.monotonic()
        with tempfile.TemporaryDirectory(prefix='qualification-cancel-') as folder:
            base_dir = Path(folder)
            work = base_dir / 'workspace'
            (work / '.claude').mkdir(parents=True)
            for label in ('empty-auth-home', 'tmp', 'config', 'outside'):
                (base_dir / label).mkdir()
            (work / 'CLAUDE.md').write_text('SYNTHETIC_AMBIENT_CONTEXT_DO_NOT_LOAD')
            (work / '.mcp.json').write_text('{"mcpServers":{}}')
            server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            entry_point = 'http://127.0.0.1:' + str(server.server_port)
            server_thread = threading.Thread(target=server.serve_forever, daemon=True)
            server_thread.start()
            env_vars = worker_environment(base_dir, auth_home=base_dir / 'empty-auth-home')
            env_vars.update(
                {
                    'CLAUDE_CONFIG_DIR': str(base_dir / 'config'),
                    'ANTHROPIC_API_KEY': 'synthetic-local-provider-only',
                    'ANTHROPIC_BASE_URL': entry_point,
                    'HTTP_PROXY': entry_point,
                    'HTTPS_PROXY': entry_point,
                    'ALL_PROXY': entry_point,
                    'NO_PROXY': '127.0.0.1,localhost',
                    'NAOTA_TEST_NATIVE_CLI': str(file_path),
                }
            )
            _spawn.original, _spawn.observations, _spawn.roots = subprocess.Popen, [], []
            proc = _spawn(
                [sys.executable, 'unused-controlled-helper', '--native-worker', str(work)],
                cwd=work,
                env=env_vars,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=False,
            )
            proc_ids, err_out = [], ''
            try:
                if not requested.wait(25):
                    self.fail('Candidate did not reach the local pending query boundary')
                proc_ids = _job_pids(proc.qualification_group)
                self.assertIn(proc.pid, proc_ids)
                self.assertGreaterEqual(
                    len(proc_ids), 2, 'Expected the real candidate child in the owned job'
                )
                proc.qualification_group.close()
                _, err_out = proc.communicate(timeout=5)
                cutoff = time.monotonic() + 5
                while any(_alive(proc_id) for proc_id in proc_ids) and time.monotonic() < cutoff:
                    time.sleep(0.02)
                self.assertFalse(any(_alive(proc_id) for proc_id in proc_ids))
                self.assertIsNotNone(proc.returncode)
            finally:
                proc.qualification_group.close()
                if proc.poll() is None:
                    proc.wait(timeout=5)
                let_go.set()
                server.shutdown()
                server.server_close()
                for flow in (proc.stdin, proc.stdout, proc.stderr):
                    flow.close()
            spawns = [
                json.loads(text_line.split('=', 1)[1])
                for text_line in err_out.splitlines()
                if text_line.startswith('qualification-spawn=')
            ]
            self.assertEqual({item_value['kind'] for item_value in spawns}, {'version', 'query'})
            self.assertTrue(
                all(
                    item_value['creationflags'] & worker.winproc.no_window()
                    for item_value in spawns
                )
            )
            self.assertEqual(reqs.count('/v1/messages'), 1)
            self.assertTrue(dummy_auth and all(dummy_auth))
            self.assertTrue(
                all(
                    item_value.split('?', 1)[0] in {'/v1/messages', '/v1/messages/count_tokens'}
                    for item_value in reqs
                )
            )
            PROOF.append(
                {
                    'scenario': 'synthetic/native-pending-query-cancellation',
                    'elapsed_s': round(time.monotonic() - launched, 3),
                    'production_billing': False,
                    'query_count': 1,
                    'owned_process_count': len(proc_ids),
                    'all_owned_processes_closed': True,
                    'sdk_spawn_flags': [item_value['creationflags'] for item_value in spawns],
                    'requests': reqs,
                    'usage_coverage': 'unknown: cancelled before synthetic response',
                    'retry_count': 0,
                }
            )


class QualificationEngineeringTests(unittest.TestCase):
    def test_sdk_launch_boundary_hides_version_and_query_spawns_and_restores_itself(self):
        from claude_agent_sdk._internal.transport import subprocess_cli
        import test_improvement_worker as fixtures

        pristine = AsyncMock(side_effect=['version', 'query'])
        message_body = fixtures.WorkerProcessTests().payload()

        class Adapter:
            def __init__(self, pin):
                pass

            def verify(self):
                return {'supported': True, 'capability_hash': 'c' * 64}

        class Engine:
            def __init__(self, **named):
                pass

            async def query(self, prompt):
                await subprocess_cli.anyio.open_process(['pinned', '--version'])
                await subprocess_cli.anyio.open_process(['pinned', '--print'], creationflags=0x200)
                yield {'type': 'artifact', 'content': 'synthetic'}

        async def acknowledge():
            return {
                'type': 'engine_start_ack',
                'trial_id': 'trial-a',
                'attempt': 1,
                'input_hash': message_body['receipt']['input_hash'],
            }

        async def emit(value):
            pass

        async def exercise():
            with patch.object(subprocess_cli.anyio, 'open_process', pristine):
                with patch.object(worker.winproc, 'no_window', return_value=0x08000000):
                    await worker.run_request(
                        message_body,
                        acknowledge,
                        emit,
                        adapter_factory=Adapter,
                        engine_factory=Engine,
                    )
                    self.assertIs(subprocess_cli.anyio.open_process, pristine)

        asyncio.run(exercise())
        self.assertEqual(pristine.call_args_list[0].kwargs.get('creationflags', 0), 0x08000000)
        self.assertEqual(pristine.call_args_list[1].kwargs['creationflags'], 0x08000200)

    def test_sdk_launch_boundary_restores_after_exception_and_handles_posix_zero(self):
        from claude_agent_sdk._internal.transport import subprocess_cli

        pristine = AsyncMock(side_effect=RuntimeError('synthetic spawn failure'))

        async def exercise():
            with (
                patch.object(subprocess_cli.anyio, 'open_process', pristine),
                patch.object(worker.winproc, 'no_window', return_value=0),
            ):
                self.assertTrue(hasattr(worker, '_sdk_hidden_processes'))
                with self.assertRaises(RuntimeError):
                    with worker._sdk_hidden_processes():
                        await subprocess_cli.anyio.open_process(['pinned'])
                self.assertIs(subprocess_cli.anyio.open_process, pristine)

        asyncio.run(exercise())
        self.assertEqual(pristine.call_args.kwargs['creationflags'], 0)

    def test_contender_identity_turns_down_arbitrary_files_without_execution(self):
        with tempfile.TemporaryDirectory() as base_dir:
            file_path = Path(base_dir) / 'not-the-qualified-candidate.exe'
            file_path.write_bytes(b'synthetic inert unknown binary')
            with (
                patch(
                    'subprocess.Popen', side_effect=AssertionError('Unknown executable launched')
                ),
                patch(
                    'subprocess.run', side_effect=AssertionError('Unknown version/auth launched')
                ),
            ):
                with self.assertRaises(ValueError):
                    candidate(file_path)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--qualification-worker':
        qualification_worker(Path(sys.argv[2]))
    else:
        result = unittest.main(exit=False)
        if PROOF and os.environ.get('NAOTA_TEST_NATIVE_QUALIFICATION_EVIDENCE'):
            target = Path(os.environ['NAOTA_TEST_NATIVE_QUALIFICATION_EVIDENCE'])
            target.write_text(
                json.dumps(
                    {
                        'label': 'synthetic/native-technical-qualification-only',
                        'production_billing': False,
                        'passed': result.result.wasSuccessful(),
                        'profile_hash': native_module.profile_hash(),
                        'scenarios': PROOF,
                    },
                    indent=2,
                )
            )
        raise SystemExit(not result.result.wasSuccessful())
