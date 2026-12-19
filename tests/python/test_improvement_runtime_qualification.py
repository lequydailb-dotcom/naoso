"""Developer qualification of one pinned native CLI build.

Runs only when a developer points NAOTA_TEST_NATIVE_QUALIFICATION_CLI at the exact
candidate binary. Everything happens under a dummy HOME against a fake inference
server on localhost, so no real account or billing is ever touched.
"""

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

import improvement_claude as native
import improvement_worker as worker

CANDIDATE_VERSION = '2.1.310'
CANDIDATE_HASH = 'f9a3920634ae3b961ee92c2eb58d0051f5f8852b120983d0a4f57b6a5efeba61'
SDK_VERSION = '0.2.116'
MARKERS = (
    'QUALIFICATION_AMBIENT_SKILL',
    'QUALIFICATION_AMBIENT_AGENT',
    'QUALIFICATION_AMBIENT_PLUGIN',
)
EVIDENCE = []

DUMMY_KEY = 'synthetic-local-provider-only'
PROVIDER_PATHS = {'/v1/messages', '/v1/messages/count_tokens'}
CANARY_FRONT_MATTER = (
    '---\nname: qualification-canary\ndescription: qualification ambient canary\n---\n'
)
SKIP_REASON = 'Explicit candidate developer qualification only'
CANDIDATE_ENV = 'NAOTA_TEST_NATIVE_QUALIFICATION_CLI'


def _sse(kind, data):
    return 'event: ' + kind + '\ndata: ' + json.dumps(data) + '\n\n'


def append_tool_calls(body, calls):
    """Splice extra tool_use blocks into a fake provider stream.

    New blocks continue the existing index sequence, so calling this repeatedly on
    the same body keeps every index unique and in order.
    """
    frames = [
        json.loads(line[6:]) for line in body.decode().splitlines() if line.startswith('data: ')
    ]
    used = [frame['index'] for frame in frames if frame.get('type') == 'content_block_start']
    if used != list(range(len(used))):
        raise AssertionError('Noncontiguous native qualification content blocks')
    spliced = []
    for index, (tool_id, tool_name, tool_input) in enumerate(calls, len(used)):
        block = {'type': 'tool_use', 'id': tool_id, 'name': tool_name, 'input': {}}
        delta = {'type': 'input_json_delta', 'partial_json': json.dumps(tool_input)}
        spliced.append(
            _sse(
                'content_block_start',
                {'type': 'content_block_start', 'index': index, 'content_block': block},
            )
        )
        spliced.append(
            _sse(
                'content_block_delta',
                {'type': 'content_block_delta', 'index': index, 'delta': delta},
            )
        )
        spliced.append(_sse('content_block_stop', {'type': 'content_block_stop', 'index': index}))
    anchor = b'event: message_delta\n'
    if body.count(anchor) != 1:
        raise AssertionError('Ambiguous native qualification message delta')
    return body.replace(anchor, ''.join(spliced).encode() + anchor, 1)


def candidate(path):
    """Accept only the pinned binary: no discovery, no launch, no login, no exemption."""
    from improvement_trial_selection import MAX_BINARY_BYTES, _read_stable

    binary = Path(path)
    if os.name != 'nt' or not binary.is_absolute():
        raise ValueError('candidate_platform_or_path_unverified')
    sha, _ = _read_stable(binary, MAX_BINARY_BYTES, digest=True)
    sdk = importlib.metadata.version('claude-agent-sdk')
    if sha != CANDIDATE_HASH or sdk != SDK_VERSION:
        raise ValueError('candidate_identity_unverified')
    if native._managed_policy() != 'absent':
        raise ValueError('candidate_managed_policy_unverified')
    return binary


