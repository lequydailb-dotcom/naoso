"""Imitation of `agy --input-format stream-json --output-format stream-json`, as of agy 1.5.15.

test_agy_warm.py and the other agy tests run it instead of the real binary. Behaviour copied from
the real thing:
- an `init` event with the conversation id comes out before anything else;
- `--conversation <id>` continues a conversation this fake has seen; an unknown id gets a warning
  on stderr and a NEW conversation under a different id (still exit 0, no error);
- every stdin line {"event":"user","message":{...}} is one turn: a few step updates, then a
  `result` whose usage is the process's RUNNING TOTAL, just like the real binary reports it;
- end of stdin means exit 0.

State is kept in the folder given by FAKE_AGY_DIR: one file per conversation, plus
`received.jsonl` listing each message the process got (pid, conversation, text) so a test can see
what Naota sent.

Keywords in a message change the turn: RUNCMD (a command that finished), BGCMD (a command left
running in the background), FAIL503 (a provider error before any work), SLOW (a long turn).
NOINIT on the command line makes the process quit before `init`.
"""

import json
import os
import sys
import time
import uuid

STEP_INPUT_TOKENS = 200
STEP_CACHE_TOKENS = 10000
OUTPUT_TOKENS = 2
TURN_SEPARATOR = '\n---\n'


def emit(event):
    sys.stdout.write(json.dumps(event) + '\n')
    sys.stdout.flush()


def step(conversation, index, status, kind, **extra):
    body = {'conversation_id': conversation, 'step_index': index, 'state': status}
    body['step_type'] = kind
    body.update(extra)
    emit({'event': 'step_update', 'step_update': body})


def open_conversation(folder, requested):
    """Id of the conversation to use: the requested one if it exists, else a brand-new one."""
    if requested and os.path.exists(os.path.join(folder, requested)):
        return requested
    if requested:
        sys.stderr.write(f'warning: conversation "{requested}" not found\n')
        sys.stderr.flush()
    fresh = str(uuid.uuid4())
    open(os.path.join(folder, fresh), 'w').close()
    return fresh


def run_tool(conversation, index, background):
    command = 'nohup sleep 100 &' if background else 'git status'
    params = {'CommandLine': command, 'toolSummary': 'Check the repo'}
    tool = {'name': 'run_command', 'parameters': params}
    step(conversation, index, 'ACTIVE', 'tool', tool_name='run_command', tool_info=tool)
    finished = dict(tool, output='Command exited with code 0.\nOutput: ok')
    step(conversation, index, 'DONE', 'tool', tool_name='run_command', tool_info=finished)


def main():
    folder = os.environ['FAKE_AGY_DIR']
    os.makedirs(folder, exist_ok=True)
    args = sys.argv[1:]
    if 'NOINIT' in args:
        sys.stderr.write('fatal: cannot start\n')
        sys.exit(1)
    requested = args[args.index('--conversation') + 1] if '--conversation' in args else ''
    conversation = open_conversation(folder, requested)
    history = os.path.join(folder, conversation)
    emit(
        {
            'event': 'init',
            'conversation_id': conversation,
            'init': {'model': 'fake', 'cwd': os.getcwd()},
        }
    )

    input_so_far = 0
    cache_so_far = 0
    for raw in sys.stdin:
        if not raw.strip():
            continue
        text = json.loads(raw.strip())['message']['content']
        with open(history, 'a', encoding='utf-8') as log:
            log.write(text + TURN_SEPARATOR)
        with open(os.path.join(folder, 'received.jsonl'), 'a', encoding='utf-8') as log:
            log.write(json.dumps({'pid': os.getpid(), 'cid': conversation, 'text': text}) + '\n')
        step(conversation, 0, 'DONE', 'user_input')

        if 'FAIL503' in text:
            failure = {'message': 'Eligibility check failed: UNAVAILABLE (code 503)'}
            emit(
                {
                    'event': 'result',
                    'result': {
                        'conversation_id': conversation,
                        'status': 'ERROR',
                        'error': failure,
                    },
                }
            )
            continue

        index = 1
        if 'RUNCMD' in text or 'BGCMD' in text:
            run_tool(conversation, index, background='BGCMD' in text)
            index += 1
        if 'SLOW' in text:
            time.sleep(30)

        with open(history, encoding='utf-8') as log:
            turns = len(log.read().split('---')) - 1
        reply = f'answer {turns}'
        input_so_far += STEP_INPUT_TOKENS
        cache_so_far += STEP_CACHE_TOKENS
        step(conversation, index, 'ACTIVE', 'agent_response', text_delta=reply[:3])
        step_usage = {
            'input_tokens': STEP_INPUT_TOKENS,
            'output_tokens': OUTPUT_TOKENS,
            'cache_read_tokens': STEP_CACHE_TOKENS,
            'total_tokens': STEP_INPUT_TOKENS + OUTPUT_TOKENS,
        }
        step(conversation, index, 'DONE', 'agent_response', text_delta=reply[3:], usage=step_usage)
        # Usage in `result` is cumulative for the whole process, not per turn.
        running_usage = {
            'input_tokens': input_so_far,
            'output_tokens': OUTPUT_TOKENS,
            'cache_read_tokens': cache_so_far,
        }
        emit(
            {
                'event': 'result',
                'result': {
                    'conversation_id': conversation,
                    'status': 'SUCCESS',
                    'response': reply,
                    'usage': running_usage,
                },
            }
        )
    time.sleep(0.2)
    sys.exit(0)


main()
