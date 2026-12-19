"""Checks for the fast voice lane brain in server/voice_brain.py.

Run alone or through `python tests/run.py voice_brain`.

Nothing here reaches the network or starts a real `agy`: the Antigravity process is a scripted
stand-in handed over through `spawn`, the API brain gets a fake `stream_fn`, and the Codex,
Claude and Grok brains get fake credentials, clients and CLIs. What is covered:
  - the ASK marker, the UI marker and the heard-text line are parsed out and never spoken;
  - message lists start with the system prompt and keep only the newest HISTORY_N turns;
  - each brain primes the first turn with history and sends only the new sentence after that;
  - errors from a brain become a RuntimeError a person can read;
  - the per-call brain registry reuses, rebuilds and cleans up brains;
  - main.py, config.py and app.js still carry the wiring the voice lane depends on.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-vbrain-'))

import voice_brain as vb  # noqa: E402

failed_labels = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


def speakable(text, start=0, final=False):
    return vb.split_speakable(text, start, final)


async def collect(stream):
    """Join every piece a brain yields into one string."""
    pieces = []
    async for piece in stream:
        pieces.append(piece)
    return ''.join(pieces)


async def runtime_error_of(awaitable):
    """Await something that should fail and hand back the RuntimeError text ('' if it did not)."""
    try:
        await awaitable
    except RuntimeError as exc:
        return str(exc)
    return ''


# Marker parsing and message building run first, at import time.
filler, request = vb.parse_marker('Để mình xem.\nNAOTA_ASK_MAIN: doanh thu hôm nay bao nhiêu\n')
check(
    'marker: waiting line plus request',
    filler == 'Để mình xem.' and request == 'doanh thu hôm nay bao nhiêu',
)
filler, request = vb.parse_marker('Hai cộng hai bằng bốn.')
check(
    'no marker: request is None and the text stays as it was',
    request is None and filler == 'Hai cộng hai bằng bốn.',
)
filler, request = vb.parse_marker('NAOTA_ASK_MAIN: mở Chrome')
check('marker with no waiting line: empty filler', filler == '' and request == 'mở Chrome')
filler, request = vb.parse_marker('  NAOTA_ASK_MAIN:   có khoảng trắng  \nchữ thừa sau')
check('marker padded with spaces: still caught and trimmed', request == 'có khoảng trắng')

thirty_turns = [{'role': 'user', 'content': f'u{i}'} for i in range(30)]
built = vb.build_messages(thirty_turns, 'câu mới')
check(
    'build_messages: system first, new sentence last',
    built[0]['role'] == 'system' and built[-1] == {'role': 'user', 'content': 'câu mới'},
)
check('build_messages: history trimmed to HISTORY_N turns', len(built) == vb.HISTORY_N + 2)
odd_history = [{'role': 'tool', 'content': 'x'}, {'role': 'assistant', 'content': ''}]
built = vb.build_messages(odd_history, 'q')
check(
    'build_messages: unknown role becomes user, empty content is dropped',
    len(built) == 3 and built[1]['role'] == 'user',
)


def check_split_speakable():
    check(
        'split: a few words with no stop yet -> nothing spoken',
        speakable('Xin lỗi Nam nhé, chắc') == ([], 0),
    )
    check(
        'split: a closed sentence is spoken, the open tail is kept',
        speakable('Xin lỗi Nam nhé. Chắc là do mạng')
        == (['Xin lỗi Nam nhé.'], len('Xin lỗi Nam nhé.')),
    )
    check(
        'split: two closed sentences at once -> one chunk holding both (fewer TTS calls)',
        speakable('Câu một. Câu hai! Câu ba đang')
        == (['Câu một. Câu hai!'], len('Câu một. Câu hai!')),
    )
    check(
        'split: the dot inside a decimal number does not end a sentence',
        speakable('Doanh thu 1.5 tỷ đang tăng') == ([], 0),
    )
    check(
        'split: a newline closes a chunk',
        speakable('Dòng một\nDòng hai đang') == (['Dòng một\n'], len('Dòng một\n')),
    )
    check(
        'split: final flushes the tail as ONE chunk',
        speakable('Câu một. đuôi dở', final=True)
        == (['Câu một. đuôi dở'], len('Câu một. đuôi dở')),
    )
    run_on = 'a' * 100 + ', ' + 'b' * 150
    chunks, upto = speakable(run_on)
    check(
        'split: an open tail longer than SPEAK_MAX is cut after the comma',
        chunks == ['a' * 100 + ', '] and upto == 102,
    )
    check(
        'split: a line that starts like a marker is held back',
        speakable('Để mình xem.\nNAOTA_ASK') == (['Để mình xem.\n'], len('Để mình xem.\n')),
    )
    marker_tail = 'Để mình xem.\nNAOTA_ASK_MAIN: doanh thu tháng này'
    check(
        'split: the marker line is dropped even on final',
        speakable(marker_tail, final=True) == (['Để mình xem.\n'], len(marker_tail)),
    )
    marker_middle = 'Để mình xem.\nNAOTA_ASK_MAIN: x\nXong rồi.\n'
    check(
        'split: a marker line in the middle is dropped, the next line is still spoken',
        speakable(marker_middle) == (['Để mình xem.\n', 'Xong rồi.\n'], len(marker_middle)),
    )
    check(
        'split: resumes from the earlier position',
        speakable('Câu một. Câu hai.', start=len('Câu một.'))
        == ([' Câu hai.'], len('Câu một. Câu hai.')),
    )


def check_ui_shortcut():
    # The UI line drives the dashboard straight away, without waking the main brain.
    check(
        'ui: open a page -> (spoken text, action, target)',
        vb.parse_ui('Mở ngay.\nNAOTA_UI: open_page models')
        == ('Mở ngay.', ('open_page', 'models')),
    )
    check(
        'ui: expand a sidebar group',
        vb.parse_ui('Bung mục Năng lực nhé.\nNAOTA_UI: open_group nang_luc')
        == ('Bung mục Năng lực nhé.', ('open_group', 'nang_luc')),
    )
    check(
        'ui: no spoken text means an empty string',
        vb.parse_ui('NAOTA_UI: sidebar close') == ('', ('sidebar', 'close')),
    )
    check(
        'ui: an action the model made up is IGNORED, text kept and nothing runs',
        vb.parse_ui('NAOTA_UI: rm -rf /') == ('NAOTA_UI: rm -rf /', None),
    )
    check(
        'ui: an ordinary sentence is left alone',
        vb.parse_ui('Doanh thu hôm nay bao nhiêu?') == ('Doanh thu hôm nay bao nhiêu?', None),
    )
    check(
        'ui: the NAOTA_UI line never reaches the speaker',
        speakable('Mở ngay.\nNAOTA_UI: open_page models', final=True)[0] == ['Mở ngay.\n'],
    )
    check(
        'ui: a half streamed word matching the marker start is held, not spoken',
        speakable('Mở ngay.\nNAOTA_U') == (['Mở ngay.\n'], len('Mở ngay.\n')),
    )
    check(
        'voice prompt teaches the NAOTA_UI format',
        vb.UI_MARKER in vb.SYSTEM_PROMPT and 'open_group' in vb.SYSTEM_PROMPT,
    )
    # The voice model is small: it only writes the right page id when the prompt pairs each id
    # with the Vietnamese label people say out loud.
    check(
        'prompt pairs page ids with their Vietnamese labels',
        'plugins (công cụ)' in vb.SYSTEM_PROMPT
        and 'skills (kỹ năng)' in vb.SYSTEM_PROMPT
        and 'workspace (cộng sự, trợ lý, quy trình)' in vb.SYSTEM_PROMPT,
    )


def check_heard_line():
    # The speech recogniser may write "Nauta" while the brain understood "Naota". The brain puts
    # what it understood on a first NAOTA_NGHE line; the server swaps it into the user bubble and
    # never reads it aloud, so the person can see how they were understood.
    check('voice prompt teaches the NAOTA_NGHE first line', vb.NGHE_MARKER in vb.SYSTEM_PROMPT)
    rest, heard = vb.parse_nghe(
        'NAOTA_NGHE: Naota ơi mở lịch\nỪ, để xem ngay.\nNAOTA_ASK_MAIN: mở lịch'
    )
    check(
        'parse_nghe: peels the first line and keeps the rest intact',
        heard == 'Naota ơi mở lịch' and rest == 'Ừ, để xem ngay.\nNAOTA_ASK_MAIN: mở lịch',
    )
    rest, heard = vb.parse_nghe('Ừ.\n  NAOTA_NGHE:   hey Naota  ')
    check(
        'parse_nghe: a marker past the first line is still caught and trimmed',
        heard == 'hey Naota' and rest == 'Ừ.\n',
    )
    check(
        'parse_nghe: no marker -> unchanged text and None',
        vb.parse_nghe('Hai cộng hai bằng bốn.') == ('Hai cộng hai bằng bốn.', None),
    )
    check('parse_nghe: an empty marker counts as none', vb.parse_nghe('NAOTA_NGHE:\nỪ')[1] is None)
    check(
        'tach_nghe_dau: only looks at a first line that is already closed',
        vb.tach_nghe_dau('NAOTA_NGHE: Naota ơi\nỪ') == ('Ừ', 'Naota ơi')
        and vb.tach_nghe_dau('Ừ.\nNAOTA_NGHE: x') == ('Ừ.\nNAOTA_NGHE: x', None)
        and vb.tach_nghe_dau('NAOTA_NGHE: chưa khép') == ('NAOTA_NGHE: chưa khép', None),
    )
    check(
        'split_speakable: an open NAOTA_NGHE line is held, not read',
        vb.split_speakable('NAOTA_NGHE: Naota ơi mở lịch.', 0, False) == ([], 0),
    )
    check(
        'split_speakable: on final the NAOTA_NGHE line is dropped',
        vb.split_speakable('NAOTA_NGHE: Naota ơi mở lịch.', 0, True)[0] == [],
    )
    check(
        'split_speakable: a closed NAOTA_NGHE line is dropped, the next sentence is read',
        vb.split_speakable('NAOTA_NGHE: Naota ơi.\nỪ, để xem.\n', 0, False)[0] == ['Ừ, để xem.\n'],
    )


def check_replace_last_message():
    from pathlib import Path
    from sessions import SessionStore

    store = SessionStore(Path(os.environ['NAOTA_STATE_DIR']) / 'nghe.db')
    sid = store.create_session(brain='b', engine='e', model='m')
    store.append_message(sid, 'user', 'hey Nauta mở lịch')
    check(
        'replace_last_message: swaps the last user message',
        store.replace_last_message(sid, 'user', 'hey Naota mở lịch') is True
        and store.get_messages(sid)[-1]['content'] == 'hey Naota mở lịch',
    )
    store.append_message(sid, 'assistant', 'Rồi.')
    check(
        'replace_last_message: leaves it alone when the last message has another role',
        store.replace_last_message(sid, 'user', 'x') is False
        and store.get_messages(sid)[-1]['content'] == 'Rồi.',
    )


def check_heard_line_wiring():
    main_src = (SERVER / 'main.py').read_text(encoding='utf-8', errors='replace')
    check(
        'main: the fast lane peels NAOTA_NGHE while streaming and again at the end',
        'voice_brain.tach_nghe_dau(reply)' in main_src
        and 'voice_brain.parse_nghe(reply)' in main_src,
    )
    # Writing the fixed text and the destructive rewrites are exercised in
    # test_voice_turn_integrity.py; here only the dashboard hooks are looked up.
    app_src = (ROOT / 'dashboard' / 'app.js').read_text(encoding='utf-8', errors='replace')
    check(
        'app.js: takes user_text and replaces the last user bubble and convo entry',
        "pkt.type === 'user_text'" in app_src and 'function updateUserMsg' in app_src,
    )
    # The bubble shows only the understood sentence, with no raw recogniser line under it.
    check(
        'app.js: does NOT show the raw recogniser text under the bubble',
        'app.nghe_tho' not in app_src and 'nghe-tho' not in app_src,
    )


class ScriptedStdin:
    def __init__(self):
        self.sent = []
        self.closed = False

    def write(self, data):
        self.sent.append(data.decode('utf-8'))

    async def drain(self):
        return None

    def close(self):
        self.closed = True


class ScriptedStdout:
    """Plays back one list of JSON events per turn, then reports end of stream."""

    def __init__(self, turns):
        self.turns = list(turns)

    async def readline(self):
        while self.turns and not self.turns[0]:
            self.turns.pop(0)
        if not self.turns:
            return b''
        event = self.turns[0].pop(0)
        return (json.dumps(event, ensure_ascii=False) + '\n').encode('utf-8')


class ScriptedAgyProcess:
    def __init__(self, turns):
        self.stdin = ScriptedStdin()
        self.stdout = ScriptedStdout(turns)
        self.returncode = None
        self.killed = False
        self.args = None

    def kill(self):
        self.killed = True
        self.returncode = -9

    async def wait(self):
        return self.returncode


def agy_turn(deltas, status='SUCCESS', response='', error=''):
    """The events agy prints for one turn: text deltas, then a closing result."""
    events = []
    for delta in deltas:
        step = {'step_type': 'agent_response', 'state': 'ACTIVE', 'text_delta': delta}
        events.append({'event': 'step_update', 'step_update': step})
    result = {'status': status, 'response': response, 'error': error}
    events.append({'event': 'result', 'result': result})
    return events


def sent_prompt(process, index):
    return json.loads(process.stdin.sent[index])


async def check_antigravity():
    started = []

    async def spawn(args):
        process = ScriptedAgyProcess(
            [
                agy_turn(['Xin ', 'chào.']),
                agy_turn([], response='Trả nguyên câu.'),
                agy_turn([], status='ERROR', error='hết hạn mức'),
            ]
        )
        process.args = args
        started.append(process)
        return process

    brain = vb.AntigravityVoiceBrain(model='gemini-3.8-flash-low', spawn=spawn)
    earlier = [{'role': 'user', 'content': 'trước đó'}, {'role': 'assistant', 'content': 'ừ'}]
    reply = await collect(brain.stream('Chào Naota', earlier))
    check('agy: stream joins the text deltas', reply == 'Xin chào.')
    check(
        'agy: command line has --input-format stream-json and the model',
        '--input-format' in started[0].args and 'gemini-3.8-flash-low' in started[0].args,
    )
    opening = sent_prompt(started[0], 0)
    opening_text = opening['message']['content']
    check(
        'agy: stdin shape is event=user with message.role=user',
        opening['event'] == 'user' and opening['message']['role'] == 'user',
    )
    check(
        'agy: first turn carries the instructions, the history and the sentence',
        'HƯỚNG DẪN' in opening_text
        and 'trước đó' in opening_text
        and opening_text.endswith('Chào Naota'),
    )

    reply = await collect(brain.stream('Câu hai', []))
    check(
        'agy: later turns send only the sentence',
        sent_prompt(started[0], 1)['message']['content'] == 'Câu hai',
    )
    check('agy: with no text_delta the result.response is used', reply == 'Trả nguyên câu.')

    problem = await runtime_error_of(collect(brain.stream('Câu ba', [])))
    check('agy: result ERROR -> RuntimeError carrying the reason', 'hết hạn mức' in problem)
    # The script is used up now, so stdout ends as if the process died mid turn.
    problem = await runtime_error_of(collect(brain.stream('Câu bốn', [])))
    check(
        'agy: process closing mid turn -> a clear error',
        'đóng tiến trình' in problem and started[0].killed,
    )
    await collect(brain.stream('Câu năm', []))
    check(
        'agy: after dying it starts a new process and primes it again',
        len(started) == 2 and 'HƯỚNG DẪN' in sent_prompt(started[1], 0)['message']['content'],
    )
    await brain.close()


async def check_api_brain():
    async def text_stream(api_key, model, messages, reasoning='off'):
        assert api_key == 'k' and model == 'm' and messages[0]['role'] == 'system'
        yield {'type': 'text', 'content': 'A'}
        yield {'type': 'usage', 'input': 1, 'output': 1}
        yield {'type': 'text', 'content': 'B'}

    async def failing_stream(api_key, model, messages, reasoning='off'):
        yield {'type': 'error', 'content': 'Groq 429'}

    reply = await collect(vb.ApiVoiceBrain('groq', 'k', 'm', stream_fn=text_stream).stream('q', []))
    check('api: only text events are kept', reply == 'AB')
    failing = vb.ApiVoiceBrain('groq', 'k', 'm', stream_fn=failing_stream)
    problem = await runtime_error_of(collect(failing.stream('q', [])))
    check('api: an error event -> RuntimeError', '429' in problem)


async def check_registry():
    settings = {
        'voice': {
            'mode': 'fast',
            'brain_provider': 'groq',
            'brain_models': {'groq': 'm1', 'antigravity': 'gemini-x'},
        },
        'model': {'groq_api_key': 'gk'},
    }
    conf = vb.config_from_settings(settings)
    # The old text-only noise filter is gone, so loc_tap_am is always off.
    expected = {
        'mode': 'fast',
        'provider': 'groq',
        'model': 'm1',
        'api_key': 'gk',
        'loc_tap_am': False,
    }
    check('config_from_settings: picks the key and model of the chosen provider', conf == expected)
    # The legacy brain_model key was one string shared by every brain; switching brains would
    # pass another vendor's model name along (Antigravity receiving "--model gpt-6-luna").
    # It is ignored and the vendor default is used instead.
    legacy = vb.config_from_settings(
        {
            'voice': {
                'mode': 'fast',
                'brain_provider': 'antigravity',
                'brain_model': 'gpt-6-luna',
                'brain_models': {'codex': 'gpt-6-luna'},
            }
        }
    )
    check(
        "config_from_settings: neither another brain's model nor the legacy brain_model leaks in",
        legacy['model'] == '',
    )

    first = await vb.get_brain('s1', conf)
    again = await vb.get_brain('s1', conf)
    check('get_brain: the same call reuses its brain', first is again and vb.active_count() == 1)
    rebuilt = await vb.get_brain('s1', dict(conf, model='m2'))
    check(
        'get_brain: a new model rebuilds the brain', rebuilt is not first and rebuilt.model == 'm2'
    )
    problem = await runtime_error_of(
        vb.get_brain('s2', {'provider': 'gemini', 'model': '', 'api_key': ''})
    )
    check('get_brain: missing key -> error pointing at the Models page', 'Models' in problem)
    problem = await runtime_error_of(
        vb.get_brain('s3', {'provider': '', 'model': '', 'api_key': ''})
    )
    check('get_brain: no provider chosen -> clear error', 'Chưa chọn' in problem)
    await vb.close_all()
    check('close_all empties the registry', vb.active_count() == 0)


async def check_codex():
    for name in ('codex', 'claude', 'grok'):
        check(
            f'BRAIN_PROVIDERS lists {name} as a plan brain (empty key_field)',
            name in vb.BRAIN_PROVIDERS
            and vb.BRAIN_PROVIDERS[name]['key_field'] == ''
            and name not in vb.PROVIDERS,
        )

    received = {}

    async def codex_stream(token, account, model, messages, reasoning='off'):
        received['token'] = token
        received['account'] = account
        received['model'] = model
        received['system'] = messages[0]['content']
        received['last'] = messages[-1]['content']
        yield {'type': 'meta', 'model': model}
        yield {'type': 'text', 'content': 'Ừ, '}
        yield {'type': 'text', 'content': 'được.'}

    async def codex_over_limit(token, account, model, messages, reasoning='off'):
        yield {'type': 'limit_exceeded', 'provider': 'ChatGPT'}

    signed_in = vb.CodexVoiceBrain(
        model='gpt-x',
        creds_fn=lambda: {'access_token': 'tk', 'account_id': 'acc'},
        stream_fn=codex_stream,
    )
    reply = await collect(signed_in.stream('chào', [{'role': 'user', 'content': 'trước đó'}]))
    check('codex: text deltas are joined', reply == 'Ừ, được.')
    check(
        'codex: token, account, model, voice system prompt and last sentence go through',
        received['token'] == 'tk'
        and received['account'] == 'acc'
        and received['model'] == 'gpt-x'
        and received['system'] == vb.SYSTEM_PROMPT
        and received['last'] == 'chào',
    )
    signed_out = vb.CodexVoiceBrain(creds_fn=lambda: None, stream_fn=codex_stream)
    problem = await runtime_error_of(collect(signed_out.stream('q', [])))
    check('codex: OAuth not connected -> error pointing at the Models page', 'Models' in problem)
    over_limit = vb.CodexVoiceBrain(
        creds_fn=lambda: {'access_token': 't'}, stream_fn=codex_over_limit
    )
    problem = await runtime_error_of(collect(over_limit.stream('q', [])))
    check('codex: plan limit reached -> clear RuntimeError', 'hạn mức' in problem)


# claude_pieces recognises SDK messages by CLASS NAME, so these stand-ins keep the SDK names.
class StreamEvent:
    def __init__(self, text):
        delta = {'type': 'text_delta', 'text': text}
        self.event = {'type': 'content_block_delta', 'delta': delta}


class TextBlock:
    def __init__(self, text):
        self.text = text


class AssistantMessage:
    def __init__(self, text):
        self.content = [TextBlock(text)]


class ResultMessage:
    def __init__(self, is_error=False, result=''):
        self.is_error = is_error
        self.result = result


class ScriptedClaudeClient:
    """Same calls as ClaudeSDKClient: query, receive_response, disconnect."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.queries = []
        self.disconnected = False

    async def query(self, text):
        self.queries.append(text)

    async def receive_response(self):
        for message in self.replies.pop(0):
            yield message

    async def disconnect(self):
        self.disconnected = True


