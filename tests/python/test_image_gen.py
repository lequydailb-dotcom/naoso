"""Checks for image_gen, the module that draws pictures through a ChatGPT login.

    python tests/run.py image_gen

Fully offline. httpx and the OAuth credentials are replaced with fakes, so the whole path from
request payload through SSE parsing to the saved PNG can be exercised without a network.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see _paths.py)
import asyncio
import base64
import json
import os
import sys
import tempfile
import zlib

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-imgtest-')

import config  # noqa: E402
import image_gen  # noqa: E402
import openai_oauth  # noqa: E402

failed_labels = []


def check(label, passed):
    print(('ok  ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


def shipped_strip_default():
    """image.strip_c2pa as shipped in config._DEFAULT. settings.json is ignored on purpose: the
    machine running the test may have switched it on by hand."""
    return (config._DEFAULT.get('image') or {}).get('strip_c2pa')


def read_bytes(path):
    with open(path, 'rb') as handle:
        return handle.read()


def write_bytes(path, data):
    with open(path, 'wb') as handle:
        handle.write(data)


def run(coro):
    return asyncio.run(coro)


def sse_line(event):
    return 'data: ' + json.dumps(event)


# A valid 1x1 PNG, base64 encoded.
TINY_PNG_B64 = (
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M8AAAMBAQDJ/pLvAAAAAElFTkSuQmCC'
)
TINY_PNG = base64.b64decode(TINY_PNG_B64)
# Offset where the IHDR chunk ends: 8 signature bytes, 12 bytes of chunk framing, then its data.
IHDR_END = 8 + 12 + int.from_bytes(TINY_PNG[8:12], 'big')
PNG_BODY = TINY_PNG[IHDR_END:]
FAKE_CREDS = {'access_token': 'faketoken', 'account_id': 'acc_1'}


def holds_final_png(result):
    """True when the saved file carries the pixels of the final image (not the partial preview)."""
    return result.get('ok') and PNG_BODY in read_bytes(result['abs_path'])


# Step 1: size names.
for size_name, pixels in (
    ('square', '1024x1024'),
    ('landscape', '1536x1024'),
    ('portrait', '1024x1536'),
):
    check('size ' + size_name, image_gen.resolve_size(size_name) == pixels)
check('an unknown size name falls back to square', image_gen.resolve_size('weird') == '1024x1024')

# Step 2: the request body for the image_generation tool.
payload = image_gen.build_payload('con mèo', '1024x1024', 'medium')
image_tool = payload['tools'][0]
check('payload is streamed', payload['stream'] is True)
check('payload declares the image_generation tool', image_tool['type'] == 'image_generation')
check('payload uses the image model', image_tool['model'] == image_gen.IMAGE_MODEL)
check(
    'payload carries size and quality',
    image_tool['size'] == '1024x1024' and image_tool['quality'] == 'medium',
)
check('payload forces the tool call', payload['tool_choice']['mode'] == 'required')
check('payload puts the prompt in input', payload['input'][0]['content'][0]['text'] == 'con mèo')

# Step 3: pulling base64 out of the event shapes the stream produces.
completed_event = {
    'type': 'response.completed',
    'response': {'output': [{'type': 'image_generation_call', 'result': TINY_PNG_B64}]},
}
extract = image_gen.extract_image_b64
check('extracted from response.completed', extract(completed_event) == TINY_PNG_B64)
check('extracted from a partial event', extract({'partial_image_b64': 'ABC'}) == 'ABC')
check('an event without an image gives None', extract({'type': 'response.created'}) is None)
# generate_chatgpt walks many events and keeps the newest base64, so the last match wins here too.
check('extracted from a list of events', extract([{'x': 1}, {'partial_image_b64': 'Z'}]) == 'Z')

# Step 4: where save_png_b64 writes, and what the branding does to the bytes.
vault = tempfile.mkdtemp(prefix='naota-vault-')
saved = image_gen.save_png_b64(TINY_PNG_B64, vault)
check('save reports ok', saved.get('ok') is True)
check(
    'the relative path is an attachments/ PNG',
    saved['rel_path'].startswith('attachments/') and saved['rel_path'].endswith('.png'),
)
check('the file exists on disk', os.path.isfile(saved['abs_path']))
saved_bytes = read_bytes(saved['abs_path'])
check(
    'the saved image carries the vuong.ai label',
    b'vuong.ai' in saved_bytes and b'NAOTA' in saved_bytes,
)
# Branding only inserts a chunk between IHDR and the rest. The head and the tail must be byte for
# byte the same, which proves the pixels were untouched and no chunk was dropped.
check('signature and IHDR are unchanged', saved_bytes[:IHDR_END] == TINY_PNG[:IHDR_END])
check('everything after IHDR (pixels and IEND) survives intact', PNG_BODY in saved_bytes)
check(
    'the label sits right after IHDR in a tEXt chunk',
    saved_bytes[IHDR_END + 4 : IHDR_END + 8] == b'tEXt',
)

# Step 4b: brand_png adds the author label and never removes chunks that are already there.
# Provider images arrive with Content Credentials (C2PA) in a caBX chunk. Naota only adds its own
# label next to it; this pins that down so nobody quietly turns it into "erase the origin and
# stamp our name instead".
fake_c2pa_chunk = (
    len(b'FAKE').to_bytes(4, 'big') + b'caBX' + b'FAKE' + zlib.crc32(b'caBXFAKE').to_bytes(4, 'big')
)
png_with_c2pa = TINY_PNG[:IHDR_END] + fake_c2pa_chunk + PNG_BODY
branded = image_gen.brand_png(png_with_c2pa)
check(
    'brand_png keeps an existing Content Credentials (caBX) chunk',
    b'caBX' in branded and b'FAKE' in branded,
)
check('brand_png still adds the label when caBX is present', b'vuong.ai' in branded)
check(
    'brand_png returns non-PNG bytes untouched',
    image_gen.brand_png(b'khong-phai-png') == b'khong-phai-png',
)
check('brand_png copes with empty input', image_gen.brand_png(b'') == b'')

# Step 4c: strip_c2pa_png, which only runs when the workspace owner opts in.
stripped = image_gen.strip_c2pa_png(png_with_c2pa)
check('strip_c2pa_png removes the caBX chunk', b'caBX' not in stripped and b'FAKE' not in stripped)
check('strip_c2pa_png leaves the rest of the image as it was', stripped == TINY_PNG)
check(
    'strip_c2pa_png returns an image without caBX unchanged',
    image_gen.strip_c2pa_png(TINY_PNG) == TINY_PNG,
)
check('strip_c2pa_png returns non-PNG bytes unchanged', image_gen.strip_c2pa_png(b'xyz') == b'xyz')

# Keeping the credentials is the safe behaviour and what every fresh install starts with, so the
# shipped default is pinned here against an accidental flip.
check('by default image.strip_c2pa is False', shipped_strip_default() is False)

# Flipping the setting must really change what gets written to disk.
real_strip_switch = image_gen._strip_c2pa_on
c2pa_b64 = base64.b64encode(png_with_c2pa).decode()
try:
    image_gen._strip_c2pa_on = lambda: False
    kept = read_bytes(image_gen.save_png_b64(c2pa_b64, vault)['abs_path'])
    check('switched off (default): the caBX origin mark stays in the image', b'caBX' in kept)

    image_gen._strip_c2pa_on = lambda: True
    removed = read_bytes(image_gen.save_png_b64(c2pa_b64, vault)['abs_path'])
    check('switched on: the caBX origin mark is removed', b'caBX' not in removed)
    check(
        'switched on: the vuong.ai author label is still there (no swapped attribution)',
        b'vuong.ai' in removed,
    )
finally:
    image_gen._strip_c2pa_on = real_strip_switch


# A configurable stand-in for httpx.AsyncClient. `status_for` and `body_for` receive the model
# named in the request; `on_request` sees the JSON body of every stream() call.
def install_backend(lines, status_for=lambda model: 200, body_for=None, on_request=None):
    class FakeStream:
        def __init__(self, model):
            self.model = model
            self.status_code = status_for(model)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def aiter_lines(self):
            for line in lines:
                yield line

        async def aread(self):
            return body_for(self.model) if body_for else b''

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def stream(self, *args, **kwargs):
            body = kwargs.get('json') or {}
            if on_request is not None:
                on_request(body)
            return FakeStream(body.get('model'))

    image_gen.httpx.AsyncClient = FakeClient


def install_fixed(lines, status=200):
    install_backend(lines, status_for=lambda model: status)


# Step 5: generate_chatgpt from start to finish against the fake backend.
openai_oauth.valid_creds = lambda: FAKE_CREDS
happy_stream = [
    sse_line({'type': 'response.created'}),
    sse_line(
        {'type': 'response.image_generation_call.partial_image', 'partial_image_b64': 'partialXYZ'}
    ),
    sse_line(
        {
            'type': 'response.completed',
            'response': {'output': [{'type': 'image_generation_call', 'result': TINY_PNG_B64}]},
        }
    ),
    'data: [DONE]',
]
install_fixed(happy_stream)
result = run(image_gen.generate_chatgpt('một chú mèo cam', 'landscape', 'high', vault_root=vault))
check('generation succeeds', result.get('ok') is True)
check(
    'the result path is under attachments/', result.get('rel_path', '').startswith('attachments/')
)
check('the landscape size is reported', result.get('size') == '1536x1024')
check('the final image is saved, not the partial one', holds_final_png(result))

# Step 6: an HTTP error is reported plainly.
install_fixed(['ignored'], status=401)
result = run(image_gen.generate_chatgpt('x', vault_root=vault))
check(
    'an HTTP error gives ok False and names the status code',
    result.get('ok') is False and '401' in (result.get('error') or ''),
)

# Step 7: no login is reported plainly.
openai_oauth.valid_creds = lambda: None
result = run(image_gen.generate_chatgpt('x', vault_root=vault))
check(
    'without OAuth the result is ok False and mentions ChatGPT',
    result.get('ok') is False and 'ChatGPT' in (result.get('error') or ''),
)

# Step 8: reference images travel to ChatGPT as images, not as a text description.
# The past failure: Naota claimed it "only receives a text description and cannot pass a sample
# image to ChatGPT", so pictures of a real product came out wrong. The Responses endpoint accepts
# input_image; Naota simply was not sending it. Both the payload and the path guard are pinned.
last_payload = {}


def remember_payload(body):
    last_payload.clear()
    last_payload.update(body)


def sent_content():
    return (last_payload.get('input') or [{}])[0].get('content') or []


openai_oauth.valid_creds = lambda: FAKE_CREDS
install_backend(happy_stream, on_request=remember_payload)

# A real sample image stored inside the brain.
attachments_dir = os.path.join(vault, 'attachments')
sample_path = os.path.join(attachments_dir, 'chai-mau.png')
os.makedirs(attachments_dir, exist_ok=True)
write_bytes(sample_path, TINY_PNG)

result = run(
    image_gen.generate_chatgpt(
        'dựng lại đúng chai này trên nền trắng',
        vault_root=vault,
        images=['attachments/chai-mau.png'],
    )
)
check('generation still works with a reference image', result.get('ok') is True)
content_parts = sent_content()
part_types = [part.get('type') for part in content_parts]
check(
    'the payload includes an input_image, so ChatGPT sees the real picture',
    'input_image' in part_types,
)
check('the text prompt is still included', 'input_text' in part_types)
check(
    'the image is sent as a base64 PNG data URL',
    any(
        str(part.get('image_url', '')).startswith('data:image/png;base64,')
        for part in content_parts
        if part.get('type') == 'input_image'
    ),
)
check('the result says how many reference images were used', result.get('refs') == 1)

# No reference image: the payload is the same as it always was.
install_backend(happy_stream, on_request=remember_payload)
run(image_gen.generate_chatgpt('chỉ mô tả suông', vault_root=vault))
check(
    'without images the payload holds input_text only',
    [part.get('type') for part in sent_content()] == ['input_text'],
)

# Step 9: guards on reference images: path escapes, files that are not images, too many images.
# The MODEL calls this tool, and text it just read could steer it ("send /etc/passwd to ChatGPT").
# The guard therefore has to live in code, not in a sentence of the prompt.
outside_path = os.path.join(tempfile.mkdtemp(), 'ngoai-brain.png')
write_bytes(outside_path, TINY_PNG)
read_ref = image_gen.read_reference_image
outcome = read_ref(outside_path, vault)
check(
    'an image outside the brain is refused',
    outcome.get('ok') is False and 'ngoài brain' in (outcome.get('error') or ''),
)
check(
    'a path climbing out of the brain is refused',
    read_ref('../../../etc/passwd', vault).get('ok') is False,
)
with open(os.path.join(attachments_dir, 'ghi-chu.txt'), 'w', encoding='utf-8') as handle:
    handle.write('không phải ảnh')
outcome = read_ref('attachments/ghi-chu.txt', vault)
check(
    'a file that is not an image is refused',
    outcome.get('ok') is False and 'không phải ảnh' in (outcome.get('error') or ''),
)
outcome = read_ref('attachments/khong-co.png', vault)
check(
    'a missing image is reported as missing',
    outcome.get('ok') is False and 'Không thấy' in (outcome.get('error') or ''),
)
too_many = ['a.png'] * (image_gen.MAX_REF_IMAGES + 1)
outcome = run(image_gen.generate_chatgpt('x', vault_root=vault, images=too_many))
check(
    'sending too many images in one go is refused',
    outcome.get('ok') is False and 'tối đa' in (outcome.get('error') or ''),
)
# A wrong image path must fail BEFORE any network call. Otherwise the user would get a picture
# drawn from the text alone and believe it followed their photo.
last_payload.clear()
outcome = run(
    image_gen.generate_chatgpt('x', vault_root=vault, images=['attachments/khong-co.png'])
)
check(
    'a wrong image path errors out and ChatGPT is never called',
    outcome.get('ok') is False and not last_payload,
)


# A finished SSE response does not always close the socket right away, so the reader must stop at
# the terminal event instead of waiting for EOF. This fake stream hangs forever after its lines.
async def run_until_terminal(events):
    seen = {'closed': False, 'reads_past_terminal': False}

    class HangingStream:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            seen['closed'] = True

        async def aiter_lines(self):
            for event in events:
                yield 'data: ' + (event if isinstance(event, str) else json.dumps(event))
            seen['reads_past_terminal'] = True
            await asyncio.Event().wait()

    class HangingClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        def stream(self, *args, **kwargs):
            return HangingStream()

    image_gen.httpx.AsyncClient = HangingClient
    openai_oauth.valid_creds = lambda: {'access_token': 'fake', 'account_id': 'fake'}
    try:
        outcome = await asyncio.wait_for(image_gen.generate_chatgpt('test', vault_root=vault), 0.3)
    except asyncio.TimeoutError:
        outcome = {'ok': False, 'error': 'TEST: vẫn chờ EOF'}
    return outcome, seen


def timed_out(outcome):
    return 'TEST:' in outcome.get('error', '')


preview_event = {
    'type': 'response.image_generation_call.partial_image',
    'partial_image_b64': TINY_PNG_B64,
}
final_item = {'type': 'image_generation_call', 'status': 'completed', 'result': TINY_PNG_B64}
completed_with_item = {'type': 'response.completed', 'response': {'output': [final_item]}}

FINISHING_STREAMS = [
    ('response.completed', [preview_event, completed_with_item]),
    (
        'DONE after the final image',
        [preview_event, {'type': 'response.output_item.done', 'item': final_item}, '[DONE]'],
    ),
]
for label, events in FINISHING_STREAMS:
    outcome, seen = run(run_until_terminal(events))
    check(
        label + ': the image is returned while the socket is still open', outcome.get('ok') is True
    )
    check(
        label + ': the response is closed and nothing is read past the end signal',
        seen['closed'] and not seen['reads_past_terminal'],
    )
    check(label + ': the final image is kept, not the preview', holds_final_png(outcome))

for failure_type in ('response.failed', 'response.error', 'error', 'response.incomplete'):
    failure_event = {
        'type': failure_type,
        'response': {
            'error': {'message': 'provider failed'},
            'incomplete_details': {'reason': 'max_output_tokens'},
        },
    }
    outcome, seen = run(run_until_terminal([preview_event, failure_event]))
    check(
        failure_type + ': fails at once and does not save the preview as a finished image',
        outcome.get('ok') is False and not timed_out(outcome),
    )
    check(
        failure_type + ': the response is closed',
        seen['closed'] and not seen['reads_past_terminal'],
    )

PREVIEW_ONLY_STREAMS = [
    ('partial then DONE', [preview_event, '[DONE]']),
    (
        'completed with no final image',
        [preview_event, {'type': 'response.completed', 'response': {'output': []}}],
    ),
]
for label, events in PREVIEW_ONLY_STREAMS:
    outcome, seen = run(run_until_terminal(events))
    check(
        label + ': no preview is returned and EOF is not awaited',
        outcome.get('ok') is False and not timed_out(outcome) and not seen['reads_past_terminal'],
    )

install_fixed([sse_line(preview_event)])
outcome = run(image_gen.generate_chatgpt('test', vault_root=vault))
check('a stream that ends with only a preview is not a success', outcome.get('ok') is False)


# Step 10: when the plan lacks the default host model, switch to a model the account does have.
# The real error was "ChatGPT 400: The 'gpt-5.5' model is not supported when using Codex with a
# ChatGPT account", while gpt-6-luna and gpt-5.6-luna on the same account could draw fine.
real_catalog = image_gen._catalog_models
image_gen._host_ok[0] = ''
image_gen._catalog_models = lambda: ['gpt-5.3-codex', 'gpt-6-luna', 'chatgpt-web', 'gpt-5.6-luna']
candidates = image_gen.host_model_candidates()
check('a catalog without gpt-5.5 never tries gpt-5.5', image_gen.HOST_MODEL not in candidates)
check(
    'plain models come before -codex ones and retired ids are dropped',
    candidates == ['gpt-6-luna', 'gpt-5.6-luna', 'gpt-5.3-codex'],
)
image_gen._catalog_models = lambda: ['gpt-6-luna', image_gen.HOST_MODEL]
check(
    'an account that has HOST_MODEL tries it first',
    image_gen.host_model_candidates()[0] == image_gen.HOST_MODEL,
)
image_gen._catalog_models = lambda: []
check(
    'with no catalog yet only HOST_MODEL is left',
    image_gen.host_model_candidates() == [image_gen.HOST_MODEL],
)

unsupported_message = (
    "ChatGPT 400: The 'gpt-5.5' model is not supported when using Codex with a ChatGPT account."
)
check("'model is not supported' is recognised", image_gen.model_rejected(400, unsupported_message))
missing_tool_message = (
    "ChatGPT 400: Tool choice ' image_generation' not found in 'tools' parameter."
)
check(
    'a model without the image tool is also a reason to switch',
    image_gen.model_rejected(400, missing_tool_message),
)
check(
    'other errors are not treated as a model refusal',
    not image_gen.model_rejected(401, 'ChatGPT 401: unauthorized')
    and not image_gen.model_rejected(400, 'ChatGPT 400: prompt too long'),
)


def install_per_model(working_models):
    """Models in `working_models` return the image; any other model gets the real 400 text."""
    tried = []

    def refusal_body(model):
        return (
            f'{{"detail":"The \'{model}\' model is not supported when using Codex '
            f'with a ChatGPT account."}}'
        ).encode()

    install_backend(
        happy_stream,
        status_for=lambda model: 200 if model in working_models else 400,
        body_for=refusal_body,
        on_request=lambda body: tried.append(body.get('model')),
    )
    return tried


openai_oauth.valid_creds = lambda: FAKE_CREDS
image_gen._catalog_models = lambda: ['gpt-5.5', 'gpt-6-luna']
tried = install_per_model({'gpt-6-luna'})
outcome = run(image_gen.generate_chatgpt('hình vuông xanh', vault_root=vault))
check(
    'after gpt-5.5 is refused the next model is tried and the image comes out',
    outcome.get('ok') is True and tried == ['gpt-5.5', 'gpt-6-luna'],
)
check('the result names the model that drew it', outcome.get('model') == 'gpt-6-luna')
tried.clear()
run(image_gen.generate_chatgpt('lần hai', vault_root=vault))
check('the next run goes straight to the model that worked, no wasted 400', tried == ['gpt-6-luna'])

# A stale saved catalog holding only models the plan refuses: fetch the live list exactly once.
image_gen._host_ok[0] = ''
image_gen._catalog_models = lambda: ['gpt-5.5']
real_list_models = openai_oauth.list_models
live_list_requests = []


def fake_list_models(account_key=None):
    live_list_requests.append(account_key)
    return ['gpt-5.6-luna']


openai_oauth.list_models = fake_list_models
tried = install_per_model({'gpt-5.6-luna'})
outcome = run(image_gen.generate_chatgpt('x', vault_root=vault))
check(
    'stale catalog: the live list is fetched and the image is drawn',
    outcome.get('ok') is True
    and tried == ['gpt-5.5', 'gpt-5.6-luna']
    and len(live_list_requests) == 1,
)
check(
    'the live list is asked of the account making the image, not whichever account 1 is',
    live_list_requests == ['main'],
)

# Nothing works: keep the original error and add which models were tried and where to fix it.
image_gen._host_ok[0] = ''
openai_oauth.list_models = lambda account_key=None: []
tried = install_per_model(set())
outcome = run(image_gen.generate_chatgpt('x', vault_root=vault))
check(
    'out of models: ok False, the status kept, the tried models and the Models page named',
    outcome.get('ok') is False
    and '400' in outcome['error']
    and 'gpt-5.5' in outcome['error']
    and 'Models' in outcome['error'],
)

# An error unrelated to the model (401 and similar) is not retried with other models.
image_gen._catalog_models = lambda: ['gpt-5.5', 'gpt-6-luna']
unauthorized_calls = []
install_backend(
    [],
    status_for=lambda model: 401,
    body_for=lambda model: b'unauthorized',
    on_request=lambda body: unauthorized_calls.append(1),
)
outcome = run(image_gen.generate_chatgpt('x', vault_root=vault))
check('a 401 is attempted only once', outcome.get('ok') is False and len(unauthorized_calls) == 1)

# A model pinned through the environment is the only candidate.
real_host_env = image_gen._HOST_ENV
image_gen._HOST_ENV = 'gpt-ghim'
check(
    'NAOTA_IMAGE_HOST_MODEL pins a single model', image_gen.host_model_candidates() == ['gpt-ghim']
)
image_gen._HOST_ENV = real_host_env
openai_oauth.list_models = real_list_models
image_gen._catalog_models = real_catalog
image_gen._host_ok[0] = ''

print()
if failed_labels:
    print(f'THẤT BẠI {len(failed_labels)}: {failed_labels}')
    sys.exit(1)
print('OK - test_image_gen: tất cả pass')
