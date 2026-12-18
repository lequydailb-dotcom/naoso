"""An image too big for the provider is shrunk and sent again to the same model, not dropped.

    python tests/run.py image_shrink_retry        (NO network)

The report: a provider that rejects a request for its SIZE (HTTP 413, "image too large", "payload exceeds 10 MB") can see
images; the photo was only too heavy. That error went down the same road as a model with no eyes: the owner's chat told
the model to say it cannot see images, and a customer bot paid a second brain to look and warned the owner that the bot's
model takes no images.

Pinned here:
  1. `is_size_error` tells a size rejection from a model that refuses images.
  2. `parse_payload_limit_bytes` reads the declared cap (the smaller of two sizes).
  3. `shrink_images` makes big photos materially smaller as JPEG, leaves small ones and the caller's list untouched, and
     says False when shrinking cannot help.
  4. The owner's API turn and both customer bot paths try one smaller copy before dropping or borrowing eyes.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import base64
import io
import os
import random
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-shrink-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import vision_input  # noqa: E402

fails = []


def check(name, cond, them=''):
    print(
        ('ok   ' if cond else 'FAIL ')
        + name
        + (('  [' + str(them) + ']') if them and not cond else '')
    )
    if not cond:
        fails.append(name)


# ============================================================
# 1. Size errors vs. a model with no eyes
# ============================================================
for err in (
    'Anthropic 413: request_too_large',
    'OpenRouter 413: Request Entity Too Large',
    'Gemini 400: Request payload size exceeds the limit: 20971520 bytes.',
    'Anthropic 400: messages.0.content.1.image.source.base64: image exceeds 5 MB maximum: 6291456 bytes > 5242880 bytes',
    'OpenAI 400: image_too_large',
    'Groq 413: Request too large for model',
):
    check(f'size error: {err[:40]}', vision_input.is_size_error(err))
for err in (
    'Groq 400: image input is not supported for this model',
    'OpenAI 400: Invalid content type. image_url is only supported by certain models.',
    'Anthropic 529: Overloaded',
    "OpenAI 400: This model's maximum context length is 128000 tokens",
    '',
):
    check(f'not a size error: {err[:40]}', not vision_input.is_size_error(err))

# ============================================================
# 2. The declared cap
# ============================================================
check(
    'smaller of two sizes is the cap',
    vision_input.parse_payload_limit_bytes('18.5 MB exceeds 10 MB') == 10 * 1024**2,
)
check(
    'bytes read', vision_input.parse_payload_limit_bytes('6291456 bytes > 5242880 bytes') == 5242880
)
check('no size, no cap', vision_input.parse_payload_limit_bytes('Request Entity Too Large') is None)
check('tiny numbers are not caps', vision_input.parse_payload_limit_bytes('max 5 bytes') is None)

# ============================================================
# 3. Shrinking
# ============================================================
try:
    from PIL import Image
except Exception:  # noqa: BLE001
    Image = None

if Image is None:
    print('skip shrink checks: Pillow not installed')
else:
    rnd = random.Random(7)
    big = Image.frombytes(
        'RGB', (1568, 1200), bytes(rnd.getrandbits(8) for _ in range(1568 * 1200 * 3))
    )
    buf = io.BytesIO()
    big.save(buf, 'PNG')
    big_b64 = base64.b64encode(buf.getvalue()).decode('ascii')
    small = io.BytesIO()
    Image.new('RGB', (8, 8), (200, 10, 10)).save(small, 'PNG')
    small_b64 = base64.b64encode(small.getvalue()).decode('ascii')
    parts = [
        {'type': 'text', 'text': 'xem ảnh'},
        {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + big_b64}},
        {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + small_b64}},
    ]
    msgs = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': parts}]
    out, ok = vision_input.shrink_images(msgs, 'Anthropic 413: request_too_large')
    new_big = out[-1]['content'][1]['image_url']['url'] if ok else ''
    check(
        'big photo shrunk', ok and len(new_big) < len(big_b64) * 0.5, (len(new_big), len(big_b64))
    )
    check('shrunk as JPEG', new_big.startswith('data:image/jpeg;base64,'))
    check(
        'small photo left as is',
        ok and out[-1]['content'][2]['image_url']['url'].endswith(small_b64),
    )
    check('text kept', ok and out[-1]['content'][0]['text'] == 'xem ảnh')
    check("caller's list untouched", msgs[-1]['content'][1]['image_url']['url'].endswith(big_b64))
    check(
        'still a picture Pillow opens',
        ok and Image.open(io.BytesIO(base64.b64decode(new_big.split(',', 1)[1]))).size[0] > 0,
    )
    cap = 600 * 1024
    out2, ok2 = vision_input.shrink_images(
        msgs, f'payload of {len(big_b64)} bytes exceeds {cap} bytes'
    )
    tot2 = sum(len(b) for *_, b in vision_input._image_parts(out2))
    check('a declared cap is met', ok2 and tot2 <= cap, tot2)
    huge_text = [{'role': 'system', 'content': 'x' * (2 * 1024 * 1024)}, msgs[-1]]
    check(
        'text alone over the cap: no shrink',
        vision_input.shrink_images(huge_text, 'exceeds 1 MB')[1] is False,
    )
    check(
        'only small photos: no shrink',
        vision_input.shrink_images([{'role': 'user', 'content': [parts[0], parts[2]]}], '413')[1]
        is False,
    )
    check(
        'no images: no shrink',
        vision_input.shrink_images([{'role': 'user', 'content': 'hi'}], '413')[1] is False,
    )

# ============================================================
# 4. Wiring (source pins: the turns need a live socket and a provider)
# ============================================================
src = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
check(
    'owner turn: smaller copy before dropping',
    src.index('vision_input.shrink_images(or_messages, _img_err)')
    < src.index('vision_input.drop_upload_images(or_messages)'),
)
check(
    'owner turn: only once, only for a size error',
    'if not _img_shrunk and vision_input.is_size_error(_img_err):' in src,
)
check(
    'owner turn: the shrunk retry still holds image errors',
    '_hold_img_errors = _img_turn and (_attempt == 1 or (_attempt == 2 and _img_shrunk))' in src,
)
check(
    'owner turn: the limit retry stays at two attempts',
    'if not _limit_hit or _attempt >= 2:' in src,
)
check(
    'both bot paths try smaller before borrowing eyes',
    src.count('smaller = _bot_shrunk_images(gui, co_anh, out, loi, prov, chat_id)') == 2,
)
check('bot: only for a size error', 'not vision_input.is_size_error(errors[0])' in src)

if fails:
    print(f'\n{len(fails)} FAILED')
    sys.exit(1)
print('\nAll passed')
