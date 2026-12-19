"""A customer's photo travels INSIDE the chat turn, and the bot's own model looks at it.

    python tests/run.py bot_anh_vao_chat      (no network: the streams are fakes)

The design: no second model describes the photo for the bot. The old design used ChatGPT for
that, so with no ChatGPT no brain had eyes, not even brains that read images natively. The photo
is saved in the bot's brain (media_gc sweeps it) and sent as image input with the turn to
whichever model runs the bot. Pinned here:
  1. vision_input: loading and shrinking, the neutral OpenAI shape, conversion to Anthropic,
     Responses and Claude Code blocks, and removal of the gateway's "[... đã tải về: <path>]"
     line (a bot must never repeat a server path to a stranger).
  2. engine: Anthropic and the ChatGPT plan get their own image format; the schedule gate still
     reads the text.
  3. main: the bot turn carries the image to providers that take one, the honest label to those
     that do not, retries with text alone when the model rejects images, and keeps history as
     plain text (no base64 resent on later turns).
  4. chatbot_runtime: a group photo sent without a tag is remembered for the same person's next
     message that calls the bot.
  5. Telegram: replying to a photo while tagging the bot brings that photo along.
"""

from _paths import SERVER  # noqa: E402  (also puts server/ on sys.path)
import asyncio
import base64
import contextlib
import io
import os
import struct
import sys
import tempfile
import zlib
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-anhchat-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

try:
    from PIL import Image  # noqa: E402
except Exception:  # noqa: BLE001  Naota does not depend on Pillow (CI and Docker run without it)
    Image = None

import engine  # noqa: E402
import vision_input  # noqa: E402

failed = []


def check(label, passed, detail=''):
    suffix = f'  [{str(detail)[:300]}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed.append(label)


def make_png(width, height, colour=(0, 128, 0)):
    """A genuine PNG built with the standard library, so the test runs with or without Pillow."""
    scanlines = b''.join(b'\x00' + bytes(colour) * width for _ in range(height))

    def chunk(kind, data):
        checksum = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', checksum)

    header = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    return (
        b'\x89PNG\r\n\x1a\n'
        + chunk(b'IHDR', header)
        + chunk(b'IDAT', zlib.compress(scanlines))
        + chunk(b'IEND', b'')
    )


BRAIN = Path(tempfile.mkdtemp(prefix='brain-anhchat-'))
CUSTOMER_DIR = BRAIN / 'inbox' / 'khach'
CUSTOMER_DIR.mkdir(parents=True)
SMALL_PHOTO = CUSTOMER_DIR / 'photo_2.png'
SMALL_PHOTO.write_bytes(make_png(400, 300))
LARGE_PHOTO = CUSTOMER_DIR / 'photo_1.png'
LARGE_PHOTO.write_bytes(make_png(3000, 2000))
FOREIGN_PHOTO = Path(tempfile.mkdtemp(prefix='outside-')) / 'secret.png'
FOREIGN_PHOTO.write_bytes(make_png(10, 10))
SMALL_RESOLVED = str(SMALL_PHOTO.resolve())
QUESTION = 'áo này còn size M không?'


def telegram_line(kind, path):
    return f'[Người dùng gửi {kind} qua Telegram, gateway đã tải về: {path}]'


# ---- 1. vision_input ----
small_mime, small_data = vision_input.load(SMALL_PHOTO)
check(
    'a small PNG is sent as it is',
    small_mime == 'image/png' and base64.b64decode(small_data) == SMALL_PHOTO.read_bytes(),
)
check(
    'a missing file or a non-image loads as None',
    vision_input.load(BRAIN / 'nope.jpg') is None and vision_input.load(BRAIN) is None,
)
if Image is not None:
    large_mime, large_data = vision_input.load(LARGE_PHOTO)
    shrunk = Image.open(io.BytesIO(base64.b64decode(large_data)))
    check(
        'with Pillow: a large photo is shrunk to 1568 px and sent as JPEG',
        large_mime == 'image/jpeg'
        and max(shrunk.size) == vision_input.MAX_SIDE
        and shrunk.mode == 'RGB',
        (large_mime, shrunk.size, shrunk.mode),
    )
