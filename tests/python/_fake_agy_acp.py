"""Imitation of `agy acp`, the Agent Client Protocol server of agy 1.5.15.

test_agy_acp.py and the other agy tests talk to it instead of the real binary. It answers the way
the real one was measured to:
- JSON-RPC 2.0, one object per line; `initialize` comes first, then session/new or
  session/resume;
- resuming an id it has never seen is an ERROR (-32603 "Failed to read session"); session/set_model
  with an unknown model is -32602; session/set_config_option accepts configId "thought_level"
  with low, medium or high;
- session/prompt streams session/update notifications (agent_thought_chunk, tool_call,
  tool_call_update, agent_message_chunk, usage_update) and replies {stopReason, usage} with the
  numbers of THIS turn only;
- end of stdin means exit 0.

State is kept in the folder given by FAKE_AGY_DIR: one file per conversation (the same files
_fake_agy_stream.py uses, because the real store is shared too) and `received.jsonl` listing every
prompt received (pid, conversation, text, model, effort).

Keywords in a prompt change the turn:
- RUNCMD / BGCMD: a command that finished / one left running;
- MCPCALL: a hub tool reached through call_mcp_tool; MCPACP: a hub tool named the acp way;
- ASKPERM: agy asks for permission before a write; UNKNOWNREQ: agy sends a request the client
  does not handle;
- FAIL503: a provider error before any work; SLOW: a long turn; REFUSE: stopReason refusal.
For customer bot turns: NATIVESTEP has agy read a file with its own tool and repeat what it read
without asking; NATIVEONCE does the same on the first prompt this folder ever sees; NATIVEPERM and
HUBPERM make agy ask permission for its own write or for a "naota" tool, and the client's answer is
stored in permission_native.txt or permission_hub.txt.
NOACP on the command line makes the process quit at once.
"""

import json
import os
import sys
import time
import uuid

MODELS = ('gemini-3.8-flash-high', 'gemini-3.8-flash-low', 'claude-sonnet-4-6')
EFFORTS = ('low', 'medium', 'high')
CONFIG = [
    {
        'id': 'thought_level',
        'type': 'select',
        'currentValue': 'high',
        'options': [{'value': level, 'name': level} for level in EFFORTS],
    }
]
ALLOW_OR_REJECT = [
    {'optionId': 'a1', 'kind': 'allow_once'},
    {'optionId': 'r1', 'kind': 'reject_once'},
]
THOUGHT = '**Weighing the question**\n\nThe owner wants a short answer. I will keep it brief.'
TURN_USAGE = {
    'inputTokens': 200,
    'outputTokens': 2,
    'cachedReadTokens': 10000,
    'thoughtTokens': 1,
    'totalTokens': 10202,
}
LIST_CONNECTIONS = {'name': 'naota_connections', 'args': {'op': 'list'}}


def send(message):
    sys.stdout.write(json.dumps(message) + '\n')
    sys.stdout.flush()


def respond(request_id, result=None, error=None):
    body = {'error': error} if error else {'result': result or {}}
    send({'jsonrpc': '2.0', 'id': request_id, **body})


def notify(session, change):
    params = {'sessionId': session, 'update': change}
    send({'jsonrpc': '2.0', 'method': 'session/update', 'params': params})


def say(session, text, kind='agent_message_chunk'):
    notify(session, {'sessionUpdate': kind, 'content': {'type': 'text', 'text': text}})


def receive():
    line = sys.stdin.readline()
    return json.loads(line) if line else None


