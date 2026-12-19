"""API-key brains stream their answer piece by piece, including turns that call tools.

    python tests/run.py api_stream_vong     (offline: a scripted provider listens on localhost)

Each round of the tool loop used to call the model without streaming, so nothing showed until
the whole answer was written. This file covers:
- Chat Completions (OpenAI, OpenRouter, Gemini, Groq, DeepSeek, Ollama, OpenAI Compatible): text
  arrives as `delta` pieces, tool calls are rebuilt from their fragments, the final `text` event
  carries `streamed`;
- Anthropic Messages: text_delta pieces, tool_use rebuilt from input_json_delta, thinking blocks
  passed back untouched;
- fallbacks: a provider refusing to stream, one answering plain JSON, an error mid-stream, and a
  connection dropped before the first byte;
- a round that forces a tool call shows no preview text; NAOTA_API_STREAM_TOOLS=0 turns it all off;
- the dashboard forwards `delta` and does not print an already shown answer a second time.
"""

from _paths import ROOT  # noqa: E402
import asyncio
import json
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-asv-')
os.environ.pop('NAOTA_API_STREAM_TOOLS', None)

import engine  # noqa: E402

failures = []


def check(label, passed, detail=None):
    shown = '' if passed or detail is None else f'  [{detail}]'
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failures.append(label)


class Upstream:
    """State shared by the scripted provider and the test body."""

    received = []  # every request body, or {'dropped': True} for a cut connection
    script = []  # one responder per expected request, used front to back
    drops_left = 0  # how many streamed requests to hang up on without answering


def write_sse(handler, events, anthropic=False):
    handler.send_response(200)
    handler.send_header('Content-Type', 'text/event-stream')
    handler.end_headers()
    for event in events:
        frame = b''
        if anthropic:
            frame += f'event: {event.get("type")}\n'.encode()
        frame += b'data: ' + json.dumps(event, ensure_ascii=False).encode() + b'\n\n'
        handler.wfile.write(frame)
    if not anthropic:
        handler.wfile.write(b'data: [DONE]\n\n')


def write_json(handler, status, payload):
    encoded = json.dumps(payload, ensure_ascii=False).encode()
    handler.send_response(status)
    handler.send_header('Content-Type', 'application/json')
    handler.send_header('Content-Length', str(len(encoded)))
    handler.end_headers()
    handler.wfile.write(encoded)


def streams(events, anthropic=False):
    return lambda handler, _body: write_sse(handler, events, anthropic)


def answers_json(status, payload):
    return lambda handler, _body: write_json(handler, status, payload)


