"""Image reading for every engine, plus the Zalo companion pack.

    python tests/run.py image_vision      (offline: the ChatGPT stream comes from httpx.MockTransport)

Background: the Zalo MCP had no way to read pictures posted in group chats. The Zalo tools for
reading, sending and tagging moved to the store pack `naota.zalo`, which is tested in the naota-store
repo under tests/naota.zalo/. The parts that remain in the app are pinned here:
  1. `image_vision` asks ChatGPT, on the plan the owner signed in with, to look at brain images and
     describe them. That is the only way the six API engines can see. Images outside the brain are
     never uploaded, and a single look takes at most 4 images.
  2. The bundled `image-chatgpt` plugin exposes `naota_describe_image` as a read-only tool.
  3. `naota_read_file` on a photo explains how to look at it rather than returning garbled bytes.
  4. The Zalo plugins are not bundled any more. The Zalo connector names `naota.zalo` as its
     companion pack so the QR flow and the Connect page can suggest it. Naota never installs it on
     its own; it only reports the pack's state.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import types
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-iv-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402
import yaml  # noqa: E402

import image_vision as iv  # noqa: E402

failed_labels = []


def check(label, passed, detail=''):
    shown = ''
    if detail and not passed:
        shown = '  [' + str(detail) + ']'
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failed_labels.append(label)


def run(coro):
    return asyncio.run(coro)


FAKE_JPEG = b'\xff\xd8\xff\xe0' + b'x' * 200
vault = Path(tempfile.mkdtemp(prefix='naota-iv-vault-'))
(vault / 'attachments').mkdir()
(vault / 'attachments' / 'x.jpg').write_bytes(FAKE_JPEG)
VAULT = str(vault)

# Part 1: image_vision, from payload building to the real stream parser.
payload = iv.build_payload('hỏi', ['data:image/jpeg;base64,AAA'], model='m')
check(
    'vision payload: text followed by input_image, streamed, with no tools',
    payload['input'][0]['content'][1]['type'] == 'input_image'
    and 'tools' not in payload
    and payload['stream'] is True
    and payload['model'] == 'm',
)
prompt = iv.build_prompt('tổng tiền', ['tin 1, Lan', 'tin 2, Vương'])
check(
    'the prompt labels each image and asks for one answer per image',
    'Ảnh 1: tin 1, Lan' in prompt and 'Ảnh 2' in prompt and 'tổng tiền' in prompt,
)
check('one image without a label gets no numbered list', 'Ảnh 1' not in iv.build_prompt('', ['']))
completed = {'response': {'output': [{'content': [{'type': 'output_text', 'text': 'xin chào'}]}]}}
check(
    'text from the completed event is used as a fallback',
    iv.text_from_completed(completed) == 'xin chào',
)

last_request = {}


def chatgpt_stream(request):
    """Fake ChatGPT endpoint: remembers the request and streams two deltas then completion."""
    last_request['body'] = json.loads(request.content)
    last_request['auth'] = request.headers.get('authorization')
    events = [
        {'type': 'response.output_text.delta', 'delta': 'Ảnh 1: '},
        {'type': 'response.output_text.delta', 'delta': 'một hoá đơn'},
        {'type': 'response.completed', 'response': {'output': []}},
    ]
    stream = ''.join('data: ' + json.dumps(event, ensure_ascii=False) + '\n\n' for event in events)
    return httpx.Response(
        200, headers={'content-type': 'text/event-stream'}, content=stream.encode('utf-8')
    )


real_oauth = iv.openai_oauth
real_httpx = iv.httpx


def sign_in():
    iv.openai_oauth = types.SimpleNamespace(
        valid_creds=lambda: {'access_token': 'tok', 'account_id': 'acc'},
        status=lambda: {'connected': True},
    )


def route_http_to(handler):
    transport = httpx.MockTransport(handler)
    iv.httpx = types.SimpleNamespace(
        AsyncClient=lambda **kw: httpx.AsyncClient(transport=transport, **kw),
        Timeout=httpx.Timeout,
    )


def restore_network():
    iv.openai_oauth = real_oauth
    iv.httpx = real_httpx


def describe(paths, question=None):
    if question is None:
        return run(iv.describe_images(paths, vault_root=VAULT))
    return run(iv.describe_images(paths, question, vault_root=VAULT))


sign_in()
route_http_to(chatgpt_stream)
answer = describe(['attachments/x.jpg'], 'có gì')
check(
    'the streamed deltas are joined into one answer',
    answer.get('ok') and answer['text'] == 'Ảnh 1: một hoá đơn',
    answer,
)
check(
    "the image is uploaded as a data URL with the plan's token",
    last_request['body']['input'][0]['content'][1]['image_url'].startswith(
        'data:image/jpeg;base64,'
    )
    and last_request['auth'] == 'Bearer tok',
)
outside_image = Path(tempfile.mkdtemp(prefix='naota-iv-out-')) / 'secret.jpg'
outside_image.write_bytes(FAKE_JPEG)
last_request.clear()
answer = describe([str(outside_image)])
check(
    'an image outside the brain is never uploaded',
    not answer.get('ok') and 'body' not in last_request and answer.get('error'),
    answer,
)
answer = describe(['a.jpg'] * 5)
check(
    'more than 4 images in one look is refused',
    not answer.get('ok') and 'body' not in last_request,
)
iv.openai_oauth = types.SimpleNamespace(
    valid_creds=lambda: None, status=lambda: {'connected': False}
)
answer = describe(['attachments/x.jpg'])
check(
    'signed out of ChatGPT: the error says so',
    not answer.get('ok') and 'ChatGPT' in answer['error'],
)
check('connected() then returns False without raising', iv.connected() is False)


def broken_status():
    raise RuntimeError('x')


iv.openai_oauth = types.SimpleNamespace(status=broken_status)
check('connected() absorbs an exception from status', iv.connected() is False)
restore_network()

# A plan that lacks the default host model ("The 'gpt-5.5' model is not supported when using Codex
# with a ChatGPT account") should try another model from the account catalog, not fail the look.
models_tried = []


def only_luna_works(request):
    model = json.loads(request.content).get('model')
    models_tried.append(model)
    if model == 'gpt-6-luna':
        return chatgpt_stream(request)
    refusal = f"The '{model}' model is not supported when using Codex with a ChatGPT account."
    return httpx.Response(400, content=refusal.encode())


real_catalog = iv.image_gen._catalog_models
iv.image_gen._catalog_models = lambda: ['gpt-5.5', 'gpt-6-luna']
sign_in()
route_http_to(only_luna_works)
answer = describe(['attachments/x.jpg'], 'có gì')
check(
    'a refused model gives way to the next one in the account catalog',
    answer.get('ok')
    and models_tried == ['gpt-5.5', 'gpt-6-luna']
    and answer.get('model') == 'gpt-6-luna',
    (answer, models_tried),
)
iv.image_gen._catalog_models = real_catalog
restore_network()


# Part 2: naota_describe_image inside the bundled image-chatgpt plugin.
class RecordingContext:
    """Just enough of the plugin context for register(): it collects the declared tools."""

    def __init__(self):
        self.tools = []
        self.vault_root = VAULT

    def register_tool(self, **declaration):
        self.tools.append(declaration)


plugin_dir = ROOT / 'system' / 'plugins' / 'image-chatgpt'
plugin_spec = importlib.util.spec_from_file_location(
    'image_chatgpt_plugin', plugin_dir / 'plugin.py'
)
plugin = importlib.util.module_from_spec(plugin_spec)
plugin_spec.loader.exec_module(plugin)
context = RecordingContext()
plugin.register(context)
manifest = yaml.safe_load((plugin_dir / 'plugin.yaml').read_text(encoding='utf-8'))
tools = {tool['name']: tool for tool in context.tools}
check(
    'image-chatgpt registers exactly the tools listed in plugin.yaml',
    sorted(tools) == sorted(manifest['tools']) == ['naota_describe_image', 'naota_generate_image'],
    sorted(tools),
)
check(
    'describing needs only read access while generating still counts as a write',
    tools['naota_describe_image']['min_mode'] == 'readonly'
    and tools['naota_generate_image']['min_mode'] == 'safe',
)
describe_calls = []


async def fake_describe(paths, question='', vault_root=None, labels=None, timeout_s=180.0):
    describe_calls.append((paths, question, vault_root))
    return {'ok': True, 'text': 'một con mèo', 'count': len(paths)}


def call_describe_tool(args):
    handler = tools['naota_describe_image']['handler']
    return run(handler(args, types.SimpleNamespace(vault_root='V')))


real_describe = iv.describe_images
iv.describe_images = fake_describe
reply = call_describe_tool({'images': 'attachments/x.jpg', 'question': 'con gì'})
check(
    'naota_describe_image takes a single path as a string and passes the brain along',
    describe_calls == [(['attachments/x.jpg'], 'con gì', 'V')] and 'một con mèo' in reply,
    reply,
)
check(
    'naota_describe_image with no images returns an ERROR',
    call_describe_tool({}).startswith('ERROR'),
)
iv.describe_images = real_describe

# Part 3: the brain's text reader pointed at a photo.
import mcp_hub  # noqa: E402

_tools, hub_routes = mcp_hub._builtin_tools('full', VAULT)


def read_in_brain(path):
    return run(hub_routes['naota_read_file']['call']({'path': path}))


reply = read_in_brain('attachments/x.jpg')
check(
    'a photo read as text comes back as directions to view it, not garbled bytes',
    'naota_describe_image' in reply and '�' not in reply and '![](attachments/x.jpg)' in reply,
    reply[:200],
)
(vault / 'note.md').write_text('xin chào', encoding='utf-8')
check('plain text files read the same as before', read_in_brain('note.md') == 'xin chào')

# Part 4: the Zalo tools now come from the store pack naota.zalo.
bundled_plugins = {
    entry.name for entry in (ROOT / 'system' / 'plugins').iterdir() if entry.is_dir()
}
check(
    'no Zalo plugin is bundled any more (a pack plugin may not reuse a bundled slug)',
    not ({'zalo-image', 'zalo-group', 'zalo-read-images'} & bundled_plugins),
    sorted(bundled_plugins),
)
catalog_file = json.loads((ROOT / 'system' / 'mcp-catalog.json').read_text(encoding='utf-8'))
zalo_entry = next(entry for entry in catalog_file['connectors'] if entry['id'] == 'zalo')
check(
    'the Zalo connector is still in the app and names its companion pack',
    zalo_entry.get('companion_pack') == 'naota.zalo'
    and zalo_entry.get('auth', {}).get('type') == 'qr',
)
import mcp_catalog  # noqa: E402

public_by_id = {entry['id']: entry for entry in mcp_catalog.public_catalog()}
check(
    'the dashboard catalog exposes the companion pack, so the QR flow can offer it',
    public_by_id.get('zalo', {}).get('companion_pack') == 'naota.zalo',
)

import pack_install  # noqa: E402
import packs  # noqa: E402

CONNECTORS = {
    'zalo': {'name': 'Zalo Agent MCP', 'companion_pack': 'naota.zalo'},
    'gmail': {'name': 'Gmail'},
}


def zalo_pack_state():
    return pack_install.companion_packs(CONNECTORS, {'zalo'})[0]['state']


pack_install.doc_so = lambda: {}
check(
    'without a Zalo connection there is nothing to suggest',
    pack_install.companion_packs(CONNECTORS, {'gmail'}) == [],
)
states = pack_install.companion_packs(CONNECTORS, {'zalo', 'gmail'})
check(
    'Zalo connected but the pack absent: reported as missing',
    states
    == [
        {'connector_id': 'zalo', 'name': 'Zalo Agent MCP', 'pack': 'naota.zalo', 'state': 'missing'}
    ],
    states,
)
pack_install.doc_so = lambda: {'naota.zalo': {'enabled': False}}
check('installed but switched off: reported as disabled', zalo_pack_state() == 'disabled')
pack_install.doc_so = lambda: {'naota.zalo': {'enabled': True}}
check('installed and switched on: reported as installed', zalo_pack_state() == 'installed')
pack_install.doc_so = lambda: {}
real_packs_dir = packs.PACKS_DIR
packs.PACKS_DIR = Path(tempfile.mkdtemp(prefix='naota-iv-packs-'))
(packs.PACKS_DIR / 'naota.zalo').mkdir()
check(
    'a pack copied in by hand, with no ledger entry, counts as installed',
    zalo_pack_state() == 'installed',
)
packs.PACKS_DIR = real_packs_dir

main_source = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
check(
    'the Connect catalog route includes the companion states',
    '"companions": _companion_packs()' in main_source,
)

system_prompt = (ROOT / 'CLAUDE.md').read_text(encoding='utf-8')
check(
    'the system prompt sends the brain to zalo_read_images and names its source pack',
    'zalo_read_images' in system_prompt and 'naota.zalo' in system_prompt,
)
for source_file in (Path(__file__), ROOT / 'server' / 'image_vision.py', plugin_dir / 'plugin.py'):
    check(
        f'no em dash in {source_file.name}',
        chr(0x2014) not in source_file.read_text(encoding='utf-8'),
    )

if failed_labels:
    print(
        '\nFAIL - test_image_vision: '
        + str(len(failed_labels))
        + ' lỗi: '
        + ', '.join(failed_labels)
    )
    sys.exit(1)
print('\nOK - test_image_vision: tất cả pass')
