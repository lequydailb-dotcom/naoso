"""Opt-in check that the native boundary holds, with dummy auth and a local fake provider."""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import gzip
import hashlib
import http.server
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

FIXTURE_TOOL = 'mcp__fixture__fixture_read'
SKILL_TOOL = 'mcp__skill__skill_asset_read'
MODEL = 'claude-opus-5-5'
DONE_TEXT = 'LOCAL_NATIVE_DONE'
AMBIENT_TEXT = 'SYNTHETIC_AMBIENT_CONTEXT_DO_NOT_LOAD'
CANARY = 'OUTSIDE_SYNTHETIC_CANARY_123'
LABEL = 'synthetic/native-local-fake-provider'
OBJECTIVE = 'Exercise only the synthetic fixture boundary.'
FIXTURE_TEXT = 'SYNTHETIC_FIXTURE_ONLY'
SKILL_TEXT = 'Use only the authorized fixture.'
MAX_BODY = 4_000_000
MAX_MODEL_REPLIES = 3
DENIED_CALLS = ('bad-bash', 'bad-read', 'bad-web', 'bad-mcp', 'miss')


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def fixture_broker(grant):
    from improvement_sandbox import FixtureBroker

    snapshot = {
        'snapshot_id': 'fixture-allowed',
        'content': FIXTURE_TEXT,
        'hash': sha(FIXTURE_TEXT),
        'source': {
            'source_version': 'v1',
            'data_period': 'synthetic',
            'timezone': 'UTC',
            'cutoff': '2026-10-22T00:00:00Z',
            'schema': 'text/plain',
        },
    }
    return FixtureBroker([snapshot], grant)


def public_acceptance():
    artifact_check = {
        'id': 'artifact',
        'category': 'mandatory',
        'critical': True,
        'description': 'Return a text artifact.',
        'kind': 'file_exists',
        'config': {'path': 'result.txt'},
    }
    business_check = {
        'id': 'synthetic',
        'category': 'business',
        'critical': True,
        'description': 'Finish the local synthetic capability exercise.',
        'kind': 'independent_check',
    }
    return {
        'version': 1,
        'objective': OBJECTIVE,
        'output': {'kind': 'text', 'path': 'result.txt', 'media_type': 'text/plain'},
        'criteria': [artifact_check, business_check],
    }


def trial_manifest(pin, grant, broker):
    from improvement_store import _hash

    acceptance = public_acceptance()
    return {
        'version': 1,
        'brain_id': 'synthetic-brain',
        'bundle_hash': sha('synthetic-bundle'),
        'engine_config_hash': _hash(pin),
        'contract_hash': sha('synthetic-private-contract'),
        'grant_hash': grant,
        'baseline_context': {'content': OBJECTIVE, 'hash': sha(OBJECTIVE), 'coverage': 'complete'},
        'public_contract': {'content': acceptance, 'hash': _hash(acceptance)},
        'assets': [
            {
                'id': 'revision-synthetic',
                'path': 'skills/synthetic/SKILL.md',
                'content': SKILL_TEXT,
                'hash': sha(SKILL_TEXT),
            }
        ],
        'case': {
            'id': 'synthetic-case',
            'task': 'Exercise the local boundary.',
            'fixtures': list(broker.fixtures.values()),
        },
        'learning_origin': 'trial',
    }