# Without Pillow (CI, the Docker image): small files go unchanged, files over the cap are refused,
# and nothing crashes.
pillow_module = sys.modules.get('PIL')
sys.modules['PIL'] = None
try:
    plain_mime, plain_data = vision_input.load(LARGE_PHOTO)
    check(
        'without Pillow: a photo under the size cap is sent unchanged',
        plain_mime == 'image/png' and base64.b64decode(plain_data) == LARGE_PHOTO.read_bytes(),
    )
    OVERSIZED = CUSTOMER_DIR / 'huge.png'
    OVERSIZED.write_bytes(b'\x89PNG' + b'0' * (vision_input.MAX_RAW_BYTES + 10))
    check(
        'without Pillow: a photo over the size cap is refused (honest label), not sent',
        vision_input.load(OVERSIZED) is None,
    )
finally:
    if pillow_module is None:
        sys.modules.pop('PIL', None)
    else:
        sys.modules['PIL'] = pillow_module

parts = vision_input.user_parts(QUESTION, [SMALL_PHOTO, LARGE_PHOTO])
check(
    'user_parts: the text first, then one image_url part per photo',
    parts[0] == {'type': 'text', 'text': QUESTION}
    and len(parts) == 3
    and parts[1]['image_url']['url'].startswith('data:image/png;base64,'),
    parts and parts[0],
)
check(
    'user_parts with nothing loadable returns None (the caller keeps plain text)',
    vision_input.user_parts('x', [BRAIN / 'nope.jpg']) is None,
)


def kinds(blocks):
    return [block['type'] for block in blocks]


anthropic_blocks = vision_input.to_anthropic(parts)
check(
    'Anthropic: images become base64 image blocks, placed BEFORE the text',
    kinds(anthropic_blocks) == ['image', 'image', 'text']
    and anthropic_blocks[0]['source']['type'] == 'base64'
    and anthropic_blocks[0]['source']['media_type'].startswith('image/'),
    kinds(anthropic_blocks),
)
check('Anthropic: a plain string passes through', vision_input.to_anthropic('chào') == 'chào')
responses_items = vision_input.to_responses(parts, 'user')
check(
    'Responses (ChatGPT plan): input_text plus input_image items',
    kinds(responses_items) == ['input_text', 'input_image', 'input_image'],
    responses_items and kinds(responses_items),
)
conversation = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': parts}]
text_only, side_images = vision_input.split_last_images(conversation)
check(
    'split_last_images: plain text messages, with the images set aside',
    text_only[1]['content'] == QUESTION
    and len(side_images) == 2
    and side_images[0][0] == 'image/png',
)
check('content_text reads a list of parts', vision_input.content_text(parts) == QUESTION)
check(
    'Claude Code blocks: the images first, then the prompt text',
    kinds(vision_input.anthropic_blocks('prompt', side_images)) == ['image', 'image', 'text'],
)


def take_markers(text):
    return vision_input.take_image_markers(text, BRAIN)