async def check_claude():
    clients = []

    async def client_factory():
        client = ScriptedClaudeClient(
            [
                [
                    StreamEvent('Xin '),
                    StreamEvent('chào.'),
                    AssistantMessage('Xin chào.'),
                    ResultMessage(),
                ],
                [AssistantMessage('Không stream.'), ResultMessage()],
                [ResultMessage(is_error=True, result='hết hạn mức')],
            ]
        )
        clients.append(client)
        return client

    brain = vb.ClaudeVoiceBrain(model='haiku', client_factory=client_factory)
    reply = await collect(brain.stream('chào', [{'role': 'assistant', 'content': 'trước đó'}]))
    check(
        'claude: deltas are streamed and the AssistantMessage is NOT repeated', reply == 'Xin chào.'
    )
    opening = clients[0].queries[0]
    check(
        'claude: first turn primes history but not instructions (they go in system_prompt)',
        'trước đó' in opening and 'HƯỚNG DẪN' not in opening and opening.endswith('chào'),
    )
    reply = await collect(brain.stream('câu hai', []))
    check(
        'claude: later turn sends only the sentence on the same client; no delta uses AssistantMessage',
        clients[0].queries[1] == 'câu hai' and reply == 'Không stream.' and len(clients) == 1,
    )
    problem = await runtime_error_of(collect(brain.stream('câu ba', [])))
    check(
        'claude: an error ResultMessage -> RuntimeError carrying the reason',
        'hết hạn mức' in problem,
    )
    await brain.close()
    check('claude: close disconnects the client', clients[0].disconnected and brain.client is None)
    check('claude_pieces: unknown messages are skipped', vb.claude_pieces(object()) == [])