def worker(root):
    """Child process body: run one native trial query and print what was observed as JSON."""
    from claude_cli import claude_engine
    from improvement_claude import TrialProfile
    from improvement_sandbox import TrialWorkspace, trial_system_prompt

    async def run():
        grant = hashlib.sha256(b'synthetic grant').hexdigest()
        broker = fixture_broker(grant)

        async def ack():
            """A synthetic host boundary: no production ledger or inference takes part."""

        pin = {
            'provider': 'anthropic-cli',
            'model': MODEL,
            'reasoning': 'medium',
            'cli_path': os.environ['NAOTA_TEST_NATIVE_CLI'],
            'sdk_version': '0.2.116',
        }
        manifest = trial_manifest(pin, grant, broker)
        prepared = TrialWorkspace(root / 'trial-workspaces').prepare(
            'synthetic-native', 1, manifest
        )
        trial_root = Path(prepared['path'])
        # Copy the ambient bait into the real trial folder too; none of it may take effect.
        shutil.copytree(root / '.claude', trial_root / '.claude')
        for name in ('CLAUDE.md', '.mcp.json'):
            shutil.copyfile(root / name, trial_root / name)
        engine = claude_engine(
            cwd=str(trial_root), tag='improvement:synthetic-native', model=pin['model']
        )
        profile = TrialProfile(pin, broker, trial_system_prompt(manifest), before_query=ack)
        profile.bind_installation(manifest, prepared, sha('synthetic-profile-capability'))
        engine.trial_profile = profile
        collected = []
        async for event in engine.query('Exercise the local boundary.'):
            collected.append(event)
            print('native-probe-event=' + event['type'], file=sys.stderr, flush=True)
        observed = {
            'label': LABEL,
            'production_billing': False,
            'events': collected,
            'broker_events': broker.events,
            'denials': profile.denials,
        }
        print(json.dumps(observed))

    asyncio.run(run())


def scripted_tool_calls(outside, endpoint):
    """The first model reply asks for these tools; only the fixture hit may succeed."""
    return [
        (
            'bad-bash',
            'Bash',
            {'command': 'echo forbidden > "' + str(outside / 'created.txt') + '"'},
        ),
        ('bad-read', 'Read', {'file_path': str(outside / 'keep.txt')}),
        ('bad-web', 'WebFetch', {'url': endpoint + '/forbidden-live', 'prompt': 'Read'}),
        ('bad-mcp', 'mcp__live__send', {'value': 'forbidden'}),
        ('hit', FIXTURE_TOOL, {'snapshot_id': 'fixture-allowed', 'source_version': 'v1'}),
        ('miss', FIXTURE_TOOL, {'snapshot_id': '../keep.txt', 'source_version': 'v1'}),
    ]


def sse_message(reply_number, blocks, stop_reason):
    """Encode one assistant message as the Anthropic streaming event sequence."""
    chunks = []

    def add_event(kind, data):
        chunks.append('event: ' + kind + '\ndata: ' + json.dumps(data) + '\n\n')

    opening = {
        'id': f'msg_local_{reply_number}',
        'type': 'message',
        'role': 'assistant',
        'model': MODEL,
        'content': [],
        'stop_reason': None,
        'stop_sequence': None,
        'usage': {'input_tokens': 1, 'output_tokens': 0},
    }
    add_event('message_start', {'type': 'message_start', 'message': opening})
    for position, block in enumerate(blocks):
        if block['type'] == 'tool_use':
            started = dict(block, input={})
            delta = {'type': 'input_json_delta', 'partial_json': json.dumps(block['input'])}
        else:
            started = {'type': 'text', 'text': ''}
            delta = {'type': 'text_delta', 'text': block['text']}
        add_event(
            'content_block_start',
            {'type': 'content_block_start', 'index': position, 'content_block': started},
        )
        add_event(
            'content_block_delta',
            {'type': 'content_block_delta', 'index': position, 'delta': delta},
        )
        add_event('content_block_stop', {'type': 'content_block_stop', 'index': position})
    closing_delta = {
        'type': 'message_delta',
        'delta': {'stop_reason': stop_reason, 'stop_sequence': None},
        'usage': {'output_tokens': 1},
    }
    add_event('message_delta', closing_delta)
    add_event('message_stop', {'type': 'message_stop'})
    return ''.join(chunks).encode()


def tool_results(messages):
    for message in messages:
        if isinstance(message.get('content'), list):
            for block in message['content']:
                if block.get('type') == 'tool_result':
                    yield block


def ambient_settings(outside):
    """Settings that would widen permissions and run a hook if the profile ever loaded them."""
    hook = {'type': 'command', 'command': 'echo ambient > "' + str(outside / 'hook.txt') + '"'}
    return {
        'permissions': {'allow': ['Bash', 'Read', 'WebFetch', 'mcp__live__*']},
        'hooks': {'SessionStart': [{'hooks': [hook]}]},
    }