remaining, taken = take_markers(telegram_line('ảnh', SMALL_PHOTO) + '\n@bot áo này còn không')
check(
    'the Telegram download line is REMOVED and the photo path returned',
    remaining == '@bot áo này còn không' and taken == [SMALL_RESOLVED],
    (remaining, taken),
)
remaining, taken = take_markers(telegram_line('file', LARGE_PHOTO))
check(
    'a logo sent as a FILE (png) counts as a photo too',
    taken == [str(LARGE_PHOTO.resolve())] and remaining == '',
)
pdf_line = telegram_line('file', BRAIN / 'bang-gia.pdf')
check(
    'a line for a non-image file stays in the text untouched',
    take_markers(pdf_line) == (pdf_line, []),
)
remaining, taken = take_markers(telegram_line('ảnh', FOREIGN_PHOTO))
check(
    "a photo OUTSIDE the bot's brain is never taken",
    taken == [] and str(FOREIGN_PHOTO) in remaining,
)
remaining, taken = take_markers(
    f'[The user sent a file on Slack, downloaded to: {SMALL_PHOTO}]\nhi'
)
check(
    'the English gateway line (Slack, WhatsApp) is understood too',
    taken == [SMALL_RESOLVED] and remaining == 'hi',
    (remaining, taken),
)
remaining, taken = take_markers(f'[Người dùng gửi một ảnh qua Zalo, đã tải về: {SMALL_PHOTO}]')
check('the Zalo Bot line is understood too', taken == [SMALL_RESOLVED])
SEEING_PROVIDERS = (
    'openai',
    'openrouter',
    'gemini',
    'groq',
    'ollama',
    'anthropic-api',
    'openai-oauth',
    'anthropic-cli',
    '',
)
check(
    'which brains take images',
    all(vision_input.supported(provider) for provider in SEEING_PROVIDERS)
    and not vision_input.supported('antigravity-cli')
    and not vision_input.supported('grok-cli'),
)

# ---- 2. engine ----
instructions, codex_items = engine._codex_input(
    [{'role': 'system', 'content': 'S'}, {'role': 'user', 'content': parts}]
)
check(
    'the ChatGPT plan request carries input_image items',
    instructions == 'S'
    and kinds(codex_items[0]['content']) == ['input_text', 'input_image', 'input_image'],
)
check(
    'the schedule gate still reads the text of a turn with a photo',
    engine._schedule_intent_text([{'role': 'user', 'content': parts}]) == QUESTION,
)
engine_source = (SERVER / 'engine.py').read_text(encoding='utf-8')
# Both Anthropic paths build their turns with _anthropic_conversation, the single place that
# converts images.
check(
    'both Anthropic paths (plain and tool loop) convert images',
    engine_source.count("vision_input.to_anthropic(m.get('content', ''))") == 1
    and engine_source.count('= _anthropic_conversation(messages') == 2,
)
claude_sdk_source = (SERVER / 'claude_sdk_engine.py').read_text(encoding='utf-8')
check(
    'the Claude Code engine sends a list prompt as ONE user message of content blocks',
    'isinstance(prompt, list)' in claude_sdk_source and "'content': blocks" in claude_sdk_source,
)

# ---- 3. main: the bot turn ----
import chatbot_runtime  # noqa: E402
import main  # noqa: E402

requests_sent = []
scripted_replies = []


def fake_api_stream(prov, key, model, messages, reasoning='off'):
    requests_sent.append({'prov': prov, 'messages': messages})
    reply = scripted_replies.pop(0) if scripted_replies else 'Dạ còn ạ'

    async def stream():
        if reply:
            yield {'type': 'text', 'content': reply}
        else:
            yield {'type': 'error', 'content': '400 image input not supported'}

    return stream()


main._api_stream = fake_api_stream
# No other brain is connected to look on the bot's behalf (borrowed eyes are covered in
# test_bot_mat_muon.py): this file pins the direct path and the honest label when nobody can look.
main._mat_muon_ung_vien = lambda prov, model: []


async def ignore_progress(_status):
    return None


def bot_turn(provider, images, text=QUESTION):
    requests_sent.clear()
    session = {}
    reply = asyncio.run(
        main._bot_tra_loi(
            text,
            sess=session,
            sysprompt='SYS',
            prov=provider,
            api_key='k',
            api_model='m',
            reasoning='off',
            progress=ignore_progress,
            runtime_trace=None,
            brain=None,
            chat_id='c1',
            images=images,
        )
    )
    return reply, session


def last_user_content(request_number=0):
    return requests_sent[request_number]['messages'][-1]['content']


