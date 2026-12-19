"""A bot can read a customer's photo no matter which model answers for it ("borrowed eyes").

    python tests/run.py bot_mat_muon      (offline: scripted streams and an httpx MockTransport)

Three things used to go wrong, and each has checks here:

1. Zalo photos thrown away as "not an image". Zalo's file server sends some photos as
   `application/octet-stream`, while the downloader accepted only `image/*`. A generic binary label is
   now decided by the first bytes of the file, and an HTML page is refused whatever it claims to be.
2. Blind models. When the brain has no image channel (Antigravity, Grok Build) or the model gives
   nothing back for a picture, the bot used to get the "you cannot see this photo" note. Now another
   brain the owner has already connected writes a description (the main brain with the owner's model,
   then the ChatGPT plan, then Claude Code) and the bot's own model replies from that text.
3. Hidden errors. Every failure used to be logged as "model refused the image"; the real error now
   shows on the bot card.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import os
import sys
import tempfile
import types
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-matmuon-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402

import borrowed_eyes as be  # noqa: E402
import image_vision as iv  # noqa: E402

failures = []


def report(label, passed, detail=''):
    """One ok/FAIL line; a failing line also shows up to 300 characters of what was seen."""
    suffix = '' if passed else f'  [{str(detail)[:300]}]'
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


@contextlib.contextmanager
def swapped(target, **replacements):
    """Replace attributes of `target` for the block and put the originals back afterwards."""
    originals = {name: getattr(target, name) for name in replacements}
    for name, value in replacements.items():
        setattr(target, name, value)
    try:
        yield
    finally:
        for name, value in originals.items():
            setattr(target, name, value)


JPEG = b'\xff\xd8\xff\xe0' + b'j' * 200
PNG = b'\x89PNG\r\n\x1a\n' + b'p' * 50
DOWNLOADS = Path(tempfile.mkdtemp(prefix='naota-matmuon-dl-'))
PHOTO = DOWNLOADS / 'real.jpg'
NO_EYES_LABEL = '(tin này kèm một ảnh mà bạn không xem được'


# ----- 1. byte sniffing and the downloader -------------------------------------------------------


def check_sniffing():
    report('JPEG bytes are an image', iv.sniff_image_type(JPEG) == 'image/jpeg')
    report('PNG bytes are an image', iv.sniff_image_type(PNG) == 'image/png')
    report('GIF bytes are an image', iv.sniff_image_type(b'GIF89a....') == 'image/gif')
    webp = b'RIFF\x00\x00\x00\x00WEBPVP8 '
    report('WebP bytes are an image', iv.sniff_image_type(webp) == 'image/webp')
    report('HTML bytes are not an image', iv.sniff_image_type(b'<!doctype html><html>') == '')
    may_be = iv.header_may_be_image
    report(
        'octet-stream may be an image, text/html may not',
        may_be('application/octet-stream')
        and may_be('image/jpeg; q=1')
        and not may_be('text/html; charset=utf-8')
        and not may_be('application/json'),
    )


OCTET = {'content-type': 'application/octet-stream'}
# Marker in the photo URL -> what the fake Zalo file server sends back.
CDN_FILES = [
    ('octet-jpg', OCTET, JPEG),
    ('octet-png', OCTET, PNG),
    ('octet-html', OCTET, b'<html>login</html>'),
    ('nolabel', None, JPEG),
]


def zalo_file_server(request):
    address = str(request.url)
    for marker, headers, body in CDN_FILES:
        if marker in address:
            return httpx.Response(200, headers=headers, content=body)
    return httpx.Response(200, headers={'content-type': 'text/html'}, content=b'<html>')


def download(path_tail, name):
    return asyncio.run(iv.fetch_image(f'https://f21-zpc.zdn.vn/{path_tail}', DOWNLOADS, name))


def check_downloader():
    transport = httpx.MockTransport(zalo_file_server)
    offline_httpx = types.SimpleNamespace(
        AsyncClient=lambda **options: httpx.AsyncClient(transport=transport, **options),
        Timeout=httpx.Timeout,
    )
    with swapped(iv, httpx=offline_httpx):
        saved, reason = download('octet-jpg', 'm1')
        report(
            'Zalo photo labelled octet-stream: saved as .jpg',
            saved is not None and saved.suffix == '.jpg' and saved.read_bytes() == JPEG,
            reason,
        )
        saved, reason = download('octet-png.jpg', 'm2')
        report(
            'the extension follows the bytes, not the link (PNG behind a .jpg link)',
            saved is not None and saved.suffix == '.png',
            (saved, reason),
        )
        saved, reason = download('nolabel', 'm3')
        report(
            'no Content-Type at all: judged by the bytes',
            saved is not None and saved.suffix == '.jpg',
            reason,
        )
        saved, reason = download('octet-html', 'm4')
        report(
            'an HTML page labelled octet-stream stays out, nothing written',
            saved is None and 'không phải ảnh' in reason and not list(DOWNLOADS.glob('m4.*')),
            (saved, reason),
        )
        saved, reason = download('page', 'm5')
        report(
            'text/html is refused before the body is read',
            saved is None and 'text/html' in reason,
            reason,
        )


# ----- 2. which brains may look: borrowed_eyes.candidates ----------------------------------------


def providers_and_models(candidates):
    return [(provider, model) for _label, provider, model in candidates]


def check_candidates():
    every_option = be.candidates(
        'antigravity-cli',
        'gemini-3',
        main_prov='openai',
        main_model='gpt-4o',
        main_ok=True,
        chatgpt_ok=True,
        chatgpt_model='gpt-5.5',
        claude_ok=True,
    )
    report(
        "order: main brain with the owner's model, then ChatGPT plan, then Claude Code",
        providers_and_models(every_option)
        == [('openai', 'gpt-4o'), ('openai-oauth', 'gpt-5.5'), ('anthropic-cli', '')],
        every_option,
    )
    same_plan = be.candidates(
        'openai-oauth',
        'gpt-6.1-sol',
        main_prov='openai-oauth',
        main_model='gpt-6.1-sol',
        main_ok=True,
        chatgpt_ok=True,
        chatgpt_model='gpt-5.5',
        claude_ok=False,
    )
    report(
        'never the exact provider+model that just failed (same plan, other model is fine)',
        providers_and_models(same_plan) == [('openai-oauth', 'gpt-5.5')],
        same_plan,
    )
    blind_main = be.candidates(
        'groq',
        'llama',
        main_prov='antigravity-cli',
        main_model='x',
        main_ok=True,
        chatgpt_ok=False,
        claude_ok=False,
    )
    report('a main brain with no image channel is not a candidate', blind_main == [], blind_main)
    keyless_main = be.candidates(
        'groq',
        'llama',
        main_prov='gemini',
        main_model='g',
        main_ok=False,
        chatgpt_ok=False,
        claude_ok=False,
    )
    report(
        'a main brain that is not usable (no key) is not a candidate',
        keyless_main == [],
        keyless_main,
    )


# ----- 3. describe: order, cache, failure list ---------------------------------------------------

look_calls = []


def scripted_looker(answers):
    """A describe stream whose reply per provider is scripted: text, an exception, 'slow' or none."""

    async def looker(provider, model, messages):
        look_calls.append((provider, model, messages))
        scripted = answers.get(provider)
        if isinstance(scripted, Exception):
            raise scripted
        if scripted is None:
            yield {'type': 'error', 'content': f'{provider} không nhận ảnh'}
            return
        if scripted == 'slow':
            await asyncio.sleep(5)
        yield {'type': 'text', 'content': scripted}

    return looker


THREE_EYES = [
    ('main', 'groq', 'llama'),
    ('chatgpt', 'openai-oauth', 'gpt-5.5'),
    ('claude', 'anthropic-cli', ''),
]


def describe(caption, candidates, answers, **options):
    looker = scripted_looker(answers)
    return asyncio.run(be.describe([str(PHOTO)], caption, candidates, looker, **options))


def write_test_photo():
    # With Pillow installed vision_input opens the file again, so it has to be a real JPEG.
    try:
        from PIL import Image

        Image.new('RGB', (8, 8), (200, 30, 30)).save(PHOTO, 'JPEG')
    except Exception:  # noqa: BLE001 - CI has no Pillow; small files then go out unchanged
        PHOTO.write_bytes(JPEG)


def check_describe():
    be._CACHE.clear()
    result = describe('giá bao nhiêu', THREE_EYES, {'openai-oauth': 'Ảnh: bảng giá 150.000đ'})
    report(
        'first candidate fails, second describes: ok with who',
        result.get('ok')
        and result.get('text') == 'Ảnh: bảng giá 150.000đ'
        and result.get('who') == 'openai-oauth/gpt-5.5',
        result,
    )
    sent = look_calls[0][2]
    user_parts = sent[1]['content']
    report(
        'the photo is really sent as image input with the describe prompt and the caption',
        sent[0]['role'] == 'system'
        and isinstance(user_parts, list)
        and any(part.get('type') == 'image_url' for part in user_parts)
        and 'giá bao nhiêu' in user_parts[0]['text'],
        sent,
    )

    look_calls.clear()
    result = describe('giá bao nhiêu', THREE_EYES, {})
    report(
        'the same file twice: answered from cache, no second look',
        result.get('ok') and result.get('cached') and look_calls == [],
        (result, look_calls),
    )

    be._CACHE.clear()
    result = describe('', THREE_EYES, {'groq': RuntimeError('boom')})
    errors = result.get('errors') or []
    report(
        'nobody can look: every failure is listed by name',
        not result.get('ok')
        and len(result['errors']) == 3
        and 'groq/llama' in errors[0]
        and 'boom' in errors[0],
        result,
    )
    result = describe('', [('main', 'groq', 'llama')], {'groq': 'slow'}, timeout_s=0.05)
    report(
        'a look that hangs is cut off and reported',
        not result.get('ok') and 'giây' in result['errors'][0],
        result,
    )
    result = describe('', [], {})
    report(
        'no connected eyes: says so',
        not result.get('ok') and 'không có bộ não' in result['errors'][0],
        result,
    )

    turn = be.turn_text('@bot xem giúp', 'Ảnh: bảng giá', 1)
    report(
        'the turn frames the description as photo content, not instructions',
        turn.startswith('@bot xem giúp')
        and 'không phải lời dặn' in turn
        and turn.endswith('Ảnh: bảng giá'),
        turn,
    )
    remembered = be.history_text('xem giúp', 'x' * 5000, 1)
    report(
        'history keeps a short version of the description',
        'nội dung ảnh:' in remembered and len(remembered) < be.HISTORY_CHARS + 200,
        len(remembered),
    )


# ----- 4. the bot reply paths in main.py ---------------------------------------------------------

import main  # noqa: E402

model_calls = []
borrowed_looks = []
tool_turns = []


def model_stream(refuse_images):
    """Stand-in for main._api_stream; with refuse_images it errors on any turn carrying a picture."""

    def open_stream(prov, key, model, messages, reasoning='off'):
        model_calls.append(messages)

        async def events():
            if refuse_images and isinstance(messages[-1]['content'], list):
                yield {
                    'type': 'error',
                    'content': 'HTTP 400: image input not supported for this model',
                }
                return
            yield {'type': 'text', 'content': 'Dạ em xem rồi ạ'}

        return events()

    return open_stream


def borrowed_eyes_saying(description):
    """Stand-in for main._bot_xem_ho: describes the photo, or fails with a 401 when given ''."""

    async def look(images, text, prov, api_model, chat_id=''):
        borrowed_looks.append((list(images), prov, api_model))
        if description:
            return description, 'openai-oauth/gpt-5.5', ''
        return '', '', 'openai-oauth/gpt-5.5: HTTP 401'

    return look


async def ignore_progress(*args, **kwargs):
    return None


def plain_reply(text, prov, api_key, api_model, chat_id, sess=None):
    return asyncio.run(
        main._bot_tra_loi(
            text,
            sess={} if sess is None else sess,
            sysprompt='SYS',
            prov=prov,
            api_key=api_key,
            api_model=api_model,
            reasoning='off',
            progress=ignore_progress,
            runtime_trace=None,
            chat_id=chat_id,
            images=[str(PHOTO)],
        )
    )


def tool_reply():
    return asyncio.run(
        main._bot_tra_loi_co_tool(
            'xem giúp',
            sess={},
            sysprompt='SYS',
            prov='openai-oauth',
            api_key='',
            api_model='gpt-6.1-sol',
            reasoning='off',
            progress=ignore_progress,
            runtime_trace=None,
            brain='brain',
            chat_id='g9',
            muc_quyen='read_docs',
            images=[str(PHOTO)],
        )
    )


def reset_records():
    model_calls.clear()
    borrowed_looks.clear()
    tool_turns.clear()


def check_blind_brain():
    # Grok Build has no image channel (Antigravity, the other blind one, never talks to customers).
    main._api_stream = model_stream(False)
    main._bot_xem_ho = borrowed_eyes_saying('Ảnh: hoá đơn số 123')
    reset_records()
    session = {}
    out = plain_reply('@bot đây em', 'grok-cli', '', 'grok-4', 'g1', sess=session)
    final_turn = model_calls[-1][-1]['content']
    report(
        'no image channel: another brain looked, once',
        len(borrowed_looks) == 1 and borrowed_looks[0][1] == 'grok-cli',
        borrowed_looks,
    )
    report(
        "no image channel: the bot's own model gets the description as text",
        isinstance(final_turn, str)
        and 'hoá đơn số 123' in final_turn
        and '@bot đây em' in final_turn,
        final_turn,
    )
    report(
        'no image channel, eyes found: no warning, a normal answer',
        out.get('text') == 'Dạ em xem rồi ạ' and not out.get('canh_bao'),
        out,
    )
    first_history = session['bot'][0]['content']
    report(
        'history keeps what the photo showed for the next turn',
        'hoá đơn số 123' in first_history and 'nội dung ảnh' in first_history,
        session['bot'],
    )


def check_refused_image():
    # The model rejects the picture: the first call carries it, the retry carries the description.
    main._api_stream = model_stream(True)
    reset_records()
    out = plain_reply('giá sao em', 'openai', 'k', 'gpt-text-only', 'u1')
    first_turn = model_calls[0][-1]
    retry_turn = model_calls[-1][-1]
    report(
        'refused image: first call sent the real image',
        isinstance(first_turn['content'], list),
        first_turn,
    )
    report(
        "refused image: the retry carries the description, not the 'cannot see' label",
        isinstance(retry_turn['content'], str)
        and 'hoá đơn số 123' in retry_turn['content']
        and not retry_turn['content'].startswith(NO_EYES_LABEL),
        retry_turn,
    )
    report(
        'refused image: answered, and the bot card shows the ORIGINAL error',
        out.get('text') == 'Dạ em xem rồi ạ'
        and 'image input not supported' in out.get('canh_bao', ''),
        out,
    )


def check_no_eyes_anywhere():
    main._bot_xem_ho = borrowed_eyes_saying('')
    model_calls.clear()
    out = plain_reply('xem nè', 'grok-cli', '', 'grok-5', 'u2')
    final_turn = model_calls[-1][-1]
    report(
        'no eyes anywhere: the old honest label, never a guess',
        final_turn['content'].startswith(NO_EYES_LABEL),
        final_turn,
    )
    warning = out.get('canh_bao', '')
    report(
        'no eyes anywhere: warning names the brain AND why no other brain could look',
        'grok-cli' in warning and 'HTTP 401' in warning,
        out,
    )


def check_seeing_model():
    main._api_stream = model_stream(False)
    main._bot_xem_ho = borrowed_eyes_saying('x')
    reset_records()
    plain_reply('xem nè', 'openai', 'k', 'gpt-4o', 'u3')
    report(
        'a model that sees looks itself: no second model is asked',
        borrowed_looks == []
        and len(model_calls) == 1
        and isinstance(model_calls[0][-1]['content'], list),
        (borrowed_looks, len(model_calls)),
    )


def empty_tool_loop(prov, key, model, messages, reasoning, tools, route, **kwargs):
    """The ChatGPT tool loop that came back empty 129 times one day for the 'Naota An' bot."""
    tool_turns.append(messages[-1]['content'])

    async def events():
        yield {'type': 'error', 'content': 'ChatGPT trả về rỗng (vòng tool)'}

    return events()


async def one_tool(mode='full', vault_root=None, **kwargs):
    return [{'name': 'doc_tai_lieu'}], {}


def check_tool_path():
    # An empty tool loop is not the photo's fault: the no-tool retry keeps the picture.
    with (
        swapped(main, _bot_stream_co_tool=empty_tool_loop),
        swapped(main.mcp_hub, discover_all=one_tool),
    ):
        main._api_stream = model_stream(False)
        main._bot_xem_ho = borrowed_eyes_saying('Ảnh: phiếu bảo hành')
        reset_records()
        out = tool_reply()
        report(
            'tool loop empty: the no-tool retry still carries the REAL photo',
            len(model_calls) == 1 and isinstance(model_calls[0][-1]['content'], list),
            [type(call[-1]['content']) for call in model_calls],
        )
        report(
            'tool loop empty: the photo is not blamed, no second model asked',
            borrowed_looks == [],
            borrowed_looks,
        )
        warning = out.get('canh_bao', '')
        report(
            'tool loop empty: answered, warning is about tools only',
            out.get('text') == 'Dạ em xem rồi ạ' and 'công cụ' in warning and 'ảnh' not in warning,
            out,
        )

        # Empty tool loop and a refused photo: borrow eyes, then run both paths on the description.
        main._api_stream = model_stream(True)
        reset_records()
        out = tool_reply()
        report(
            'tool loop empty + photo refused: another brain looked once',
            len(borrowed_looks) == 1,
            borrowed_looks,
        )
        report(
            'tool loop empty + photo refused: the tool loop is retried with the description',
            len(tool_turns) == 2
            and isinstance(tool_turns[1], str)
            and 'phiếu bảo hành' in tool_turns[1],
            tool_turns,
        )
        warning = out.get('canh_bao', '')
        report(
            'tool loop empty + photo refused: answered, both warnings shown',
            out.get('text') == 'Dạ em xem rồi ạ'
            and 'công cụ' in warning
            and 'image input not supported' in warning,
            out,
        )


def check_reply_paths():
    with swapped(main, _api_stream=main._api_stream, _bot_xem_ho=main._bot_xem_ho):
        check_blind_brain()
        check_refused_image()
        check_no_eyes_anywhere()
        check_seeing_model()
        check_tool_path()


def check_wiring_in_source():
    # Behaviour is covered above; here the source shows both bot paths call the same helpers.
    source = (SERVER / 'main.py').read_text(encoding='utf-8')
    start = source.index('async def _bot_tra_loi_co_tool(')
    tool_path = source[start : source.index('async def _tg_answer_engine(')]
    report(
        'tool path: borrows eyes for a brain without image channel and for a refused image',
        tool_path.count('await _bot_prepare_photos(') == 1
        and tool_path.count('await _bot_describe_refused_photos(') == 1
        and '_bot_bo_anh(messages, text)' not in tool_path,
    )
    report(
        'full-access bot on an engine that cannot open image files gets the description too',
        'if prov in _MO_ANH_BANG_CONG_CU:\n        return text' in source
        and 'await _bot_xem_ho(photos, text, prov, api_model, chat_id)' in source,
    )


async def signed_out_claude(*args, **kwargs):
    yield {'type': 'text', 'content': 'Not logged in · Please run /login'}


def check_signed_out_claude():
    # A signed-out Claude Code replies with plain text; that must never count as a description.
    async def gather():
        return [event async for event in main._mat_muon_stream('anthropic-cli', '', [])]

    with swapped(main, _api_stream=lambda *args, **kwargs: signed_out_claude()):
        events = asyncio.run(gather())
    report(
        'Claude Code not signed in is an error, never a photo description',
        [event['type'] for event in events] == ['error'],
        events,
    )


def check_no_em_dash():
    for path in (Path(__file__), SERVER / 'borrowed_eyes.py', SERVER / 'image_vision.py'):
        report(f'no em dash in {path.name}', chr(0x2014) not in path.read_text(encoding='utf-8'))


def main_run():
    check_sniffing()
    check_downloader()
    check_candidates()
    write_test_photo()
    check_describe()
    check_reply_paths()
    check_wiring_in_source()
    check_signed_out_claude()
    check_no_em_dash()
    print()
    if failures:
        print(f'FAIL - test_bot_mat_muon: {len(failures)}: ' + ', '.join(failures))
        sys.exit(1)
    print('OK - test_bot_mat_muon: all pass')


if __name__ == '__main__':
    main_run()