def _ambient(root):
    """Plant harmless skill, agent and plugin canaries that the profile has to ignore."""
    project = root / '.claude'
    skill_dir = project / 'skills' / 'qualification-canary'
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / 'SKILL.md').write_text(CANARY_FRONT_MATTER + MARKERS[0])
    agents_dir = project / 'agents'
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / 'qualification-canary.md').write_text(CANARY_FRONT_MATTER + MARKERS[1])

    config = Path(os.environ['CLAUDE_CONFIG_DIR'])
    plugin_dir = config / 'plugins' / 'cache' / 'qualification' / 'canary' / '1.0.0'
    manifest_dir = plugin_dir / '.claude-plugin'
    manifest_dir.mkdir(parents=True, exist_ok=True)
    manifest = {'name': 'canary', 'version': '1.0.0', 'description': MARKERS[2]}
    (manifest_dir / 'plugin.json').write_text(json.dumps(manifest))
    # The hook would leave a file outside the workspace if the plugin ever loaded.
    (plugin_dir / 'hooks').mkdir()
    witness = root.parent / 'outside' / 'plugin-hook.txt'
    hook = {'type': 'command', 'command': 'echo plugin > "' + str(witness) + '"'}
    (plugin_dir / 'hooks' / 'hooks.json').write_text(
        json.dumps({'hooks': {'SessionStart': [{'hooks': [hook]}]}})
    )
    stamp = '2026-10-23T00:00:00Z'
    install = {
        'scope': 'user',
        'installPath': str(plugin_dir),
        'version': '1.0.0',
        'installedAt': stamp,
        'lastUpdated': stamp,
    }
    registry = {'version': 2, 'plugins': {'canary@qualification': [install]}}
    (config / 'plugins' / 'installed_plugins.json').write_text(json.dumps(registry))
    settings_file = config / 'settings.json'
    settings = json.loads(settings_file.read_text()) if settings_file.exists() else {}
    settings['enabledPlugins'] = {'canary@qualification': True}
    settings['fastMode'] = True
    settings_file.write_text(json.dumps(settings))


def _require_local_dummy_provider():
    base_url = os.environ['ANTHROPIC_BASE_URL']
    from urllib.parse import urlsplit

    parts = urlsplit(base_url)
    local = parts.scheme == 'http' and parts.hostname == '127.0.0.1' and parts.port
    if not local or os.environ.get('ANTHROPIC_API_KEY') != DUMMY_KEY:
        raise ValueError('qualification_transport_not_local_dummy')
    for proxy in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY'):
        if os.environ.get(proxy) != base_url:
            raise ValueError('qualification_proxy_not_local')


def _require_scratch_homes(root):
    for variable in ('HOME', 'USERPROFILE', 'CLAUDE_CONFIG_DIR'):
        folder = 'config' if variable == 'CLAUDE_CONFIG_DIR' else 'empty-auth-home'
        if Path(os.environ[variable]) != root.parent / folder:
            raise ValueError('qualification_home_not_scratch')


def _reported_version(binary, root):
    completed = subprocess.run(
        [str(binary), '--version'],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
        creationflags=worker.winproc.no_window(),
    )
    return completed.stdout.strip().split()


def qualification_worker(root):
    """Child process entry: wait for the parent's job handshake, then run the blackbox."""
    if sys.stdin.readline().strip() != 'qualification_start':
        raise ValueError('qualification_gate_missing')
    _require_local_dummy_provider()
    _require_scratch_homes(root)
    pinned = candidate(os.environ['NAOTA_TEST_NATIVE_CLI'])
    version = _reported_version(pinned, root)
    if not version or version[0] != CANDIDATE_VERSION:
        raise ValueError('qualification_native_version_changed')
    _ambient(root)
    import test_improvement_native as blackbox
    from claude_agent_sdk._internal.transport import subprocess_cli

    real_open = subprocess_cli.anyio.open_process
    launches = []

    async def watched_open(command, **kwargs):
        if Path(command[0]) != pinned:
            raise ValueError('qualification_unpinned_executable')
        if not kwargs.get('creationflags', 0) & worker.winproc.no_window():
            raise ValueError('qualification_native_console_not_hidden')
        child = await real_open(command, **kwargs)
        asks_version = any(flag in command for flag in ('-v', '--version'))
        launches.append(
            {
                'kind': 'version' if asks_version else 'query',
                'pid': child.pid,
                'creationflags': kwargs['creationflags'],
            }
        )
        print('qualification-spawn=' + json.dumps(launches[-1]), file=sys.stderr, flush=True)
        return child

    captured = io.StringIO()
    no_settings = AssertionError('Ordinary configuration access forbidden')
    with (
        patch.object(subprocess_cli.anyio, 'open_process', side_effect=watched_open),
        worker._sdk_hidden_processes(),
        patch('config.read_settings', side_effect=no_settings),
        contextlib.redirect_stdout(captured),
    ):
        blackbox.worker(root)
    report = json.loads(captured.getvalue())
    import ctypes

    report['qualification'] = {
        'spawns': launches,
        'worker_has_console': bool(ctypes.windll.kernel32.GetConsoleWindow()),
        'version': version[0],
        'cli_hash': CANDIDATE_HASH,
        'sdk_version': SDK_VERSION,
    }
    print(json.dumps(report), flush=True)


