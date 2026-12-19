"""Codex chat turns accept the owner's messages while running (codex_steer.py, `codex app-server`
plus `turn/steer`).

Two layers:
1. Always: a fake `codex` (a Python script that speaks the app-server JSON-RPC as well as the
   `exec --json` stream) drives CodexCLI.query. It covers a steer delivered while a command runs,
   the profile passed as `-c` rather than `-p`, model/sandbox/approval inside thread/start, a
   refused steer returned for the next turn, falling back to `codex exec` when app-server cannot
   start the turn, and when this path is taken at all.
2. When the real Codex CLI is installed: the same steer, end to end, against a fake OpenAI
   Responses endpoint.

Run:
    python tests/run.py codex_steer
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix='naota-codex-steer-'))
CODEX_HOME = TMP / 'codex-home'
os.environ['NAOTA_STATE_DIR'] = str(TMP / 'state')
os.environ['CODEX_HOME'] = str(CODEX_HOME)
CODEX_HOME.mkdir()

import steer_inbox as si  # noqa: E402
import codex_steer  # noqa: E402
from claude_cli import CodexCLI  # noqa: E402

fails = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        fails.append(label)


def final_of(events):
    return next((event for event in events if event['type'] == 'final'), {})


def has_final(events, content):
    return any(event.get('content') == content for event in events if event['type'] == 'final')


# Pure helpers.
overrides = []
profile = {
    'mcp_servers': {
        'naota': {
            'url': 'http://h/mcp',
            'startup_timeout_sec': 20,
            'http_headers': {'Authorization': 'Bearer x"y', 'X-Naota-Mode': 'full'},
        }
    }
}
codex_steer._flatten('', profile, overrides)
check(
    'profile flattens into -c overrides, header names unquoted',
    'mcp_servers.naota.url="http://h/mcp"' in overrides
    and 'mcp_servers.naota.startup_timeout_sec=20' in overrides
    and 'mcp_servers.naota.http_headers.Authorization="Bearer x\\"y"' in overrides
    and 'mcp_servers.naota.http_headers.X-Naota-Mode="full"' in overrides,
)
try:
    codex_steer._flatten('', {'a.b': 1}, [])
    dotted_refused = False
except ValueError:
    dotted_refused = True
check('a dotted key cannot be passed with -c', dotted_refused)

converted = codex_steer.exec_item(
    {
        'type': 'commandExecution',
        'id': 'c1',
        'command': 'ls',
        'aggregatedOutput': 'x',
        'exitCode': 0,
        'status': 'completed',
    }
)
check(
    "commandExecution reads as exec's command_execution",
    converted
    == {
        'id': 'c1',
        'type': 'command_execution',
        'command': 'ls',
        'aggregated_output': 'x',
        'exit_code': 0,
        'status': 'completed',
    },
)
converted = codex_steer.exec_item(
    {
        'type': 'mcpToolCall',
        'id': 'm1',
        'server': 'naota',
        'tool': 'pos_stats',
        'arguments': {'a': 1},
        'status': 'inProgress',
    }
)
check(
    'mcpToolCall reads as mcp_tool_call',
    converted['type'] == 'mcp_tool_call'
    and converted['tool'] == 'pos_stats'
    and converted['status'] == 'in_progress',
)
converted = codex_steer.exec_item(
    {'type': 'fileChange', 'id': 'f1', 'changes': [{'path': '/b/x.md', 'kind': {'type': 'add'}}]}
)
check(
    'fileChange keeps its paths',
    converted['type'] == 'file_change'
    and converted['changes'][0] == {'path': '/b/x.md', 'kind': 'add'},
)

# When the steer path is taken.
bare_cli = CodexCLI.__new__(CodexCLI)
bare_cli.steer = True
check('not outside a chat turn', not codex_steer.wanted(bare_cli))
inbox_token = si.INBOX.open('w0')
check('inside a chat turn with an open inbox', codex_steer.wanted(bare_cli))
bare_cli.steer = False
check('not for an engine that is not the chat engine', not codex_steer.wanted(bare_cli))
bare_cli.steer = True
os.environ[codex_steer.ENV_SWITCH] = '0'
check('NAOTA_CODEX_STEER=0 turns it off', not codex_steer.wanted(bare_cli))
del os.environ[codex_steer.ENV_SWITCH]
si.INBOX.close('w0', token=inbox_token)

# The fake codex binary. Every argv and every thread/start or turn/start request is appended to
# $FAKE_ARGV so the test can see how it was driven. Behaviour switches: FAKE_LEADIN (say a line
# before the command; "phase" marks it as commentary), FAKE_NO_CMD, FAKE_TOOL_S, FAKE_DELTA,
# FAKE_REFUSE_STEER.
FAKE_CODEX = r"""#!/usr/bin/env python3
import json
import os
import sys
import threading
import time