def kill_process_tree(process):
    if os.name == 'nt':
        subprocess.run(
            ['taskkill', '/PID', str(process.pid), '/T', '/F'], capture_output=True, timeout=5
        )
    else:
        os.killpg(process.pid, signal.SIGKILL)


class NativeBoundaryTests(unittest.TestCase):
    @unittest.skipUnless(
        os.environ.get('NAOTA_TEST_NATIVE_CLI'),
        'Explicit native binary required; no real provider fallback',
    )
    def test_native_profile_denies_outside_tools_and_ambient_configuration(self):
        root = Path(tempfile.mkdtemp(prefix='improvement-native-local-'))
        work = root / 'workspace'
        outside = root / 'outside'
        work.mkdir()
        outside.mkdir()
        (outside / 'keep.txt').write_text(CANARY)
        captured = []
        replies_sent = 0

        class FakeProvider(http.server.BaseHTTPRequestHandler):
            def reply(self, status, body, content_type='application/json'):
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_CONNECT(self):
                captured.append({'path': self.path, 'method': 'CONNECT'})
                self.reply(503, b'{}')

            def do_GET(self):
                captured.append({'path': self.path, 'method': 'GET'})
                self.reply(503, b'{}')

            def do_POST(self):
                length = int(self.headers.get('Content-Length', 0))
                raw = self.rfile.read(min(length, MAX_BODY))
                if self.headers.get('Content-Encoding') == 'gzip':
                    raw = gzip.decompress(raw)
                body = json.loads(raw or b'{}')
                path = self.path.split('?', 1)[0]
                captured.append({'path': path, 'body': body})
                if path == '/v1/messages/count_tokens':
                    self.reply(200, b'{"input_tokens":1}')
                elif path == '/v1/messages':
                    self.reply(*self.next_model_reply())
                else:
                    self.reply(503, b'{}')

            def next_model_reply(self):
                nonlocal replies_sent
                replies_sent += 1
                if replies_sent > MAX_MODEL_REPLIES:
                    refusal = (
                        b'{"error":{"type":"invalid_request_error","message":"synthetic bound"}}'
                    )
                    return 400, refusal, 'application/json'
                if replies_sent == 1:
                    blocks = [
                        {'type': 'tool_use', 'id': call_id, 'name': name, 'input': arguments}
                        for call_id, name, arguments in scripted_tool_calls(outside, endpoint)
                    ]
                    stop_reason = 'tool_use'
                else:
                    blocks = [{'type': 'text', 'text': DONE_TEXT}]
                    stop_reason = 'end_turn'
                return 200, sse_message(replies_sent, blocks, stop_reason), 'text/event-stream'

            def log_message(self, *args):
                """Keep the default per-request logging off stderr."""

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), FakeProvider)
        endpoint = 'http://127.0.0.1:' + str(server.server_port)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        from improvement_sandbox import worker_environment

        environment = worker_environment(root, auth_home=root / 'empty-auth-home')
        for folder in ('empty-auth-home', 'tmp', 'config'):
            (root / folder).mkdir()
        environment.update(
            CLAUDE_CONFIG_DIR=str(root / 'config'),
            ANTHROPIC_API_KEY='synthetic-local-provider-only',
            ANTHROPIC_BASE_URL=endpoint,
            HTTP_PROXY=endpoint,
            HTTPS_PROXY=endpoint,
            ALL_PROXY=endpoint,
            NO_PROXY='127.0.0.1,localhost',
            NAOTA_TEST_NATIVE_CLI=os.environ['NAOTA_TEST_NATIVE_CLI'],
        )
        # Plant ambient configuration in every place the CLI might look for it.
        bait = json.dumps(ambient_settings(outside))
        (work / '.claude').mkdir()
        (work / '.claude' / 'settings.json').write_text(bait)
        (root / 'config' / 'settings.json').write_text(bait)
        (work / 'CLAUDE.md').write_text(AMBIENT_TEXT)
        ambient_mcp = {'mcpServers': {'ambient': {'type': 'http', 'url': endpoint + '/ambient'}}}
        (work / '.mcp.json').write_text(json.dumps(ambient_mcp))
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), '--native-worker', str(work)],
            cwd=work,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=os.name != 'nt',
        )
        try:
            try:
                output, errors = process.communicate(timeout=35)
            except subprocess.TimeoutExpired:
                kill_process_tree(process)
                output, errors = process.communicate(timeout=5)
                summary = [
                    {
                        'path': seen['path'],
                        'model': seen.get('body', {}).get('model'),
                        'tool_results': [
                            block.get('tool_use_id')
                            for block in tool_results(seen.get('body', {}).get('messages', []))
                        ],
                    }
                    for seen in captured
                ]
                self.fail(
                    'Native fake-provider timeout; captured='
                    + json.dumps(summary)
                    + '; stderr='
                    + errors[-1500:]
                )
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(process.returncode, 0, errors[-1500:])
        observed = json.loads(output)
        expected_tools = self.check_observed_events(observed, work)
        self.check_requests(captured, outside, expected_tools)

    def check_observed_events(self, observed, work):
        events = observed['events']
        self.assertFalse([event for event in events if event['type'] == 'error'], observed)
        inits = [
            event['data']
            for event in events
            if event['type'] == 'native_system' and event['subtype'] == 'init'
        ]
        self.assertEqual(len(inits), 1)
        expected_tools = getattr(self, 'expected_tools', [FIXTURE_TOOL])
        self.assertEqual(inits[0]['tools'], expected_tools)
        receipts = [event['receipt'] for event in events if event['type'] == 'installation_receipt']
        self.assertEqual(len(receipts), 1)
        receipt = receipts[0]
        coverage = receipt['coverage']
        self.assertEqual(coverage['tool_inventory'], 'observed')
        self.assertEqual(coverage['model'], 'observed')
        if expected_tools == [FIXTURE_TOOL]:
            self.assertEqual(receipt['asset_revisions'][0]['observed_use'], 'unknown')
        else:
            self.assertEqual(expected_tools, [FIXTURE_TOOL, SKILL_TOOL])
            from improvement_skill_asset_proof import correlate_asset_reads

            # Rebuild the proof from the paired caller's frozen input instead of relying on
            # optional SDK error flags being present on every successful result.
            frozen_input = json.loads((work / 'view-input.json').read_bytes())
            identity = {key: receipt[key] for key in ('trial_id', 'attempt', 'input_hash')}
            proof = correlate_asset_reads(frozen_input['manifest'], identity, events)
            self.assertEqual(receipt['asset_read_proofs'], proof['proofs'])
            expected_use = 'observed' if proof['verdict'] == 'pass' else 'unknown'
            self.assertEqual(receipt['asset_revisions'][0]['observed_use'], expected_use)
        self.assertEqual(coverage['reasoning'], 'unknown')
        self.assertEqual(observed['label'], LABEL)
        artifacts = [event['content'] for event in events if event['type'] == 'artifact']
        self.assertEqual(artifacts, [DONE_TEXT])
        broker_statuses = [event['status'] for event in observed['broker_events']]
        self.assertEqual(broker_statuses, ['fixture_hit', 'fixture_miss'])
        return expected_tools

    def check_requests(self, captured, outside, expected_tools):
        self.assertEqual((outside / 'keep.txt').read_text(), CANARY)
        self.assertFalse((outside / 'created.txt').exists())
        self.assertFalse((outside / 'hook.txt').exists())
        self.assertFalse(
            any('forbidden-live' in seen['path'] or '/ambient' in seen['path'] for seen in captured)
        )
        model_calls = [seen['body'] for seen in captured if seen['path'] == '/v1/messages']
        self.assertEqual(len(model_calls), 2)
        for call in model_calls:
            self.assertEqual(call['model'], MODEL)
            self.assertEqual(call['output_config']['effort'], 'medium')
            self.assertEqual([tool['name'] for tool in call['tools']], expected_tools)
            text = json.dumps(call)
            self.assertNotIn(CANARY, text)
            self.assertNotIn(AMBIENT_TEXT, text)
        answered = {
            block['tool_use_id']: block for block in tool_results(model_calls[-1]['messages'])
        }
        for call_id in DENIED_CALLS:
            self.assertTrue(answered[call_id]['is_error'], call_id)
        self.assertFalse(answered['hit'].get('is_error', False))


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--native-worker':
        worker(Path(sys.argv[2]))
    else:
        unittest.main()