class ScriptedGrokCli:
    """Shaped like GrokCLI.query: only a final answer, and a session id after the first turn."""

    def __init__(self):
        self.session_id = None
        self.prompts = []

    async def query(self, prompt):
        self.prompts.append(prompt)
        self.session_id = 's-1'
        yield {'type': 'usage', 'input': 1, 'output': 1}
        yield {'type': 'final', 'content': 'Trả một cục.'}


async def check_grok_and_factory():
    brain = vb.GrokVoiceBrain(cli_factory=ScriptedGrokCli)
    reply = await collect(brain.stream('chào', [{'role': 'user', 'content': 'trước đó'}]))
    check('grok: uses final when there is no text', reply == 'Trả một cục.')
    check('grok: first turn primes the history (no thread yet)', 'trước đó' in brain.cli.prompts[0])
    await collect(brain.stream('câu hai', []))
    check('grok: once a thread exists only the sentence is sent', brain.cli.prompts[1] == 'câu hai')

    check(
        '_make: codex, claude and grok build the right classes',
        isinstance(vb._make({'provider': 'codex', 'model': ''}), vb.CodexVoiceBrain)
        and isinstance(vb._make({'provider': 'claude', 'model': ''}), vb.ClaudeVoiceBrain)
        and vb._make({'provider': 'claude', 'model': ''}).model == 'haiku'
        and isinstance(vb._make({'provider': 'grok', 'model': 'grok-4.6'}), vb.GrokVoiceBrain),
    )