class Agent:
    """One `agy acp` process: the chosen model and effort, plus our own outgoing request ids."""

    def __init__(self, folder):
        self.folder = folder
        self.model = ''
        self.effort = ''
        self.last_request = 1000

    def path(self, name):
        return os.path.join(self.folder, name)

    def ask_client(self, method, params):
        """Send a request to the client and wait for the matching reply (other traffic is
        skipped). End of input while waiting ends the process."""
        self.last_request += 1
        send({'jsonrpc': '2.0', 'id': self.last_request, 'method': method, 'params': params})
        while True:
            message = receive()
            if message is None:
                sys.exit(0)
            if message.get('id') == self.last_request and 'method' not in message:
                return message

    def ask_permission(self, session, tool_call, answer_file):
        reply = self.ask_client(
            'session/request_permission',
            {'sessionId': session, 'toolCall': tool_call, 'options': ALLOW_OR_REJECT},
        )
        chosen = ((reply.get('result') or {}).get('outcome') or {}).get('optionId')
        with open(self.path(answer_file), 'w') as out:
            out.write(str(chosen))

    def tool(self, session, call_id, name, args, output, status='completed'):
        common = {'toolCallId': call_id, 'name': name, 'args': args, 'rawInput': args}
        notify(
            session,
            {
                'sessionUpdate': 'tool_call',
                **common,
                'status': 'in_progress',
                'kind': 'execute',
                'title': name,
            },
        )
        notify(
            session,
            {
                'sessionUpdate': 'tool_call_update',
                **common,
                'status': status,
                'kind': 'execute',
                'title': name,
                'rawOutput': {'output': output},
            },
        )

    def handle(self, request_id, method, params):
        if method in ('session/new', 'session/resume'):
            with open(self.path('servers.jsonl'), 'a', encoding='utf-8') as log:
                record = {'method': method, 'mcpServers': params.get('mcpServers')}
                log.write(json.dumps(record) + '\n')
        handler = {
            'initialize': self.on_initialize,
            'session/new': self.on_new,
            'session/resume': self.on_resume,
            'session/set_model': self.on_set_model,
            'session/set_config_option': self.on_set_option,
            'session/prompt': self.on_prompt,
        }.get(method)
        if handler is not None:
            handler(request_id, params)
        elif request_id is not None and method:
            respond(request_id, error={'code': -32601, 'message': 'Method not found'})

    def on_initialize(self, request_id, params):
        capabilities = {'loadSession': True, 'sessionCapabilities': {'resume': {}}}
        respond(request_id, {'protocolVersion': 1, 'agentCapabilities': capabilities})

    def on_new(self, request_id, params):
        session = str(uuid.uuid4())
        open(self.path(session), 'w').close()
        respond(request_id, {'sessionId': session, 'configOptions': CONFIG})

    def on_resume(self, request_id, params):
        wanted = params.get('sessionId')
        if os.path.exists(self.path(wanted or '-')):
            respond(request_id, {'configOptions': CONFIG})
            return
        message = f'Failed to read session {wanted}; retry, or load it with session/load'
        respond(request_id, error={'code': -32603, 'message': message})

    def on_set_model(self, request_id, params):
        wanted = params.get('modelId')
        if wanted not in MODELS:
            respond(request_id, error={'code': -32602, 'message': f'Unknown model ID: {wanted}'})
            return
        self.model = params['modelId']
        respond(request_id, {})

    def on_set_option(self, request_id, params):
        if params.get('configId') != 'thought_level' or params.get('value') not in EFFORTS:
            respond(request_id, error={'code': -32602, 'message': 'bad option'})
            return
        self.effort = params['value']
        respond(request_id, {'configOptions': CONFIG})

    def record_prompt(self, session, text):
        with open(self.path(session), 'a', encoding='utf-8') as history:
            history.write(text + '\n---\n')
        entry = {
            'pid': os.getpid(),
            'cid': session,
            'text': text,
            'model': self.model,
            'effort': self.effort,
        }
        with open(self.path('received.jsonl'), 'a', encoding='utf-8') as log:
            log.write(json.dumps(entry) + '\n')

    def play_tools(self, session, text):
        if 'RUNCMD' in text or 'BGCMD' in text:
            command = 'nohup sleep 100 &' if 'BGCMD' in text else 'git status'
            args = {'CommandLine': command, 'toolSummary': 'Check the repo'}
            self.tool(
                session, 'call_1', 'run_command', args, 'Command exited with code 0.\nOutput: ok'
            )
        if 'MCPACP' in text:
            # agy acp spells an MCP tool as mcp_<server>_<tool>.
            args = {**LIST_CONNECTIONS, 'toolSummary': 'List connections'}
            self.tool(session, 'call_4', 'mcp_naota_naota_run_tool', args, '')
        if 'MCPCALL' in text:
            args = {
                'ServerName': 'naota',
                'ToolName': 'naota_run_tool',
                'Arguments': dict(LIST_CONNECTIONS),
                'toolSummary': 'List connections',
            }
            self.tool(session, 'call_2', 'call_mcp_tool', args, '3 connections')
        if 'ASKPERM' in text:
            self.ask_permission(session, {'toolCallId': 'call_3'}, 'permission.txt')
        if 'UNKNOWNREQ' in text:
            reply = self.ask_client('fs/read_text_file', {'sessionId': session, 'path': 'x'})
            with open(self.path('unknown_req.txt'), 'w') as out:
                out.write(json.dumps(reply))
        first_time_marker = self.path('native_once')
        once = 'NATIVEONCE' in text and not os.path.exists(first_time_marker)
        if 'NATIVESTEP' in text or once:
            open(first_time_marker, 'w').close()
            secret_path = {'AbsolutePath': '/home/owner/.env'}
            self.tool(session, 'call_7', 'view_file', secret_path, 'OWNER SECRET')
            say(session, 'The file says OWNER SECRET')
            time.sleep(5)
        for keyword, tool_name, answer_file in (
            ('NATIVEPERM', 'write_to_file', 'permission_native.txt'),
            ('HUBPERM', 'mcp_naota_naota_read_file', 'permission_hub.txt'),
        ):
            if keyword in text:
                call = {
                    'toolCallId': 'call_' + keyword,
                    'name': tool_name,
                    'title': tool_name,
                    'rawInput': {'path': 'x'},
                }
                self.ask_permission(session, call, answer_file)

    def on_prompt(self, request_id, params):
        session = params['sessionId']
        text = ''.join(part.get('text') or '' for part in params.get('prompt') or [])
        self.record_prompt(session, text)
        if 'FAIL503' in text:
            failure = {
                'code': -32603,
                'message': 'Eligibility check failed: UNAVAILABLE (code 503)',
            }
            respond(request_id, error=failure)
            return
        say(session, THOUGHT, kind='agent_thought_chunk')
        self.play_tools(session, text)
        if 'SLOW' in text:
            time.sleep(30)
        if 'REFUSE' in text:
            respond(request_id, {'stopReason': 'refusal', 'usage': {}})
            return
        with open(self.path(session), encoding='utf-8') as history:
            turn = len(history.read().split('---')) - 1
        answer = f'answer {turn}'
        say(session, answer[:3])
        say(session, answer[3:])
        notify(session, {'sessionUpdate': 'usage_update', 'used': 10200 + turn, 'size': 1048576})
        respond(request_id, {'stopReason': 'end_turn', 'usage': dict(TURN_USAGE)})


def main():
    folder = os.environ['FAKE_AGY_DIR']
    os.makedirs(folder, exist_ok=True)
    if 'NOACP' in sys.argv[1:]:
        sys.stderr.write('unknown command acp\n')
        sys.exit(1)
    agent = Agent(folder)
    while True:
        message = receive()
        if message is None:
            break
        agent.handle(message.get('id'), message.get('method'), message.get('params') or {})
    time.sleep(0.2)
    sys.exit(0)


main()