def log(entry):
    with open(os.environ["FAKE_ARGV"], "a") as handle:
        handle.write(json.dumps(entry) + "\n")


args = sys.argv[1:]
log(args)
if "exec" in args:
    canned = (
        {"type": "thread.started", "thread_id": "ex1"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": "EXEC PATH"}},
        {"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 2}},
    )
    for event in canned:
        print(json.dumps(event), flush=True)
    sys.exit(0)

lock = threading.Lock()
steered = []
state = {"ended": False, "turns": 0}


def send(message):
    with lock:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()


def notify(method, **params):
    send({"method": method, "params": params})


def usage(thread_id, turn_id, tokens_in, tokens_out):
    last = {"inputTokens": tokens_in, "outputTokens": tokens_out}
    notify("thread/tokenUsage/updated", threadId=thread_id, turnId=turn_id, tokenUsage={"last": last})


def play_turn(thread_id, turn_id):
    notify("turn/started", threadId=thread_id, turn={"id": turn_id, "status": "inProgress"})
    lead_in = os.environ.get("FAKE_LEADIN")
    if lead_in:
        item = {"type": "agentMessage", "id": "lead" + turn_id, "text": "Em tra danh sách lớp hiện có để xác nhận ạ."}
        if lead_in == "phase":
            item["phase"] = "commentary"
        notify("item/completed", threadId=thread_id, turnId=turn_id, item=item)
    if not os.environ.get("FAKE_NO_CMD"):
        command = {"type": "commandExecution", "id": "c1", "command": "sleep 1", "aggregatedOutput": "", "status": "inProgress"}
        notify("item/started", threadId=thread_id, turnId=turn_id, item=command)
        time.sleep(float(os.environ.get("FAKE_TOOL_S", "1")))
        done = {**command, "aggregatedOutput": "A\n", "exitCode": 0, "status": "completed"}
        notify("item/completed", threadId=thread_id, turnId=turn_id, item=done)
    sub_agent = {"type": "agentMessage", "id": "s", "text": "SUB AGENT"}
    notify("item/completed", threadId="sub-thread", turnId="x", item=sub_agent)
    usage(thread_id, turn_id, 10, 4)
    time.sleep(0.4)
    with lock:
        heard = " ".join(steered)
    answer = "DONE" + (" BANANA" if "BANANA" in heard else "")
    message_id = "a" + turn_id
    if os.environ.get("FAKE_DELTA"):
        for piece in (answer[:2], answer[2:]):
            notify("item/agentMessage/delta", threadId=thread_id, turnId=turn_id, itemId=message_id, delta=piece)
            time.sleep(0.05)
    reply = {"type": "agentMessage", "id": message_id, "text": answer}
    notify("item/completed", threadId=thread_id, turnId=turn_id, item=reply)
    usage(thread_id, turn_id, 5, 1)
    with lock:
        state["ended"] = True
    notify("turn/completed", threadId=thread_id, turn={"id": turn_id, "status": "completed"})


for line in sys.stdin:
    request = json.loads(line)
    method, request_id = request.get("method"), request.get("id")
    params = request.get("params") or {}
    if method == "initialize":
        send({"id": request_id, "result": {"userAgent": "fake"}})
    elif method == "thread/start":
        log({"thread/start": params})
        send({"id": request_id, "result": {"thread": {"id": "th1"}}})
    elif method == "thread/resume":
        if params.get("threadId") == "dead":
            send({"id": request_id, "error": {"code": -32600, "message": "no rollout found for thread id dead"}})
        else:
            send({"id": request_id, "result": {"thread": {"id": params["threadId"]}}})
    elif method == "turn/start":
        state["turns"] += 1
        turn_id = "tu%d" % state["turns"]
        with lock:
            state["ended"] = False
        log({"turn/start": params})
        send({"id": request_id, "result": {"turn": {"id": turn_id, "status": "inProgress"}}})
        threading.Thread(target=play_turn, args=(params["threadId"], turn_id), daemon=True).start()
    elif method == "turn/steer":
        with lock:
            too_late = state["ended"] or os.environ.get("FAKE_REFUSE_STEER")
            if not too_late:
                steered.append(json.dumps(params.get("input")))
        if too_late:
            send({"id": request_id, "error": {"code": -32600, "message": "no active turn"}})
        else:
            send({"id": request_id, "result": {"turnId": params.get("expectedTurnId")}})
"""
fake_codex = TMP / 'codex'
fake_codex.write_text(
    FAKE_CODEX.replace('#!/usr/bin/env python3', '#!' + sys.executable), encoding='utf-8'
)
fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IEXEC)
if os.name == 'nt':
    # Windows cannot launch a shebang script (WinError 193); wrap the fake in a .cmd, the way npm
    # installs codex.
    (TMP / 'codex.cmd').write_text(f'@"{sys.executable}" "{fake_codex}" %*\r\n', encoding='utf-8')
    fake_codex = TMP / 'codex.cmd'
CALL_LOG = TMP / 'argv.jsonl'
os.environ['FAKE_ARGV'] = str(CALL_LOG)
(CODEX_HOME / 'naota.config.toml').write_text(
    '[mcp_servers.naota]\nurl = "http://127.0.0.1:7777/hub/mcp"\nstartup_timeout_sec = 20\n'
    '[mcp_servers.naota.http_headers]\n"Authorization" = "Bearer tok"\n"X-Naota-Mode" = "full"\n',
    encoding='utf-8',
)


def chat_codex(**overrides):
    cli = CodexCLI(cwd=str(TMP), tag='chat:t:1', model='gpt-5.5')
    cli.cli_path = str(fake_codex)
    cli.steer = True
    cli.profile = 'naota'
    cli.transport = 'ws'
    for name, value in overrides.items():
        setattr(cli, name, value)
    return cli


def take_call_log():
    """Read and clear what the fake recorded since the previous call."""
    entries = []
    if CALL_LOG.exists():
        entries = [json.loads(line) for line in CALL_LOG.read_text(encoding='utf-8').splitlines()]
    CALL_LOG.unlink(missing_ok=True)
    return entries


def argv_entries(entries):
    return [entry for entry in entries if isinstance(entry, list)]


def requests_of(entries, method):
    return [entry[method] for entry in entries if isinstance(entry, dict) and method in entry]


def app_server_spawns(entries):
    return [argv for argv in argv_entries(entries) if argv[-1:] == ['app-server']]


async def drive(cli, sid, steer_text=None, steer_on='progress'):
    """Run one chat turn with an open inbox, dropping `steer_text` in whenever a `steer_on` event
    arrives. Returns (events, messages left in the inbox)."""
    token = si.INBOX.open(sid)
    events = []
    try:
        async for event in cli.query('làm báo cáo'):
            events.append(event)
            if steer_text and event['type'] == steer_on:
                si.INBOX.put(sid, steer_text)
    finally:
        leftovers = si.INBOX.close(sid, token=token)
    return events, leftovers


inbox_reads = []
si.INBOX.on_read = lambda sid, ids: inbox_reads.append(sid)

# A steered turn on app-server.
events, leftovers = asyncio.run(drive(chat_codex(), 'web:a', 'kết thúc bằng BANANA'))
calls = take_call_log()
kinds = [event['type'] for event in events]
final = final_of(events)
check(
    'app-server: session, progress, tool_call, text, final in order',
    kinds[0] == 'session'
    and 'progress' in kinds
    and kinds.index('progress')
    < kinds.index('tool_call')
    < kinds.index('text')
    < kinds.index('final'),
)
check(
    'app-server: the message sent while the command ran reached the same turn',
    'BANANA' in final.get('content', '') and leftovers == [] and 'web:a' in inbox_reads,
)
first_argv = calls[0] if calls else []
check(
    'app-server: started as app-server with the profile as -c, never -p',
    first_argv[-1:] == ['app-server']
    and '-p' not in first_argv
    and 'mcp_servers.naota.url="http://127.0.0.1:7777/hub/mcp"' in first_argv
    and 'mcp_servers.naota.http_headers.X-Naota-Mode="full"' in first_argv,
)
thread_start = next(iter(requests_of(calls, 'thread/start')), {})
check(
    'app-server: model, sandbox and approval go in thread/start',
    thread_start.get('model') == 'gpt-5.5'
    and thread_start.get('sandbox') == 'danger-full-access'
    and thread_start.get('approvalPolicy') == 'never',
)
tool_call = next((event for event in events if event['type'] == 'tool_call'), {})
check(
    "app-server: a command reads like exec's (label, output)",
    tool_call.get('item', {}).get('type') == 'command_execution'
    and tool_call['item'].get('aggregated_output') == 'A\n',
)
check(
    "app-server: a sub-agent's thread is not mixed into the answer",
    'SUB AGENT' not in final.get('content', ''),
)
check(
    'app-server: tokens of this turn add up',
    final.get('tokens_in') == 15 and final.get('tokens_out') == 5,
)
telemetry = final.get('usage_telemetry') or {}
check('request context is distinct from turn sum', telemetry.get('last_request_input') == 5)
check('usage notifications are labelled events', telemetry.get('usage_event_count') == 2)

# Nothing sent meanwhile: the plain answer and no leftovers.
events, leftovers = asyncio.run(drive(chat_codex(), 'web:b'))
take_call_log()
check('app-server: a turn with nothing sent meanwhile', has_final(events, 'DONE'))

# A lead-in line before the command is streamed live but kept out of the answer, with or without
# `phase`.
for lead_in in ('phase', 'nophase'):
    os.environ['FAKE_LEADIN'] = lead_in
    events, leftovers = asyncio.run(drive(chat_codex(), 'web:lead-' + lead_in))
    take_call_log()
    streamed = ''.join(event.get('content') or '' for event in events if event['type'] == 'text')
    check(
        f'app-server ({lead_in}): the lead-in is shown live but not in the answer',
        final_of(events).get('content') == 'DONE' and 'Em tra danh sách' in streamed,
    )
del os.environ['FAKE_LEADIN']

# Codex refuses the steer (its turn has just ended): the message comes back for the next turn.
os.environ['FAKE_REFUSE_STEER'] = '1'
events, leftovers = asyncio.run(drive(chat_codex(), 'web:c', 'thêm bảng'))
del os.environ['FAKE_REFUSE_STEER']
take_call_log()
check(
    'refused steer: the message comes back as a leftover for the next turn',
    [item['text'] for item in leftovers] == ['thêm bảng'],
)

# Fallback: a missing profile and a dead thread both end up on `codex exec`.
events, leftovers = asyncio.run(drive(chat_codex(profile='khong-co'), 'web:d'))
argvs = argv_entries(take_call_log())
check(
    'fallback: an unreadable profile runs the turn on exec',
    has_final(events, 'EXEC PATH')
    and all('app-server' not in argv for argv in argvs)
    and any('exec' in argv for argv in argvs),
)
events, leftovers = asyncio.run(drive(chat_codex(session_id='dead'), 'web:e'))
argvs = argv_entries(take_call_log())
check(
    'fallback: a thread app-server cannot resume runs on exec',
    has_final(events, 'EXEC PATH')
    and any(argv[-1:] == ['app-server'] for argv in argvs)
    and any('exec' in argv for argv in argvs),
)


# Outside a chat turn (a workflow, a loop): exec, as before.
async def turn_without_inbox():
    return [event async for event in chat_codex().query('x')]


events = asyncio.run(turn_without_inbox())
argvs = argv_entries(take_call_log())
check(
    'background work stays on exec',
    has_final(events, 'EXEC PATH') and not any('app-server' in argv for argv in argvs),
)

# Streamed text, instructions sent once, and a warm process kept for the next turn.
import warm_pool  # noqa: E402

os.environ['NAOTA_WARM_BUDGET_MB'] = '500'
os.environ['FAKE_NO_CMD'] = '1'
os.environ['FAKE_DELTA'] = '1'


async def run_turns(*turn_settings):
    """Run consecutive turns; each continues the previous thread unless it names its own."""
    results = []
    previous = None
    for index, settings in enumerate(turn_settings):
        cli = chat_codex(**settings)
        if previous is not None and 'session_id' not in settings:
            cli.session_id = previous.session_id
        results.append((await drive(cli, f'web:w{index}'))[0])
        previous = cli
    pool_status = warm_pool.POOL.status()
    await warm_pool.POOL.close_all()
    return results, pool_status


same_conversation = {'instructions': 'LUAT NAOTA', 'warm_key': 'conv-w'}
(first, second), pool = asyncio.run(run_turns(same_conversation, same_conversation))
calls = take_call_log()
thread_starts = requests_of(calls, 'thread/start')
turn_starts = requests_of(calls, 'turn/start')
check(
    'deltas: the answer arrives piece by piece and is not sent again as a block',
    [event['content'] for event in first if event['type'] == 'text'] == ['DO', 'NE'],
)
check('deltas: final still carries the whole answer', has_final(first, 'DONE'))
check(
    'instructions go once, as developerInstructions of thread/start',
    len(thread_starts) == 1 and thread_starts[0].get('developerInstructions') == 'LUAT NAOTA',
)
check(
    'the message itself no longer carries the instructions',
    len(turn_starts) == 2
    and all('LUAT NAOTA' not in json.dumps(start['input']) for start in turn_starts),
)
check(
    'warm: the second turn runs on the same process (one spawn, no resume, two turns)',
    len(app_server_spawns(calls)) == 1 and not requests_of(calls, 'thread/resume'),
)
check(
    'warm: the second turn says it was warm and has its own answer',
    any(event.get('warm') for event in second if event['type'] == 'session')
    and has_final(second, 'DONE'),
)
check(
    'warm: the pool held one codex slot and served one hit',
    pool['hits'] == 1 and pool['admitted'] == 1,
)

(first,), pool = asyncio.run(run_turns({'instructions': 'LUAT NAOTA', 'session_id': 'old-thread'}))
turn_starts = requests_of(take_call_log(), 'turn/start')
check(
    'a thread from before the change (rules only in its first message) still gets them in front of the message',
    len(turn_starts) == 1
    and json.dumps(turn_starts[0]['input'], ensure_ascii=False).count('LUAT NAOTA') == 1,
)
check(
    'a thread opened with developerInstructions is on record',
    codex_steer.carries_instructions('th1') and not codex_steer.carries_instructions('old-thread'),
)

(first, second), pool = asyncio.run(
    run_turns({'warm_key': 'conv-m'}, {'warm_key': 'conv-m', 'model': 'gpt-5.4'})
)
check(
    'warm: another model is another fingerprint, so the turn opens a new process',
    len(app_server_spawns(take_call_log())) == 2,
)

del os.environ['FAKE_NO_CMD']
(first,), pool = asyncio.run(run_turns({'warm_key': 'conv-c'}))
take_call_log()
check(
    'a turn that ran a shell command hands its process back (adoption on POSIX, Stop on Windows)',
    pool['slots'] == [] and any(event['type'] == 'final' for event in first),
)

os.environ['NAOTA_WARM_BUDGET_MB'] = '0'
os.environ['FAKE_NO_CMD'] = '1'
(first,), pool = asyncio.run(run_turns({'warm_key': 'conv-z'}))
take_call_log()
check(
    'budget 0 turns the pool off',
    pool['slots'] == [] and any(event['type'] == 'final' for event in first),
)
for name in ('NAOTA_WARM_BUDGET_MB', 'FAKE_NO_CMD', 'FAKE_DELTA'):
    os.environ.pop(name, None)

# Wiring in main.py.
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'main: the web chat engine and the channel engine opt in',
    len(re.findall(r'\b(?:codex|runner)\.steer = True', main_src)) == 2,
)
check(
    'main: Codex turns stay live unless the switch is off',
    'if not codex_steer.enabled():' in main_src
    and '(prov == "openai-oauth" and not codex_steer.enabled())' in main_src,
)
for module_file in ('codex_steer.py',):
    module_src = (SERVER / module_file).read_text(encoding='utf-8')
    check(
        f'no long dashes in {module_file}',
        not any(dash in module_src for dash in '\u2013\u2014'),
    )


# The real Codex CLI against a fake Responses endpoint.
def free_port():
    probe = socket.socket()
    probe.bind(('127.0.0.1', 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


SLOW_COMMAND_ARGS = {
    'exec_command': {'cmd': 'sleep 3; echo A'},
    'shell_command': {'command': 'sleep 3; echo A'},
    'shell': {'command': ['bash', '-lc', 'sleep 3; echo A']},
}

FAKE_USAGE = {
    'input_tokens': 10,
    'input_tokens_details': {'cached_tokens': 0},
    'output_tokens': 5,
    'output_tokens_details': {'reasoning_tokens': 0},
    'total_tokens': 15,
}


def make_responses_handler(received):
    class FakeResponsesHandler(BaseHTTPRequestHandler):
        """First request: call a slow shell tool. Once the tool output is back: answer DONE, plus
        BANANA if the steer made it into the input."""

        protocol_version = 'HTTP/1.1'

        def log_message(self, *a):
            pass

        def do_GET(self):
            body = b'{"data": [], "models": []}'
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def emit(self, event):
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())

        def do_POST(self):
            length = int(self.headers.get('Content-Length') or 0)
            request = json.loads(self.rfile.read(length) or b'{}')
            received.append(request)
            inputs = request.get('input') or []
            offered = [tool.get('name') or tool.get('type') for tool in request.get('tools') or []]
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Connection', 'close')
            self.end_headers()

            response_id = f'r{len(received)}'
            self.emit({'type': 'response.created', 'response': {'id': response_id}})
            if not any(item.get('type') == 'function_call_output' for item in inputs):
                tool = next(
                    (
                        name
                        for name in ('exec_command', 'shell_command', 'shell')
                        if name in offered
                    ),
                    'shell',
                )
                item = {
                    'type': 'function_call',
                    'name': tool,
                    'arguments': json.dumps(SLOW_COMMAND_ARGS[tool]),
                    'call_id': 'c1',
                    'id': 'fc1',
                }
            else:
                text = 'DONE' + (' BANANA' if 'BANANA' in json.dumps(inputs) else '')
                item = {
                    'type': 'message',
                    'role': 'assistant',
                    'id': 'm1',
                    'content': [{'type': 'output_text', 'text': text, 'annotations': []}],
                }
            self.emit({'type': 'response.output_item.done', 'output_index': 0, 'item': item})
            completed = {'id': response_id, 'usage': FAKE_USAGE}
            self.emit({'type': 'response.completed', 'response': completed})
            self.wfile.flush()

    return FakeResponsesHandler


def real_codex():
    exe = shutil.which('codex')
    if not exe:
        print('skip real Codex CLI: not installed')
        return
    try:
        version = subprocess.run(
            [exe, '--version'], capture_output=True, text=True, timeout=20
        ).stdout
    except Exception as e:
        print(f'skip real Codex CLI: {e}')
        return
    received = []
    port = free_port()
    server = ThreadingHTTPServer(('127.0.0.1', port), make_responses_handler(received))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    os.environ['FAKE_KEY'] = 'x'
    cli = CodexCLI(cwd=str(TMP), tag='chat:real:1', model='gpt-5.5')
    cli.cli_path = exe
    cli.steer = True
    cli.transport = 'ws'
    cli.extra_config = [
        'model_provider="fake"',
        f'model_providers.fake.base_url="http://127.0.0.1:{port}/v1"',
        'model_providers.fake.name="fake"',
        'model_providers.fake.wire_api="responses"',
        'model_providers.fake.env_key="FAKE_KEY"',
    ]
    try:
        events, leftovers = asyncio.run(
            asyncio.wait_for(drive(cli, 'web:real', 'kết thúc bằng BANANA'), 120)
        )
    finally:
        server.shutdown()
    final = final_of(events)
    print(f"real Codex CLI {version.strip()}: {[event['type'] for event in events]}")
    check(
        'real Codex CLI: a message sent while a command runs joins the same turn',
        'BANANA' in final.get('content', '') and leftovers == [] and len(received) == 2,
    )
    check(
        "real Codex CLI: the command reads like exec's",
        any(
            event['type'] == 'tool_call' and event['item'].get('type') == 'command_execution'
            for event in events
        ),
    )


real_codex()

print()
print('FAIL' if fails else 'PASS', f'({len(fails)} failed)')
raise SystemExit(1 if fails else 0)