def check_pending_tasks():
    check('pending: no work yet -> empty note', vb.pending_note('p1') == '')
    position = vb.note_task_start('p1', 'xem doanh thu hôm nay')
    vb.note_task_start('p1', 'gửi mail cho Lan')
    note = vb.pending_note('p1', now=vb.pending_tasks('p1')[0]['at'] + 12)
    check(
        'pending: two jobs, the note names both with seconds and says not to make things up',
        position == 1
        and 'doanh thu' in note
        and 'gửi mail' in note
        and '12 giây' in note
        and 'đừng bịa' in note,
    )
    vb.note_task_done('p1', 'xem doanh thu hôm nay')
    check(
        'pending: finishing one leaves one',
        len(vb.pending_tasks('p1')) == 1 and 'gửi mail' in vb.pending_note('p1'),
    )
    vb.note_task_done('p1', 'gửi mail cho Lan')
    check(
        'pending: finishing all empties the list',
        vb.pending_note('p1') == '' and vb.pending_tasks('p1') == [],
    )
    vb.note_task_done('p1', 'không có')  # finishing an unknown job must not raise
    check(
        'prompt: demands one confirming sentence, background work and a self-contained request',
        'MỘT câu xác nhận' in vb.SYSTEM_PROMPT
        and 'chạy NỀN' in vb.SYSTEM_PROMPT
        and 'tự đứng được' in vb.SYSTEM_PROMPT,
    )


