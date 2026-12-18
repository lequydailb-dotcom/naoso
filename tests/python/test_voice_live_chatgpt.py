"""The ChatGPT Live provider (voice_live.ChatGPTLive).

    python tests/run.py voice_live_chatgpt

No real Codex: a fake AppServer records every request and lets the test push notifications
into the subscription queue. Pinned:
  - thread/start: ephemeral, read-only sandbox, never asks for approval, empty temp folder;
  - realtime/start: v3, webrtc, includeStartupContext=false (Codex may not look around the
    machine), juniper as default voice, handoffs managed by the client, chat history in
    initialItems, memory in the prompt;
  - the SDP answer comes back through the thread/realtime/sdp notification;
  - notification translation: draft and final user speech, Naota's speech, turn_done, handoff
    into ask_naota (a too-short request is joined with what was just said), a turn Codex opens
    on its own gets interrupted;
  - the brain's result goes out through appendSpeech, markdown stripped and short; typed text
    through appendText;
  - make_provider picks chatgpt without any key, and explains plainly when ChatGPT is not
    connected;
  - the label shown is "ChatGPT Live", without the words "song công".
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-chatgptlive-'))

import codex_realtime  # noqa: E402
import voice_live  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


THREAD_ID = 'th-9'


class FakeAppServer:
    """Records requests, answers thread/start, and feeds notifications to one subscriber."""

    def __init__(self):
        self.calls = []
        self.queue = None
        self.unsubscribed = []

    async def request(self, method, params=None, timeout=30.0):
        self.calls.append((method, params or {}))
        if method == 'thread/start':
            return {'thread': {'id': THREAD_ID}}
        return {}

    def subscribe(self, thread_id):
        self.queue = asyncio.Queue()
        return self.queue

    def unsubscribe(self, thread_id):
        self.unsubscribed.append(thread_id)

    def push(self, method, **params):
        params.setdefault('threadId', THREAD_ID)
        self.queue.put_nowait({'method': method, 'params': params})

    def params_of(self, method):
        return [params for name, params in self.calls if name == method]


def notification(method, **params):
    return {'method': method, 'params': params}


def provider_on(server, **options):
    async def get_server():
        return server

    return voice_live.ChatGPTLive(app_server_getter=get_server, **options)


async def next_event(events, timeout=2):
    return await asyncio.wait_for(events.__anext__(), timeout)


async def wait_for_request(server, method, attempts=100):
    for _ in range(attempts):
        if server.params_of(method):
            return
        await asyncio.sleep(0.02)


async def provider_round_trip():
    server = FakeAppServer()
    live = provider_on(server, memory_index='- Chủ dự án xưng anh, gọi Naota là em.')
    check('transport của ChatGPT Live là webrtc', live.transport == 'webrtc')
    check('giọng mặc định juniper', live.voice == 'juniper')
    await live.connect()

    thread_start = server.params_of('thread/start')[0]
    check(
        'thread/start: ephemeral, read-only, không duyệt quyền',
        thread_start.get('ephemeral') is True
        and thread_start.get('sandbox') == 'read-only'
        and thread_start.get('approvalPolicy') == 'never',
    )
    check(
        'thread/start: thư mục làm việc tạm và rỗng',
        os.path.isdir(thread_start.get('cwd', '')) and not os.listdir(thread_start['cwd']),
    )
    check(
        'thread/start: lượt Codex lỡ chạy chỉ được trả [FINAL]',
        '[FINAL]' in str(thread_start.get('developerInstructions')),
    )

    await live.restore_history(
        [
            {'role': 'user', 'content': 'Doanh thu hôm qua bao nhiêu?'},
            {'role': 'assistant', 'content': 'Hôm qua 11 triệu.'},
            {'role': 'system', 'content': 'bỏ qua'},
        ]
    )

    # start_webrtc waits for the answer carried by the sdp notification, so events() has to be
    # running already to pick it up.
    events = live.events()
    first_event = asyncio.ensure_future(events.__anext__())
    handshake = asyncio.ensure_future(live.start_webrtc('v=0 offer'))
    await asyncio.sleep(0.05)
    server.push('thread/realtime/started', version='v3')
    server.push('thread/realtime/sdp', sdp='v=0 answer')
    sdp_answer = await asyncio.wait_for(handshake, 2)
    check('answer SDP lấy từ thông báo thread/realtime/sdp', sdp_answer == 'v=0 answer')

    realtime_start = server.params_of('thread/realtime/start')[0]
    check(
        'realtime/start: v3, audio, webrtc mang offer',
        realtime_start.get('version') == 'v3'
        and realtime_start.get('outputModality') == 'audio'
        and realtime_start.get('transport') == {'type': 'webrtc', 'sdp': 'v=0 offer'},
    )
    check(
        'realtime/start: KHÔNG cho Codex soi máy (includeStartupContext=false)',
        realtime_start.get('includeStartupContext') is False,
    )
    check(
        'realtime/start: handoff do Naota lo', realtime_start.get('clientManagedHandoffs') is True
    )
    check('realtime/start: giọng juniper', realtime_start.get('voice') == 'juniper')
    check(
        'realtime/start: lịch sử chat vào initialItems (bỏ tin system)',
        realtime_start.get('initialItems')
        == [
            {'role': 'user', 'text': 'Doanh thu hôm qua bao nhiêu?'},
            {'role': 'assistant', 'text': 'Hôm qua 11 triệu.'},
        ],
    )
    prompt = realtime_start.get('prompt', '')
    check('realtime/start: bộ nhớ vào prompt', 'xưng anh' in prompt)
    # A saved form of address and language bind the whole call; they are not "context only".
    check(
        'realtime/start: memory label makes address form and language binding',
        'binding for the whole call' in prompt
        and 'chỉ làm ngữ cảnh' not in prompt
        and prompt.index('binding for the whole call') < prompt.index('xưng anh'),
    )
    check(
        'realtime/start: fixed locale does not switch language on a greeting',
        'never switch because of a greeting' in prompt
        and 'clearly speaks another language' not in prompt,
    )
    auto_live = provider_on(server, recognition_lang='auto')
    check(
        'auto locale keeps detecting the spoken language',
        "Detect the user's spoken language and reply in that language." in auto_live.system
        and 'never switch because of a greeting' not in auto_live.system,
    )

    # Translating the notification stream.
    server.push('thread/realtime/transcript/delta', role='user', delta='Doanh thu')
    server.push('thread/realtime/transcript/delta', role='user', delta=' hôm nay')
    server.push('thread/realtime/transcript/done', role='user', text='Doanh thu hôm nay')
    server.push('thread/realtime/transcript/delta', role='assistant', delta='Để em xem nhé.')
    server.push('thread/realtime/transcript/done', role='assistant', text='Để em xem nhé.')
    translated = [await asyncio.wait_for(first_event, 2)]
    for _ in range(4):
        translated.append(await next_event(events))
    check(
        'lời người dùng nháp rồi chốt',
        translated[0] == {'type': 'transcript', 'role': 'user', 'text': 'Doanh thu', 'final': False}
        and translated[1]['text'] == 'Doanh thu hôm nay'
        and translated[1]['final'] is False
        and translated[2]
        == {'type': 'transcript', 'role': 'user', 'text': 'Doanh thu hôm nay', 'final': True},
    )
    check(
        'lời Naota rồi turn_done',
        translated[3]['role'] == 'assistant'
        and translated[3]['text'] == 'Để em xem nhé.'
        and translated[4] == {'type': 'turn_done'},
    )

    full_request = 'Doanh thu hôm nay của cửa hàng là bao nhiêu'
    server.push(
        'thread/realtime/itemAdded',
        item={'type': 'handoff_request', 'handoff_id': 'h1', 'input_transcript': full_request},
    )
    handoff = await next_event(events)
    check(
        'handoff thành tool_call ask_naota mang yêu cầu',
        handoff['type'] == 'tool_call'
        and handoff['name'] == 'ask_naota'
        and handoff['id'] == 'h1'
        and handoff['args']['request'] == full_request,
    )

    server.push(
        'thread/realtime/transcript/done', role='user', text='Mở dashboard Facebook Ads cho anh'
    )
    await next_event(events)
    server.push(
        'thread/realtime/itemAdded',
        item={'type': 'handoff_request', 'handoff_id': 'h2', 'input_transcript': 'cho anh'},
    )
    short_handoff = await next_event(events)
    check(
        'handoff quá ngắn ghép câu người dùng vừa nói',
        'Mở dashboard Facebook Ads' in short_handoff['args']['request'],
    )

    server.push('turn/started', turn={'id': 'turn-7'})
    server.push('thread/realtime/transcript/delta', role='assistant', delta='x')
    await next_event(events)
    await asyncio.sleep(0.05)
    check(
        'lượt Codex tự mở bị turn/interrupt ngay',
        server.params_of('turn/interrupt') == [{'threadId': THREAD_ID, 'turnId': 'turn-7'}],
    )

    # A result is only spoken once the model has finished its current utterance (the speech
    # queue, see test_voice_live_speech_queue.py), so the "x" turn is closed first.
    server.push('thread/realtime/transcript/done', role='assistant', text='x')
    await next_event(events)
    live.SPEECH_GAP = 0
    markdown_result = (
        '## Doanh thu\n\n| Ngày | Tiền |\n|---|---|\n| Hôm nay | **12.500.000** |\n\n'
        'Tăng [8%](http://x) so với hôm qua. ' + 'Rất dài. ' * 200
    )
    await live.send_tool_result('h1', 'ask_naota', markdown_result)
    await wait_for_request(server, 'thread/realtime/appendSpeech')
    spoken = server.params_of('thread/realtime/appendSpeech')[0]['text']
    check(
        'kết quả đi appendSpeech, đã lột markdown',
        '##' not in spoken and '**' not in spoken and '](' not in spoken and '12.500.000' in spoken,
    )
    check('kết quả nói ra không quá 600 ký tự', len(spoken) <= 600)

    await live.send_text('Mở trang kết nối')
    check(
        'chữ gõ đi appendText',
        server.params_of('thread/realtime/appendText')
        == [{'threadId': THREAD_ID, 'text': 'Mở trang kết nối'}],
    )

    server.push('thread/realtime/closed', reason='server_error')
    closed = await next_event(events)
    check('phiên bị ngắt ngoài ý muốn thì báo lỗi', closed['type'] == 'error')

    await live.close()
    check(
        'đóng: realtime/stop và huỷ đăng ký',
        bool(server.params_of('thread/realtime/stop')) and server.unsubscribed == [THREAD_ID],
    )

    # A realtime error that arrives before any answer.
    failing_server = FakeAppServer()
    failing_live = provider_on(failing_server)
    await failing_live.connect()
    pending_event = asyncio.ensure_future(failing_live.events().__anext__())
    failing_handshake = asyncio.ensure_future(failing_live.start_webrtc('offer'))
    await asyncio.sleep(0.05)
    failing_server.push(
        'thread/realtime/error', message='thread does not support realtime conversation'
    )
    try:
        await asyncio.wait_for(failing_handshake, 2)
        check('lỗi realtime trước answer làm start_webrtc ném lỗi', False)
    except Exception as exc:
        check('lỗi realtime trước answer làm start_webrtc ném lỗi', 'realtime' in str(exc))
    pending_event.cancel()
    await failing_live.close()


asyncio.run(provider_round_trip())


def translate_all(messages):
    translator = voice_live.ChatGPTLive(app_server_getter=lambda: None)
    return [event for message in messages for event in translator.translate(message)]


def final_user_lines(events):
    return [e['text'] for e in events if e.get('role') == 'user' and e.get('final')]


# The real order measured on the dashboard (01/10): the model answers BEFORE the user's last
# words arrive, and the handoff comes BEFORE done. The first version committed early on those
# signals and produced a clipped "Chào em... khỏe", a stray "không" bubble, and the revenue
# question shown twice.
interleaved = translate_all(
    [
        notification(
            'thread/realtime/transcript/delta', role='user', delta='Chào em. Hôm nay em có khỏe'
        ),
        notification('thread/realtime/transcript/delta', role='assistant', delta='Dạ,'),
        notification('thread/realtime/transcript/delta', role='user', delta=' không'),
        notification(
            'thread/realtime/transcript/done', role='user', text='Chào em. Hôm nay em có khỏe không'
        ),
        notification('thread/realtime/transcript/delta', role='assistant', delta=' em khỏe ạ.'),
        notification('thread/realtime/transcript/done', role='assistant', text='Dạ, em khỏe ạ.'),
    ]
)
check(
    'lời Naota chen trước chữ cuối: chỉ MỘT bong bóng người dùng, đủ câu',
    final_user_lines(interleaved) == ['Chào em. Hôm nay em có khỏe không'],
)
bubble_order = [
    (e.get('role'), e.get('final'))
    for e in interleaved
    if e['type'] == 'transcript' and (e.get('final') or e.get('role') == 'assistant')
]
check(
    'câu người dùng chốt đứng TRƯỚC lời Naota đã giữ lại',
    bubble_order[:2] == [('user', True), ('assistant', False)]
    and interleaved[-1] == {'type': 'turn_done'},
)

REVENUE_QUESTION = 'Doanh thu hôm nay của cửa hàng là bao nhiêu em'
early_handoff = translate_all(
    [
        notification('thread/realtime/transcript/delta', role='user', delta=REVENUE_QUESTION),
        notification(
            'thread/realtime/itemAdded',
            item={
                'type': 'handoff_request',
                'handoff_id': 'h9',
                'input_transcript': 'là bao nhiêu em',
            },
        ),
        notification('thread/realtime/transcript/done', role='user', text=REVENUE_QUESTION),
    ]
)
check(
    'handoff tới trước done: câu hỏi chỉ hiện MỘT lần',
    final_user_lines(early_handoff) == [REVENUE_QUESTION],
)
early_call = next(e for e in early_handoff if e['type'] == 'tool_call')
check(
    'handoff tới trước done: yêu cầu lấy câu đang nghe dở cho đủ ý',
    early_call['args']['request'] == REVENUE_QUESTION,
)

# make_provider and the labels.
codex_realtime._find_cli = lambda: 'codex-fake'
SIGNED_IN = {'openai_oauth': {'refresh_token': 'r'}}
built = voice_live.make_provider(
    {'voice': {'live_provider': 'chatgpt', 'chatgpt_voice': 'maple'}, 'model': SIGNED_IN},
    memory_index='mem',
)
check(
    'make_provider: chatgpt không cần API key',
    isinstance(built, voice_live.ChatGPTLive) and built.voice == 'maple',
)
built = voice_live.make_provider(
    {'voice': {'live_provider': 'chatgpt', 'chatgpt_voice': 'marin'}, 'model': SIGNED_IN}
)
check('make_provider: giọng không hợp lệ cho v3 thì về juniper', built.voice == 'juniper')
codex_realtime._codex_logged_in = lambda: False
try:
    voice_live.make_provider({'voice': {'live_provider': 'chatgpt'}, 'model': {}})
    check('chưa nối ChatGPT thì báo lỗi dễ hiểu', False)
except RuntimeError as exc:
    check('chưa nối ChatGPT thì báo lỗi dễ hiểu', 'ChatGPT' in str(exc) and 'Models' in str(exc))

catalog = voice_live.catalog()
check(
    'catalog có ChatGPT Live, transport webrtc, 9 giọng',
    catalog['chatgpt']['label'].startswith('ChatGPT Live')
    and catalog['chatgpt']['transport'] == 'webrtc'
    and len(catalog['chatgpt']['voices']) == 9
    and catalog['gemini']['transport'] == 'pcm',
)
check(
    "không nhãn nhà cung cấp nào ghi 'song công'",
    not any('song công' in entry['label'].lower() for entry in catalog.values()),
)


def has_real_sample(voice):
    sample = ROOT / 'dashboard' / 'voices' / f'{voice}.mp3'
    return sample.exists() and sample.stat().st_size >= 5000


missing_samples = [voice for voice in voice_live.CHATGPT_VOICES if not has_real_sample(voice)]
check('đủ mẫu nghe thử cho 9 giọng ChatGPT Live (dashboard/voices)', not missing_samples)

if failures:
    print('\nFAIL:', len(failures), failures)
    raise SystemExit(1)
print('\nOK - ChatGPT Live provider')
