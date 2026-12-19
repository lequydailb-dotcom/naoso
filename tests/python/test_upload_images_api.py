"""A picture the owner drops or pastes into dashboard chat must reach an API engine.

    python tests/run.py upload_images_api        (NO network)

Bug report: on an API key engine (OpenRouter, Gemini API, Anthropic API and so on) a pasted
screenshot was never seen. Uploads land in STATE_DIR/.staging, outside the brain, and the only
eyes those engines had were `naota_describe_image`, which needs the ChatGPT plan and refused any
path outside the brain. So the model asked the user to paste the text instead.

What this file holds in place:
  1. `vision_input.upload_image_paths` reads the dashboard upload block and keeps up to 4
     images that the check lets through.
  2. `attach_upload_images` splits the last user message into text plus image parts, and
     `drop_upload_images` reverses that, adding a note that the model cannot see images.
  3. `mcp_hub.owner_upload` opens the upload area only on the owner's own turn: never on a
     customer bot turn or a background job, never for a file outside the area.
  4. `image_gen.read_reference_image` leaves the brain only through `allow_outside`, and
     image_vision hands it the owner-only check.
  5. The dashboard API turn attaches the images and tries again without them on a refusal.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix='naota-upimg-')
os.environ.setdefault('NAOTA_STATE_DIR', _TMP)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import image_gen  # noqa: E402
import image_vision  # noqa: E402
import mcp_hub  # noqa: E402
import turn_context  # noqa: E402
import vision_input  # noqa: E402

fails = []


def check(name, cond, them=''):
    if cond:
        print('ok   ' + name)
        return
    fails.append(name)
    print('FAIL ' + name + (f'  [{them}]' if them else ''))


# A genuine 1x1 PNG. With Pillow present vision_input.load really opens it, so a fake header fails.
PNG = bytes.fromhex(
    '89504e470d0a1a0a0000000d4948445200000001000000010806000000'
    '1f15c4890000000d49444154789c6360f8cfc0f01f0005000201'
    'd1e0b4a10000000049454e44ae426082'
)
temp_root = Path(_TMP)
STAGE = Path(mcp_hub._vung_nhan_file())
STAGE.mkdir(parents=True, exist_ok=True)
SHOT = STAGE / 'anh-dan-1.png'
NOTE = STAGE / 'van-ban-dan-1.txt'
OUTSIDE = temp_root / 'ngoai.png'
VAULT = temp_root / 'brains' / 'B'
(VAULT / 'attachments').mkdir(parents=True, exist_ok=True)
for picture in (SHOT, OUTSIDE, VAULT / 'attachments' / 'a.png'):
    picture.write_bytes(PNG)
NOTE.write_text('chữ', encoding='utf-8')

HEAD = '[File đính kèm để ĐỌC (đường dẫn):\n'
TAIL = '\nMặc định: chỉ đọc file rồi trả lời, KHÔNG tự lưu đi đâu.]'


def block(*paths, typed='trong ảnh có gì?'):
    """A trimmed copy of the dashboard upload block (dashboard/app.js tinDocFile)."""
    listed = '\n'.join('- ' + str(p) for p in paths)
    return HEAD + listed + TAIL + '\n\n' + typed


def yes(path):
    return True


def no(path):
    return False


def explode(path):
    return 1 / 0


# --- 1. reading the upload block ---
mixed = block(SHOT, NOTE, OUTSIDE)
found = vision_input.upload_image_paths
check('images of the block, text files left out', found(mixed) == [str(SHOT), str(OUTSIDE)])
check('the check decides each path', found(mixed, lambda p: p == str(SHOT)) == [str(SHOT)])
check('a check that raises sends nothing', found(mixed, explode) == [])
check('no block, no image', found(f'xem {SHOT}') == [])
crowd = block(*(STAGE / f'a{n}.png' for n in range(6)))
check('at most MAX_IMAGES', len(found(crowd)) == vision_input.MAX_IMAGES)

# --- 2. attaching, then the retry with no images ---
convo = [
    {'role': 'system', 'content': 'S'},
    {'role': 'assistant', 'content': 'trước'},
    {'role': 'user', 'content': block(SHOT)},
]
attached, did_attach = vision_input.attach_upload_images(convo, yes)
parts = attached[-1]['content']
first_text = parts[0]['text'] if isinstance(parts, list) else ''
shape_ok = (
    isinstance(parts, list)
    and parts[0]['type'] == 'text'
    and parts[1]['type'] == 'image_url'
    and parts[1]['image_url']['url'].startswith('data:image/png;base64,')
)
check('attached: text then one image part', did_attach and shape_ok)
check(
    'the note tells the model to look, the path stays',
    vision_input.UPLOAD_IMAGE_NOTE in first_text and str(SHOT) in first_text,
)
check(
    "history and the caller's list untouched",
    attached[:2] == convo[:2] and isinstance(convo[-1]['content'], str),
)
check('Anthropic shape: image block first', vision_input.to_anthropic(parts)[0]['type'] == 'image')
refused, did_refuse = vision_input.attach_upload_images(convo, no)
check(
    'nothing allowed: the list comes back as it was',
    not did_refuse and refused[-1]['content'] == convo[-1]['content'],
)
check(
    "a last message that is not the user's is left alone",
    vision_input.attach_upload_images(convo[:2], yes)[1] is False,
)
stripped = vision_input.drop_upload_images(attached)
plain = stripped[-1]['content']
check(
    'retry: plain text again, no image',
    isinstance(plain, str) and not vision_input.has_images(stripped),
)
check(
    'retry: the note now says the images were removed',
    vision_input.UPLOAD_IMAGE_DROPPED in plain and vision_input.UPLOAD_IMAGE_NOTE not in plain,
)
for note in (vision_input.UPLOAD_IMAGE_NOTE, vision_input.UPLOAD_IMAGE_DROPPED):
    dashes = {chr(0x2014), chr(0x2013)}
    check('model-facing notes: no em or en dash', not dashes & set(note))

# --- 3. owner_upload opens only on the owner's own turn ---
check('no turn behind the call: closed', not mcp_hub.owner_upload(SHOT))


def with_turn(turn, fn):
    token = turn_context.bind(turn)
    try:
        return fn()
    finally:
        turn_context.reset(token)


def opens(turn, target):
    return bool(with_turn(turn, lambda: mcp_hub.owner_upload(target)))


owner = turn_context.make('dashboard', chat_id='s1', la_chu=True, session_id='s1')
bot = turn_context.make('zalo', sender_id='khach', chat_id='c1', la_chu=False)
background = turn_context.make('background')
check("owner's turn: their upload opens", opens(owner, SHOT))
check("owner's turn: a file outside the area stays closed", not opens(owner, OUTSIDE))
check(
    "owner's turn: '..' out of the area stays closed", not opens(owner, STAGE / '..' / 'ngoai.png')
)
check("customer bot's turn: closed", not opens(bot, SHOT))
check('background job: closed', not opens(background, SHOT))

# --- 4. the describe fallback leaves the brain only through allow_outside ---
vault = str(VAULT)


def readable(where, **door):
    return bool(image_gen.read_reference_image(where, vault, **door).get('ok'))


check('brain image reads as before', readable('attachments/a.png'))
check('upload refused with no door', not readable(str(SHOT)))
check('upload read through the door', readable(str(SHOT), allow_outside=yes))
check('a door that raises opens nothing', not readable(str(SHOT), allow_outside=explode))
check(
    "image_vision's door is the owner-only check",
    with_turn(owner, lambda: image_vision._owner_upload(SHOT))
    and not with_turn(bot, lambda: image_vision._owner_upload(SHOT)),
)
server = Path(SERVER)
vision_src = (server / 'image_vision.py').read_text(encoding='utf-8')
check(
    'describe_images reads through that door',
    'read_reference_image(wanted, vault_root, allow_outside=_owner_upload)' in vision_src,
)

# --- 5. the dashboard API turn; pinned in source because the turn needs a live socket ---
main_src = (server / 'main.py').read_text(encoding='utf-8')
pins = [
    (
        "the API turn attaches the owner's uploads",
        ['vision_input.attach_upload_images(messages, mcp_hub._own_upload)'],
    ),
    (
        'only for a provider that can carry images',
        ['if vision_input.supported(t.prov):\n        messages, with_images'],
    ),
    (
        'a refusal is retried once without the images',
        ['messages = vision_input.drop_upload_images(messages)'],
    ),
    (
        'not after a tool ran, not for quota or an outage',
        ['not tool_ran and not hit', 'aux_engine.COOLDOWN_QUOTA_S, aux_engine.COOLDOWN_DOWN_S)):'],
    ),
]
for label, needles in pins:
    check(label, all(n in main_src for n in needles))

if fails:
    print(f'\n{len(fails)} FAILED')
    sys.exit(1)
print('\nAll passed')