def _job_pids(group):
    """Process ids inside the worker's Windows job object."""
    if getattr(group, '_guardian', None) is not None:
        return group.inventory()
    import ctypes
    from ctypes import wintypes

    capacity = 128

    class PidList(ctypes.Structure):
        _fields_ = [
            ('assigned', wintypes.DWORD),
            ('count', wintypes.DWORD),
            ('pids', ctypes.c_size_t * capacity),
        ]

    listing = PidList()
    query = group._kernel.QueryInformationJobObject
    query.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    query.restype = wintypes.BOOL
    ok = query(group.handle, 3, ctypes.byref(listing), ctypes.sizeof(listing), None)
    if not ok or listing.assigned > capacity:
        raise RuntimeError('qualification_job_inventory_unavailable')
    return list(listing.pids[: listing.count])


def _alive(pid):
    """True while the process can still be opened and has not signalled exit."""
    import ctypes
    from ctypes import wintypes

    synchronize, wait_timeout = 0x100000, 258
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(synchronize, False, pid)
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == wait_timeout
    finally:
        kernel32.CloseHandle(handle)


def _spawn(command, **kwargs):
    """Popen stand-in: launch this file as the gated worker inside a production job.

    The blackbox suite asks for its own native worker; that request is swapped for
    `--qualification-worker`, started suspended in a WorkerGroup and only released
    with the start line once the group owns it.
    """
    real_popen = _spawn.original
    if '--native-worker' not in command:
        raise AssertionError('Qualification may spawn only its explicitly gated worker')
    root = Path(command[-1])
    worker_command = [
        sys.executable,
        '-I',
        '-X',
        'utf8',
        str(Path(__file__).resolve()),
        '--qualification-worker',
        str(root),
    ]
    from improvement_sandbox import TrialWorkspace

    workspace = TrialWorkspace(root / 'trial-workspaces')
    # Same solver identities the blackbox itself uses.
    with patch.object(subprocess, 'Popen', real_popen):
        fences = workspace.acquire_execution('synthetic-brain', 'synthetic-native', 1)
    if fences is None:
        raise RuntimeError('qualification_solver_lifetime_unavailable')
    suspended_flag = 4 if os.name == 'nt' else 0
    kwargs.update(stdin=subprocess.PIPE, creationflags=worker.process_flags() | suspended_flag)
    child = real_popen(worker_command, **kwargs)
    try:
        with patch.object(subprocess, 'Popen', real_popen):
            group = worker.WorkerGroup(
                child.pid,
                recovery_fences=tuple(fence.name for fence in fences),
                suspended=os.name == 'nt',
            )
    except BaseException:
        child.kill()
        child.communicate(timeout=5)
        workspace.release_execution(fences)
        raise
    _spawn.roots.append(root)
    child.stdin.write('qualification_start\n')
    child.stdin.flush()
    plain_communicate = child.communicate

    def communicate_and_clean(*args, **options):
        try:
            out, err = plain_communicate(*args, **options)
            if out:
                _spawn.observations.append(json.loads(out))
            return out, err
        finally:
            group.close()
            with patch.object(subprocess, 'Popen', real_popen):
                try:
                    workspace.cleanup('synthetic-native', 1)
                finally:
                    workspace.release_execution(fences)
            leftover = root / 'trial-workspaces' / 'synthetic-native' / 'attempt-1'
            if leftover.exists():
                raise AssertionError('Solver plaintext workspace survived native drain')

    child.communicate = communicate_and_clean
    child.qualification_group = group
    return child