class ScriptedProvider(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        return

    def do_POST(self):
        size = int(self.headers['Content-Length'])
        body = json.loads(self.rfile.read(size))
        if body.get('stream') and Upstream.drops_left > 0:
            # Send nothing back: httpx sees the server hang up (RemoteProtocolError).
            Upstream.drops_left -= 1
            Upstream.received.append({'dropped': True})
            self.close_connection = True
            return
        Upstream.received.append(body)
        responder = Upstream.script.pop(0)
        responder(self, body)


server = ThreadingHTTPServer(('127.0.0.1', 0), ScriptedProvider)
threading.Thread(target=server.serve_forever, daemon=True).start()
base_url = 'http://127.0.0.1:%d' % server.server_address[1]
engine.OPENAI_URL = base_url + '/v1/chat/completions'
engine.ANTHROPIC_URL = base_url + '/v1/messages'

revenue_schema = {'type': 'object', 'properties': {'ky': {'type': 'string'}}}
TOOLS = [
    {
        'fn': 'tra_doanh_thu',
        'server': 'naota',
        'name': 'tra_doanh_thu',
        'description': 'tra doanh thu',
        'schema': revenue_schema,
    }
]
tool_args_seen = []


async def revenue_tool(arguments):
    tool_args_seen.append(arguments)
    return 'Doanh thu tuần: 12 triệu'


ROUTE = {'tra_doanh_thu': {'call': revenue_tool}}
QUESTION = [{'role': 'user', 'content': 'tuần này bán sao rồi'}]


# ---- small builders for provider events ----


def chat_chunks(*deltas):
    return [{'id': 'c1', 'choices': [{'index': 0, 'delta': delta}]} for delta in deltas]


def usage_chunk(chunk_id, prompt_tokens, completion_tokens):
    counts = {'prompt_tokens': prompt_tokens, 'completion_tokens': completion_tokens}
    return {'id': chunk_id, 'choices': [], 'usage': counts}


def assistant_says(text):
    return {'choices': [{'message': {'role': 'assistant', 'content': text}}]}


def message_start(message_id, usage):
    return {'type': 'message_start', 'message': {'id': message_id, 'usage': usage}}


def block_start(index, block):
    return {'type': 'content_block_start', 'index': index, 'content_block': block}


def block_delta(index, delta):
    return {'type': 'content_block_delta', 'index': index, 'delta': delta}


def text_piece(index, text):
    return block_delta(index, {'type': 'text_delta', 'text': text})


def json_piece(index, partial):
    return block_delta(index, {'type': 'input_json_delta', 'partial_json': partial})


def block_stop(index):
    return {'type': 'content_block_stop', 'index': index}


def message_end(stop_reason, output_tokens):
    return {
        'type': 'message_delta',
        'delta': {'stop_reason': stop_reason},
        'usage': {'output_tokens': output_tokens},
    }


MESSAGE_STOP = {'type': 'message_stop'}
EMPTY_TEXT_BLOCK = {'type': 'text', 'text': ''}


# ---- reading what the engine produced ----


async def gather(stream):
    return [event async for event in stream]


def run_openai():
    return gather(engine.openai_chat_with_mcp('k', 'gpt-test', QUESTION, 'off', TOOLS, ROUTE))


def run_anthropic():
    stream = engine.anthropic_chat_with_mcp('sk-ant', 'claude-test', QUESTION, 'off', TOOLS, ROUTE)
    return gather(stream)


def of_type(events, kind):
    return [event for event in events if event['type'] == kind]


def delta_texts(events):
    return [event['content'] for event in of_type(events, 'delta')]


def last_assistant(request_body):
    return [m for m in request_body['messages'] if m.get('role') == 'assistant'][-1]


def stream_flags():
    return [body.get('stream') for body in Upstream.received]


def expect(*responders):
    Upstream.script[:] = list(responders)


async def chat_completions_cases():
    # Case 1: text in pieces, a tool call rebuilt from two fragments, then the final answer.
    first_fragment = {
        'index': 0,
        'id': 't1',
        'type': 'function',
        'function': {'name': 'tra_doanh_thu', 'arguments': '{"ky":'},
    }
    second_fragment = {'index': 0, 'function': {'arguments': '"tuan"}'}}
    expect(
        streams(
            chat_chunks(
                {'role': 'assistant', 'content': 'Để em '},
                {'content': 'xem.'},
                {'tool_calls': [first_fragment]},
                {'tool_calls': [second_fragment]},
            )
            + [usage_chunk('c1', 100, 9)]
        ),
        streams(
            chat_chunks(
                {'content': 'Doanh thu '}, {'content': 'tuần này '}, {'content': '12 triệu.'}
            )
            + [usage_chunk('c2', 140, 6)]
        ),
    )
    Upstream.received.clear()
    tool_args_seen.clear()
    events = await run_openai()
    pieces = delta_texts(events)
    check(
        'chữ xem trước hiện dần, hai vòng cách nhau một dòng trống',
        pieces == ['Để em ', 'xem.', '\n\n', 'Doanh thu ', 'tuần này ', '12 triệu.'],
        pieces,
    )
    check('tool nhận tham số ghép từ hai mảnh', tool_args_seen == [{'ky': 'tuan'}], tool_args_seen)
    called = [event.get('name') for event in of_type(events, 'tool_call')]
    check('sự kiện tool_call vẫn được báo', called == ['tra_doanh_thu'])
    finals = of_type(events, 'text')
    check(
        'câu trả lời cuối là một sự kiện text có cờ streamed',
        len(finals) == 1
        and finals[0]['content'] == 'Doanh thu tuần này 12 triệu.'
        and finals[0].get('streamed') is True,
        finals,
    )
    usage = of_type(events, 'usage')
    check(
        'token của hai vòng được cộng lại',
        usage and usage[-1]['input'] == 240 and usage[-1]['output'] == 15,
        usage,
    )
    wants_usage = {'include_usage': True}
    check(
        'vòng nào cũng xin stream kèm usage',
        len(Upstream.received) == 2
        and all(
            body.get('stream') is True and body.get('stream_options') == wants_usage
            for body in Upstream.received
        ),
    )
    replayed = last_assistant(Upstream.received[1])
    replayed_call = replayed['tool_calls'][0]
    check(
        'vòng hai gửi lại đúng id, tên và tham số của lệnh gọi tool',
        replayed_call['id'] == 't1'
        and replayed_call['function']['name'] == 'tra_doanh_thu'
        and json.loads(replayed_call['function']['arguments']) == {'ky': 'tuan'},
        replayed,
    )
    check(
        'kết quả tool gắn đúng tool_call_id',
        any(
            m.get('role') == 'tool' and m.get('tool_call_id') == 't1'
            for m in Upstream.received[1]['messages']
        ),
    )

    # Case 2: Gemini style, no index on the tool call, and extra_content must survive.
    signature = {'google': {'thought_signature': 'sig'}}
    gemini_call = {
        'id': 'g1',
        'type': 'function',
        'function': {'name': 'tra_doanh_thu', 'arguments': '{}'},
        'extra_content': signature,
    }
    expect(
        streams(chat_chunks({'tool_calls': [gemini_call]})),
        streams(chat_chunks({'content': 'Xong.'})),
    )
    Upstream.received.clear()
    events = await run_openai()
    replayed = last_assistant(Upstream.received[1])
    check(
        'lệnh gọi tool thiếu index vẫn ghép được, extra_content còn nguyên',
        replayed['tool_calls'][0].get('extra_content') == signature
        and replayed['tool_calls'][0]['id'] == 'g1',
        replayed,
    )
    check(
        'vòng đầu không có chữ thì không thêm dòng trống',
        delta_texts(events) == ['Xong.'],
        delta_texts(events),
    )

    # Case 3: asked to stream, the provider answers with ordinary JSON anyway.
    plain_reply = assistant_says('Chào anh')
    plain_reply['usage'] = {'prompt_tokens': 5, 'completion_tokens': 2}
    expect(answers_json(200, plain_reply))
    events = await run_openai()
    finals = of_type(events, 'text')
    check(
        'JSON thường vẫn đọc được và không mang cờ streamed',
        len(finals) == 1
        and finals[0]['content'] == 'Chào anh'
        and not finals[0].get('streamed')
        and not delta_texts(events),
        events,
    )

    # Case 4: the stream carries an error object.
    expect(streams([{'error': {'message': 'Upstream overloaded', 'code': 502}}]))
    events = await run_openai()
    check(
        'lỗi trong luồng trở thành sự kiện error, không bị treo',
        of_type(events, 'error') and not of_type(events, 'text'),
        events,
    )

    # Case 5: the connection drops before any text, so the engine retries once.
    Upstream.drops_left = 1
    expect(streams(chat_chunks({'content': 'Ổn rồi.'})))
    Upstream.received.clear()
    events = await run_openai()
    finals = of_type(events, 'text')
    check(
        'mất kết nối trước chữ đầu: thử lại một lần rồi trả lời',
        [body.get('dropped') for body in Upstream.received] == [True, None]
        and finals
        and finals[0]['content'] == 'Ổn rồi.',
        Upstream.received,
    )

    # Case 6: the provider rejects streaming; fall back and remember it for next time.
    engine._KHONG_STREAM_VONG.clear()
    expect(
        answers_json(400, {'error': {'message': 'stream mode is not supported with tools'}}),
        answers_json(200, assistant_says('Không stream')),
        answers_json(200, assistant_says('Lượt sau')),
    )
    Upstream.received.clear()
    events = await run_openai()
    finals = of_type(events, 'text')
    check(
        'bị từ chối stream: vẫn có câu trả lời, lần gửi lại không stream',
        finals and finals[0]['content'] == 'Không stream' and stream_flags() == [True, False],
        stream_flags(),
    )
    events = await run_openai()
    check(
        'lượt kế tiếp với provider đó không stream ngay từ đầu',
        stream_flags() == [True, False, False]
        and of_type(events, 'text')[0]['content'] == 'Lượt sau',
    )
    engine._KHONG_STREAM_VONG.clear()

    # Case 7: the environment switch turns streaming off entirely.
    os.environ['NAOTA_API_STREAM_TOOLS'] = '0'
    expect(answers_json(200, assistant_says('Tắt')))
    Upstream.received.clear()
    events = await run_openai()
    check(
        'NAOTA_API_STREAM_TOOLS=0 quay về gọi không stream',
        Upstream.received[0].get('stream') is False and not delta_texts(events),
    )
    os.environ.pop('NAOTA_API_STREAM_TOOLS')


async def anthropic_cases():
    # Case 8: text, then a tool_use whose input arrives as JSON fragments, then a thinking turn.
    tool_block = {'type': 'tool_use', 'id': 'tu1', 'name': 'tra_doanh_thu', 'input': {}}
    thinking_block = {'type': 'thinking', 'thinking': '', 'signature': ''}
    first_round = [
        message_start(
            'm1', {'input_tokens': 50, 'cache_read_input_tokens': 10, 'output_tokens': 1}
        ),
        block_start(0, EMPTY_TEXT_BLOCK),
        text_piece(0, 'Để em '),
        text_piece(0, 'tra.'),
        block_stop(0),
        block_start(1, tool_block),
        json_piece(1, '{"ky"'),
        json_piece(1, ':"thang"}'),
        block_stop(1),
        message_end('tool_use', 20),
        MESSAGE_STOP,
    ]
    second_round = [
        message_start('m2', {'input_tokens': 80, 'output_tokens': 1}),
        block_start(0, thinking_block),
        block_delta(0, {'type': 'thinking_delta', 'thinking': 'nghĩ'}),
        block_delta(0, {'type': 'signature_delta', 'signature': 'SIG'}),
        block_start(1, EMPTY_TEXT_BLOCK),
        text_piece(1, 'Tháng này '),
        text_piece(1, '12 triệu.'),
        message_end('end_turn', 9),
        MESSAGE_STOP,
    ]
    expect(streams(first_round, anthropic=True), streams(second_round, anthropic=True))
    Upstream.received.clear()
    tool_args_seen.clear()
    events = await run_anthropic()
    pieces = delta_texts(events)
    check(
        'Anthropic: chữ hiện dần, hai vòng cách nhau một dòng trống',
        pieces == ['Để em ', 'tra.', '\n\n', 'Tháng này ', '12 triệu.'],
        pieces,
    )
    check(
        'Anthropic: tool nhận tham số ghép từ input_json_delta',
        tool_args_seen == [{'ky': 'thang'}],
        tool_args_seen,
    )
    finals = of_type(events, 'text')
    check(
        'Anthropic: câu trả lời cuối có cờ streamed',
        len(finals) == 1
        and finals[0]['content'] == 'Tháng này 12 triệu.'
        and finals[0].get('streamed') is True,
        finals,
    )
    usage = of_type(events, 'usage')
    check(
        'Anthropic: token gồm cả cache và cả hai vòng',
        usage and usage[-1]['input'] == 140 and usage[-1]['output'] == 29,
        usage,
    )
    check(
        'Anthropic: vòng nào cũng xin stream',
        len(Upstream.received) == 2
        and all(body.get('stream') is True for body in Upstream.received),
    )
    blocks = last_assistant(Upstream.received[1])['content']
    check(
        'Anthropic: vòng hai gửi lại đủ khối, input của tool_use là dict, không lộ khoá nội bộ',
        [block['type'] for block in blocks] == ['text', 'tool_use']
        and blocks[1]['input'] == {'ky': 'thang'}
        and '_json' not in blocks[1]
        and blocks[0]['text'] == 'Để em tra.',
        blocks,
    )

    # An overloaded error in the middle of an Anthropic stream.
    overloaded = {'type': 'error', 'error': {'type': 'overloaded_error', 'message': 'Overloaded'}}
    expect(streams([message_start('m3', {}), overloaded], anthropic=True))
    events = await run_anthropic()
    check(
        'Anthropic: lỗi trong luồng trở thành error',
        of_type(events, 'error') and not of_type(events, 'text'),
        events,
    )


async def run_cases():
    await chat_completions_cases()
    await anthropic_cases()


asyncio.run(run_cases())


# Case 9: a tool name repeated in full by a later chunk is not appended twice.
def tool_chunk(fragment):
    return {'choices': [{'index': 0, 'delta': {'tool_calls': [fragment]}}]}


merger = engine._GomCC()
merger.them(tool_chunk({'index': 0, 'id': 'a', 'function': {'name': 'tra', 'arguments': ''}}))
merger.them(tool_chunk({'index': 0, 'function': {'name': 'tra', 'arguments': '{}'}}))
merged = merger.ket()['choices'][0]['message']
check(
    'tên lệnh gửi lặp nguyên văn không bị ghép đôi',
    merged['tool_calls'][0]['function']['name'] == 'tra',
    merged,
)
check('không có chữ nào thì content là None, giống bản không stream', merged['content'] is None)

# Case 10: the round that forces a tool call does not stream a preview.
engine_src = (ROOT / 'server' / 'engine.py').read_text(encoding='utf-8')
loop_start = engine_src.find('async def _cc_tool_loop(')
loop_body = engine_src[loop_start : engine_src.find('def _max_tool_rounds()')]
check(
    'vòng ép gọi tool không stream',
    'stream_round = stream_vong_bat(label) and not state.pending' in loop_body,
)

# Case 11: the dashboard relays delta and skips a text it already showed.
main_src = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
delta_at = main_src.find('elif kind == "delta":', main_src.find('async def _api_attempts('))
handler_snippet = main_src[delta_at : delta_at + 1400]
delta_branch = handler_snippet.split('elif kind == "text"')[0]
check(
    'delta tới dashboard thành khung stream, không cộng vào final_text',
    delta_at > 0
    and '"type": "stream", "content": ev["content"], "tts": False' in delta_branch
    and 't.answer' not in delta_branch.split('\n', 3)[-1],
)
check('text đã stream rồi thì không gửi lại', 'if not ev.get("streamed"):' in handler_snippet)

server.shutdown()
if failures:
    raise SystemExit(f'\nFAIL - test_api_stream_vong: {len(failures)} lỗi')
print('\nOK - test_api_stream_vong: tất cả pass')