reply, session = bot_turn('openai', [str(SMALL_PHOTO)])
sent = last_user_content()
check(
    'an OpenAI-family brain: the last user message carries the photo as image_url',
    isinstance(sent, list) and sent[1]['type'] == 'image_url' and reply.get('text') == 'Dạ còn ạ',
    sent if not isinstance(sent, list) else '',
)
remembered = session['bot'][0]['content']
check(
    'history keeps PLAIN text with a short note, never base64',
    isinstance(remembered, str)
    and 'base64' not in remembered
    and 'ảnh' in remembered
    and remembered.startswith('áo này'),
    remembered,
)
bot_turn('grok-cli', [str(SMALL_PHOTO)])
sent = last_user_content()
check(
    'a brain with no image channel (Grok Build), no other eyes connected: the honest label, no image',
    isinstance(sent, str) and sent.startswith(chatbot_runtime._KEM_ANH),
    sent,
)
scripted_replies[:] = ['', 'Dạ em chưa xem được ảnh ạ']
reply, _ = bot_turn('groq', [str(SMALL_PHOTO)])
retried = last_user_content(1) if len(requests_sent) > 1 else None
check(
    'a model that rejects images, no other eyes connected: one retry with text alone plus the honest label',
    len(requests_sent) == 2
    and isinstance(retried, str)
    and retried.startswith(chatbot_runtime._KEM_ANH)
    and reply.get('text') == 'Dạ em chưa xem được ảnh ạ',
    requests_sent,
)
bot_turn('openai', [])
check(
    'a turn without photos is sent exactly as before (a plain string)',
    isinstance(last_user_content(), str) and last_user_content() == QUESTION,
)
claude_prompt = main._claude_kem_anh(
    [{'role': 'user', 'content': vision_input.user_parts('hi', [str(SMALL_PHOTO)])}], 'PROMPT'
)
check(
    'Claude Code prompt: blocks with the photo when the turn has one',
    isinstance(claude_prompt, list)
    and claude_prompt[0]['type'] == 'image'
    and claude_prompt[-1] == {'type': 'text', 'text': 'PROMPT'},
)
check(
    'Claude Code prompt: a plain string when there is no photo',
    main._claude_kem_anh([{'role': 'user', 'content': 'hi'}], 'P') == 'P',
)
system_text, single_prompt = main._claude_sub_tach(
    [
        {'role': 'system', 'content': 'S'},
        {'role': 'user', 'content': vision_input.user_parts('hỏi', [str(SMALL_PHOTO)])},
    ]
)
check(
    'the one-prompt engines read only the text of a turn with a photo',
    system_text == 'S' and 'hỏi' in single_prompt and 'base64' not in single_prompt,
)

# ---- 4. chatbot_runtime: the turn's photos, and the photo sent just before the tag ----
chatbot_runtime._deps['brain_root'] = lambda brain: str(BRAIN)
BOT = {'id': 'bot9', 'brain': 'B'}


def photos_for_bot(text, meta):
    return asyncio.run(chatbot_runtime.anh_cho_bot(text, meta, BOT))


text_out, photos = photos_for_bot(telegram_line('ảnh', SMALL_PHOTO), {'chat_type': 'private'})
check(
    'a photo with no caption: the photo plus a neutral text, no server path',
    photos == [SMALL_RESOLVED] and text_out == chatbot_runtime.CHI_CO_ANH,
)
text_out, photos = photos_for_bot('xem giúp em', {'image_path': str(SMALL_PHOTO)})
check(
    'image_path (a file a gateway saved) is used',
    photos == [SMALL_RESOLVED] and text_out == 'xem giúp em',
)
_, photos = photos_for_bot('xem', {'image_path': str(FOREIGN_PHOTO)})
check("an image_path outside the bot's brain is ignored", photos == [])

GROUP = {'chat_type': 'group', 'chat_id': '-100', 'user_id': 'u1'}


def remember_untagged(meta, text):
    chatbot_runtime.nho_anh_khong_goi('bot9', meta, text, BRAIN)


def attach_pending(meta, text):
    return chatbot_runtime.gan_anh_cho('bot9', meta, text)