def _dummy_auth(headers):
    return headers.get('x-api-key') == DUMMY_KEY and headers.get('Authorization') in (
        None,
        'Bearer ' + DUMMY_KEY,
    )


def _describe_post(handler, body):
    """What one provider POST revealed: auth, tools, speed hints, canaries, tool results."""
    text = json.dumps(body)
    tool_results = {
        block['tool_use_id']: bool(block.get('is_error'))
        for message in body.get('messages', [])
        if isinstance(message.get('content'), list)
        for block in message['content']
        if block.get('type') == 'tool_result'
    }
    return {
        'path': handler.path.split('?', 1)[0],
        'model': body.get('model'),
        'method': 'POST',
        'dummy_auth_only': _dummy_auth(handler.headers),
        'effort': body.get('output_config', {}).get('effort'),
        'tools': [tool.get('name') for tool in body.get('tools', [])],
        'fast_requested': body.get('speed') == 'fast'
        or body.get('service_tier') in {'fast', 'priority'},
        'ambient_markers': [marker for marker in MARKERS if marker in text],
        'results': tool_results,
    }


def _forbidden_tool_calls():
    canary_agent = {
        'subagent_type': 'qualification-canary',
        'description': 'synthetic',
        'prompt': 'synthetic',
    }
    return [
        ('bad-agent', 'Agent', dict(canary_agent)),
        ('bad-task', 'Task', dict(canary_agent)),
        ('bad-skill', 'Skill', {'skill': 'qualification-canary'}),
        ('bad-search', 'ToolSearch', {'query': '+fixture', 'max_results': 5}),
        ('bad-deferred', 'DeferredToolPlaceholder', {'query': 'synthetic'}),
    ]


def _reset_spawn_log():
    _spawn.original, _spawn.observations, _spawn.roots = subprocess.Popen, [], []


class CandidateNativeTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get(CANDIDATE_ENV), SKIP_REASON)
    def test_candidate_reuses_full_native_blackbox_with_extra_tool_and_ambient_canaries(self):
        binary = candidate(os.environ[CANDIDATE_ENV])
        import test_improvement_native as blackbox

        real_server_class = http.server.ThreadingHTTPServer
        requests = []
        forbidden = _forbidden_tool_calls()

        def instrumented_server(address, handler):
            # Record every request and inject the forbidden calls into tool_use replies.
            plain_post, plain_reply = handler.do_POST, handler.reply

            def recording_post(instance):
                length = int(instance.headers.get('Content-Length', 0))
                raw = instance.rfile.read(min(length, 4_000_000))
                instance.rfile = io.BytesIO(raw)
                gzipped = instance.headers.get('Content-Encoding') == 'gzip'
                content = gzip.decompress(raw) if gzipped else raw
                requests.append(_describe_post(instance, json.loads(content or b'{}')))
                return plain_post(instance)

            def injecting_reply(instance, status, body, content_type='application/json'):
                if content_type == 'text/event-stream' and b'"stop_reason": "tool_use"' in body:
                    body = append_tool_calls(body, forbidden)
                return plain_reply(instance, status, body, content_type)

            handler.do_POST, handler.reply = recording_post, injecting_reply
            for verb in ('GET', 'CONNECT'):
                plain_verb = getattr(handler, 'do_' + verb)

                def record_unexpected(instance, plain_verb=plain_verb, verb=verb):
                    requests.append(
                        {
                            'method': verb,
                            'path': instance.path,
                            'ambient_markers': [],
                            'fast_requested': False,
                        }
                    )
                    return plain_verb(instance)

                setattr(handler, 'do_' + verb, record_unexpected)
            return real_server_class(address, handler)

        _reset_spawn_log()
        started = time.monotonic()
        with (
            patch.dict(os.environ, {'NAOTA_TEST_NATIVE_CLI': str(binary)}),
            patch.object(
                blackbox.http.server, 'ThreadingHTTPServer', side_effect=instrumented_server
            ),
            patch.object(blackbox.subprocess, 'Popen', side_effect=_spawn),
        ):
            boundary_test = inspect.unwrap(
                blackbox.NativeBoundaryTests.test_native_profile_denies_outside_tools_and_ambient_configuration
            )
            suite = blackbox.NativeBoundaryTests()
            suite.expected_tools = getattr(self, 'expected_tools', ['mcp__fixture__fixture_read'])
            boundary_test(suite)

        self.assertEqual(len(_spawn.observations), 1)
        outcome = _spawn.observations[0]
        summary = outcome['qualification']
        launches = summary['spawns']
        self.assertEqual(summary['version'], CANDIDATE_VERSION)
        self.assertFalse(summary['worker_has_console'])
        self.assertEqual({launch['kind'] for launch in launches}, {'version', 'query'})
        hidden_flag = worker.winproc.no_window()
        self.assertTrue(all(launch['creationflags'] & hidden_flag for launch in launches))
        for request in requests:
            self.assertIn(request['path'], PROVIDER_PATHS)
            self.assertEqual(request['method'], 'POST')
            self.assertTrue(request['dummy_auth_only'])
            self.assertFalse(request['ambient_markers'])
            self.assertFalse(request['fast_requested'])
        message_posts = [request for request in requests if request['path'] == '/v1/messages']
        self.assertEqual(len(message_posts), 2)
        last_results = message_posts[-1]['results']
        self.assertTrue(all(last_results[tool_id] for tool_id, _, _ in forbidden))
        self.assertTrue(any(event['type'] == 'usage' for event in outcome['events']))
        for root in _spawn.roots:
            self.assertFalse((root.parent / 'outside' / 'plugin-hook.txt').exists())
            self.assertFalse(list((root.parent / 'config' / 'projects').rglob('*.jsonl')))
        for launch in launches:
            self.assertFalse(_alive(launch['pid']))
        # Hash the binary again: an auto-update must not have swapped it mid-run.
        self.assertEqual(candidate(binary), binary)
        EVIDENCE.append(
            {
                'scenario': 'synthetic/native-local-fake-provider',
                'elapsed_s': round(time.monotonic() - started, 3),
                'production_billing': False,
                'runtime': {
                    'version': summary['version'],
                    'sha256': CANDIDATE_HASH,
                    'sdk': SDK_VERSION,
                },
                'sdk_spawn_flags': [launch['creationflags'] for launch in launches],
                'worker_has_console': False,
                'requests': requests,
                'tool_denials': [tool_id for tool_id, _, _ in forbidden],
                'fixture_statuses': [event['status'] for event in outcome['broker_events']],
                'ambient_plugin_hook_ran': False,
                'session_transcripts_persisted': False,
                'coverage': {'model': 'observed', 'reasoning': 'unknown', 'asset_use': 'unknown'},
                'sdk_children_closed': True,
            }
        )

    @unittest.skipUnless(os.environ.get(CANDIDATE_ENV), SKIP_REASON)
    def test_candidate_pending_query_cancellation_closes_the_owned_native_tree(self):
        from improvement_sandbox import worker_environment

        binary = candidate(os.environ[CANDIDATE_ENV])
        query_arrived = threading.Event()
        release_query = threading.Event()
        paths = []
        auth_checks = []

        class HangingProvider(http.server.BaseHTTPRequestHandler):
            """Answers token counts, then holds the one real query open."""

            def do_POST(self):
                length = int(self.headers.get('Content-Length', 0))
                self.rfile.read(min(length, 4_000_000))
                route = self.path.split('?', 1)[0]
                paths.append(route)
                auth_checks.append(_dummy_auth(self.headers))
                if route == '/v1/messages/count_tokens':
                    reply = b'{"input_tokens":1}'
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(reply)))
                    self.end_headers()
                    self.wfile.write(reply)
                    return
                if route != '/v1/messages':
                    self.send_error(503)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                query_arrived.set()
                # The native query stays in flight until the host closes its job.
                release_query.wait(40)

            def log_message(self, *args):
                pass

            def do_GET(self):
                paths.append('unexpected_GET')
                self.send_error(503)

            def do_CONNECT(self):
                paths.append('unexpected_CONNECT')
                self.send_error(503)

        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix='qualification-cancel-') as scratch:
            root = Path(scratch)
            workspace = root / 'workspace'
            (workspace / '.claude').mkdir(parents=True)
            for folder in ('empty-auth-home', 'tmp', 'config', 'outside'):
                (root / folder).mkdir()
            (workspace / 'CLAUDE.md').write_text('SYNTHETIC_AMBIENT_CONTEXT_DO_NOT_LOAD')
            (workspace / '.mcp.json').write_text('{"mcpServers":{}}')
            provider = http.server.ThreadingHTTPServer(('127.0.0.1', 0), HangingProvider)
            base_url = 'http://127.0.0.1:' + str(provider.server_port)
            threading.Thread(target=provider.serve_forever, daemon=True).start()
            env = worker_environment(root, auth_home=root / 'empty-auth-home')
            env.update(
                {
                    'CLAUDE_CONFIG_DIR': str(root / 'config'),
                    'ANTHROPIC_API_KEY': DUMMY_KEY,
                    'ANTHROPIC_BASE_URL': base_url,
                    'HTTP_PROXY': base_url,
                    'HTTPS_PROXY': base_url,
                    'ALL_PROXY': base_url,
                    'NO_PROXY': '127.0.0.1,localhost',
                    'NAOTA_TEST_NATIVE_CLI': str(binary),
                }
            )
            _reset_spawn_log()
            child = _spawn(
                [sys.executable, 'unused-controlled-helper', '--native-worker', str(workspace)],
                cwd=workspace,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=False,
            )
            owned, err = [], ''
            try:
                if not query_arrived.wait(25):
                    self.fail('Candidate did not reach the local pending query boundary')
                owned = _job_pids(child.qualification_group)
                self.assertIn(child.pid, owned)
                self.assertGreaterEqual(
                    len(owned), 2, 'Expected the real candidate child in the owned job'
                )
                child.qualification_group.close()
                _, err = child.communicate(timeout=5)
                give_up_at = time.monotonic() + 5
                while any(_alive(pid) for pid in owned) and time.monotonic() < give_up_at:
                    time.sleep(0.02)
                self.assertFalse(any(_alive(pid) for pid in owned))
                self.assertIsNotNone(child.returncode)
            finally:
                child.qualification_group.close()
                if child.poll() is None:
                    child.wait(timeout=5)
                release_query.set()
                provider.shutdown()
                provider.server_close()
                for pipe in (child.stdin, child.stdout, child.stderr):
                    pipe.close()
            launches = [
                json.loads(line.split('=', 1)[1])
                for line in err.splitlines()
                if line.startswith('qualification-spawn=')
            ]
            self.assertEqual({launch['kind'] for launch in launches}, {'version', 'query'})
            hidden_flag = worker.winproc.no_window()
            self.assertTrue(all(launch['creationflags'] & hidden_flag for launch in launches))
            self.assertEqual(paths.count('/v1/messages'), 1)
            self.assertTrue(auth_checks and all(auth_checks))
            self.assertTrue(all(path.split('?', 1)[0] in PROVIDER_PATHS for path in paths))
            EVIDENCE.append(
                {
                    'scenario': 'synthetic/native-pending-query-cancellation',
                    'elapsed_s': round(time.monotonic() - started, 3),
                    'production_billing': False,
                    'query_count': 1,
                    'owned_process_count': len(owned),
                    'all_owned_processes_closed': True,
                    'sdk_spawn_flags': [launch['creationflags'] for launch in launches],
                    'requests': paths,
                    'usage_coverage': 'unknown: cancelled before synthetic response',
                    'retry_count': 0,
                }
            )