def check_main_wiring():
    main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
    blocking_handoff = (
        'await run_turn(conv_sid, user_message, brain, turn_tag, runtime_trace)\n\n'
        '        async def _voice_bg_task'
    )
    check(
        'main: NAOTA_ASK_MAIN ends the voice turn at once and hands off, no awaited run_turn',
        'asyncio.create_task(_voice_bg_task(ask, conv_sid, brain, call_lang=call_lang))' in main_src
        and 'close_turn(answer, engine_label, engine_model, background=ask)' in main_src
        and blocking_handoff not in main_src,
    )
    # The one-off key belongs to the ENGINE thread, so two background jobs run side by side
    # instead of queueing on one thread. It is not the conversation key: the turn still lands in
    # the chat being spoken to through `phien_kho` (see test_viec_nen_giong_dung_khung_chat).
    check(
        'main: background job gets its own session key to run in parallel, then push_to_chat',
        'f"voice:{conv_sid}:{uuid.uuid4().hex[:8]}"' in main_src
        and '_voice_ask_naota(request, conv_sid, brain, key=engine_key, call_lang=call_lang)'
        in main_src
        and 'await push_to_chat(conv_sid, result' in main_src
        and 'meta={"chat_id": circuit, "call_lang": call_lang}' in main_src,
    )
    check(
        'main: the sentence sent to the voice brain includes pending_note',
        'voice_brain.pending_note(conv_sid)' in main_src,
    )
    check(
        'main: /voice/options reports readiness for codex, claude and grok',
        'elif pid == "codex":' in main_src
        and 'elif pid == "claude":' in main_src
        and 'elif pid == "grok":' in main_src,
    )
    main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
    check(
        'main: voice branch in the WS handler',
        'payload.get("voice")' in main_src and 'run_voice_turn(' in main_src,
    )
    check(
        'main: fast lane only pushes speakable text through split_speakable (marker stays silent)',
        'voice_brain.split_speakable(reply, spoken_upto, final)' in main_src,
    )
    check('main: a broken voice brain falls back to run_turn', 'rơi về bộ não chính' in main_src)
    ui_call = 'voice_brain.parse_ui(reply)'
    check(
        'main: UI commands go STRAIGHT to the dashboard, not through the main brain',
        ui_call in main_src
        and main_src.index(ui_call) < main_src.index('voice_brain.parse_marker(reply)'),
    )
    check(
        'main: has POST /stt and GET /voice/options',
        '@app.post("/stt")' in main_src and '@app.get("/voice/options")' in main_src,
    )
    check('main: has WS /ws/voice-live', '@app.websocket("/ws/voice-live")' in main_src)
    config_src = (SERVER / 'config.py').read_text(encoding='utf-8')
    # The fast lane is the default mode.
    for needle in ('brain_provider', 'stt_provider', 'live_provider', "'mode': 'fast'"):
        check(f'config defaults include {needle}', needle in config_src)


async def run_brain_checks():
    await check_antigravity()
    await check_api_brain()
    await check_registry()
    await check_codex()
    await check_claude()
    await check_grok_and_factory()
    check_pending_tasks()
    check_main_wiring()


check_split_speakable()
check_ui_shortcut()
check_heard_line()
check_replace_last_message()
check_heard_line_wiring()
asyncio.run(run_brain_checks())
if failed_labels:
    print('\nFAIL:', len(failed_labels), failed_labels)
    raise SystemExit(1)
print('\nOK - voice_brain')