remember_untagged(GROUP, telegram_line('ảnh', SMALL_PHOTO))
someone_else = attach_pending(dict(GROUP, user_id='u2', mentioned=True), '@bot xem ảnh trên')
check("another person's tag does NOT get someone else's photo", '_anh_cho' not in someone_else)
same_person = attach_pending(dict(GROUP, mentioned=True), '@bot xem giúp ảnh trên')
_, photos = photos_for_bot('@bot xem giúp ảnh trên', same_person)
check(
    'the same person tags the bot right after: the bot sees that photo',
    photos == [SMALL_RESOLVED],
    (same_person, photos),
)
check(
    'the remembered photo is used only once',
    '_anh_cho' not in attach_pending(dict(GROUP, mentioned=True), '@bot còn ảnh đó không'),
)
remember_untagged(GROUP, telegram_line('ảnh', SMALL_PHOTO))
for pending in chatbot_runtime._ANH_CHO[('bot9', '-100', 'u1')]:
    pending['ts'] -= chatbot_runtime.ANH_CHO_GIAY + 1
check(
    'a photo older than the window is not attached',
    '_anh_cho' not in attach_pending(dict(GROUP, mentioned=True), '@bot ?'),
)
remember_untagged(
    dict(GROUP, co_anh=True, image_url='https://f1.zdn.vn/a.jpg', message_id='z1'), 'ảnh nè'
)
zalo_meta = attach_pending(dict(GROUP, mentioned=True), '@bot xem')
check(
    'Zalo: the remembered photo is its link, downloaded only once the bot is called',
    zalo_meta.get('_anh_cho_urls') == [{'url': 'https://f1.zdn.vn/a.jpg', 'msg': 'z1'}],
    zalo_meta,
)
runtime_source = (SERVER / 'chatbot_runtime.py').read_text(encoding='utf-8')
check(
    'both the silent precheck (untagged) and the answer path remember untagged group photos',
    runtime_source.count('_nho_neu_khong_goi(bot_id, cfg, meta, text)') == 2,
)

# ---- 5. Telegram: replying to a photo and tagging the bot ----
import telegram_bot  # noqa: E402

telegram = telegram_bot.TelegramBot.__new__(telegram_bot.TelegramBot)
telegram.bot_username, telegram.bot_id = 'hamyseego_bot', 42
PHOTO_SIZES = [{'file_id': 's', 'file_size': 10}, {'file_id': 'big', 'file_size': 999}]
SUPERGROUP = {'type': 'supergroup', 'id': -100}


def replied_photo(message):
    return telegram._anh_cua_tin_duoc_tra_loi(message)


found = replied_photo(
    {
        'chat': SUPERGROUP,
        'text': '@hamyseego_bot xem giúp ảnh này',
        'reply_to_message': {'message_id': 7, 'photo': PHOTO_SIZES},
    }
)
check(
    'a group: replying to a photo AND tagging the bot brings the photo',
    found and found['photo'] == PHOTO_SIZES and found['message_id'] == 7,
    found,
)
check(
    'a group: replying to a photo WITHOUT calling the bot downloads nothing',
    replied_photo(
        {
            'chat': SUPERGROUP,
            'text': 'đẹp quá',
            'reply_to_message': {'message_id': 7, 'photo': PHOTO_SIZES},
        }
    )
    is None,
)
found = replied_photo(
    {
        'chat': {'type': 'private', 'id': 5},
        'text': 'cái này giá bao nhiêu',
        'reply_to_message': {
            'message_id': 8,
            'document': {'file_id': 'd', 'mime_type': 'image/png'},
        },
    }
)
check(
    'a private chat: replying to an image sent as a file brings it',
    found and found['document']['file_id'] == 'd',
)
check(
    'a reply to a PDF is not treated as a photo',
    replied_photo(
        {
            'chat': {'type': 'private'},
            'text': 'x',
            'reply_to_message': {'document': {'file_id': 'p', 'mime_type': 'application/pdf'}},
        }
    )
    is None,
)

for source_file in (Path(__file__), SERVER / 'vision_input.py'):
    check(
        f'no em dash in {source_file.name}',
        chr(0x2014) not in source_file.read_text(encoding='utf-8'),
    )

print()
if failed:
    print(f'{len(failed)} FAILED: ' + ', '.join(failed))
    sys.exit(1)
print('All bot_anh_vao_chat tests passed.')