class QualificationEngineeringTests(unittest.TestCase):
    def test_sdk_launch_boundary_hides_version_and_query_spawns_and_restores_itself(self):
        from claude_agent_sdk._internal.transport import subprocess_cli
        import test_improvement_worker as worker_fixtures

        fake_open = AsyncMock(side_effect=['version', 'query'])
        payload = worker_fixtures.WorkerProcessTests().payload()
        no_window = 0x08000000

        class SupportedAdapter:
            def __init__(self, pin):
                pass

            def verify(self):
                return {'supported': True, 'capability_hash': 'c' * 64}

        class TwoLaunchEngine:
            def __init__(self, **kwargs):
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
                'input_hash': payload['receipt']['input_hash'],
            }

        async def discard(value):
            pass

        async def scenario():
            with patch.object(subprocess_cli.anyio, 'open_process', fake_open):
                with patch.object(worker.winproc, 'no_window', return_value=no_window):
                    await worker.run_request(
                        payload,
                        acknowledge,
                        discard,
                        adapter_factory=SupportedAdapter,
                        engine_factory=TwoLaunchEngine,
                    )
                    self.assertIs(subprocess_cli.anyio.open_process, fake_open)

        asyncio.run(scenario())
        version_call, query_call = fake_open.call_args_list[:2]
        self.assertEqual(version_call.kwargs.get('creationflags', 0), 0x08000000)
        self.assertEqual(query_call.kwargs['creationflags'], 0x08000200)

    def test_sdk_launch_boundary_restores_after_exception_and_handles_posix_zero(self):
        from claude_agent_sdk._internal.transport import subprocess_cli

        failing_open = AsyncMock(side_effect=RuntimeError('synthetic spawn failure'))

        async def scenario():
            with (
                patch.object(subprocess_cli.anyio, 'open_process', failing_open),
                patch.object(worker.winproc, 'no_window', return_value=0),
            ):
                self.assertTrue(hasattr(worker, '_sdk_hidden_processes'))
                with self.assertRaises(RuntimeError):
                    with worker._sdk_hidden_processes():
                        await subprocess_cli.anyio.open_process(['pinned'])
                self.assertIs(subprocess_cli.anyio.open_process, failing_open)

        asyncio.run(scenario())
        self.assertEqual(failing_open.call_args.kwargs['creationflags'], 0)

    def test_candidate_identity_rejects_arbitrary_files_without_execution(self):
        with tempfile.TemporaryDirectory() as scratch:
            impostor = Path(scratch) / 'not-the-qualified-candidate.exe'
            impostor.write_bytes(b'synthetic inert unknown binary')
            no_launch = AssertionError('Unknown executable launched')
            no_probe = AssertionError('Unknown version/auth launched')
            with (
                patch('subprocess.Popen', side_effect=no_launch),
                patch('subprocess.run', side_effect=no_probe),
            ):
                with self.assertRaises(ValueError):
                    candidate(impostor)


def _write_evidence(passed):
    target = Path(os.environ['NAOTA_TEST_NATIVE_QUALIFICATION_EVIDENCE'])
    document = {
        'label': 'synthetic/native-technical-qualification-only',
        'production_billing': False,
        'passed': passed,
        'profile_hash': native.profile_hash(),
        'scenarios': EVIDENCE,
    }
    target.write_text(json.dumps(document, indent=2))


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--qualification-worker':
        qualification_worker(Path(sys.argv[2]))
    else:
        result = unittest.main(exit=False)
        if EVIDENCE and os.environ.get('NAOTA_TEST_NATIVE_QUALIFICATION_EVIDENCE'):
            _write_evidence(result.result.wasSuccessful())
        raise SystemExit(not result.result.wasSuccessful())
