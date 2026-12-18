"""An image returned by a connection tool is stored in the brain and shown in the chat, instead
of being handed to the model as base64.

    python tests/run.py tool_images

The owner's report (2026-11-16): "khi chat mà có playwrite chụp ảnh màn hình anh không thấy ảnh
hiển ở khung chat, anh rất cần để xem trước nữa". Playwright's browser_take_screenshot replies
with an MCP `image` content block, and mcp_client._format_result turned every non-text block
into json.dumps(block). The model received a few hundred KB of base64 it could not look at, and
the chat showed nothing.

What the fix guarantees:
  1. inside a model's tool call with a known brain, the image is written under
     <attachments>/tool-images/ and the block becomes a single line with the relative path and
     the ![...](path) to put in the reply;
  2. with no brain, an unknown image type or broken data, the block is left exactly as before;
  3. through the hub: a model's call (CLI engines over /hub/mcp, API engines through engine.py)
     stores the image in that call's brain, while an internal caller still gets the raw text.
"""

from _paths import SERVER  # noqa: E402,F401
import asyncio
import base64
import json
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-tool-images-'))

import config  # noqa: E402
import mcp_catalog  # noqa: E402
import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402
import mcp_store  # noqa: E402
import tool_images  # noqa: E402
import tool_result_shaper as shaper  # noqa: E402

failures = []


def check(name, cond, extra=None):
    detail = '' if cond or extra is None else f'  [{extra}]'
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


# The smallest valid PNG (1x1 pixel), the way Playwright sends a screenshot.
PNG_BYTES = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='
)
PNG_B64 = base64.b64encode(PNG_BYTES).decode()
TINY_JPEG = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00' + b'\x00' * 16 + b'\xff\xd9'
SCRIPTED_SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
TOOL_FN = 'browser__browser_take_screenshot'


def screenshot_reply(data=PNG_B64, mime='image/png'):
    """A JSON-RPC tool reply holding a short text block and one image block."""
    content = [
        {'type': 'text', 'text': '### Result\nTook the viewport screenshot.'},
        {'type': 'image', 'data': data, 'mimeType': mime},
    ]
    return {'jsonrpc': '2.0', 'id': 3, 'result': {'content': content}}


def files_under(folder):
    found = []
    for parent, _dirs, names in os.walk(folder):
        found.extend(os.path.join(parent, name) for name in names)
    return found


def relative(path, root):
    return os.path.relpath(path, root).replace(os.sep, '/')


def format_inside(brain, tool, **reply_kwargs):
    """Format a screenshot reply as if it came from `tool` during a model call for `brain`."""
    with tool_images.saving_to(brain, tool):
        return mcp_client._format_result(screenshot_reply(**reply_kwargs))


# ------------------------------------------------------------------
# Part 1: a model's call with a brain stores the image and leaves a short note
# ------------------------------------------------------------------
brain = tempfile.mkdtemp(prefix='brain-shot-')
note = format_inside(brain, 'browser_take_screenshot')
stored = files_under(brain)
stored_rel = relative(stored[0], brain) if stored else ''
check('the screenshot is written to the brain exactly once', len(stored) == 1, stored)
check(
    'it goes to attachments/tool-images/',
    stored_rel.startswith('attachments/tool-images/') and stored_rel.endswith('.png'),
    stored_rel,
)
check(
    'the file holds the very same image bytes',
    bool(stored) and open(stored[0], 'rb').read() == PNG_BYTES,
)
check('no base64 reaches the model', PNG_B64 not in note and '"data"' not in note, note[:200])
check("the tool's own text is kept", 'Took the viewport screenshot.' in note, note)
check(
    'the note carries the markdown that shows it in the chat',
    f'![screenshot]({stored_rel})' in note,
    note,
)
check(
    'the file name says which tool produced it',
    os.path.basename(stored_rel).startswith('browser_take_screenshot-'),
    stored_rel,
)

# A brain whose attachments folder is named differently ("05 - Attachments") keeps using it.
named_brain = tempfile.mkdtemp(prefix='brain-shot2-')
os.makedirs(os.path.join(named_brain, '05 - Attachments'))
jpeg_note = format_inside(
    named_brain,
    'browser_take_screenshot',
    data=base64.b64encode(TINY_JPEG).decode(),
    mime='image/jpeg',
)
named_files = files_under(named_brain)
jpeg_rel = relative(named_files[0], named_brain) if named_files else ''
check(
    'an existing attachments folder is reused',
    jpeg_rel.startswith('05 - Attachments/tool-images/'),
    jpeg_rel,
)
check('a JPEG keeps a .jpg name', jpeg_rel.endswith('.jpg'), jpeg_rel)
check('the note points into that folder', f']({jpeg_rel})' in jpeg_note, jpeg_note)

# The bytes choose the extension, not the declared type: PNG bytes labelled image/jpeg stay .png.
chart_brain = tempfile.mkdtemp(prefix='brain-shot4-')
chart_note = format_inside(chart_brain, 'chart', mime='image/jpeg')
chart_files = files_under(chart_brain)
check(
    'PNG bytes declared as JPEG are stored as .png',
    len(chart_files) == 1 and chart_files[0].endswith('.png'),
    chart_files,
)
check(
    'a tool that is not a screenshot gets a plain image label',
    '![image](attachments/tool-images/chart-' in chart_note,
    chart_note,
)

# ------------------------------------------------------------------
# Part 2: nothing changes when there is nowhere to show it or nothing safe to store
# ------------------------------------------------------------------
untouched_block = json.dumps(screenshot_reply()['result']['content'][1], ensure_ascii=False)
outside_scope = mcp_client._format_result(screenshot_reply())
check(
    'with no brain in scope the block stays as before',
    untouched_block in outside_scope,
    outside_scope[:120],
)

guarded_brain = tempfile.mkdtemp(prefix='brain-shot3-')
error_reply = {
    'result': {
        'isError': True,
        'content': [
            {'type': 'text', 'text': 'boom'},
            {'type': 'image', 'data': PNG_B64, 'mimeType': 'image/png'},
        ],
    }
}
with tool_images.saving_to(guarded_brain, 't'):
    broken_note = mcp_client._format_result(screenshot_reply(data='!!not base64!!'))
    svg_note = mcp_client._format_result(
        screenshot_reply(data=base64.b64encode(SCRIPTED_SVG).decode(), mime='image/svg+xml')
    )
    error_note = mcp_client._format_result(error_reply)
check('broken base64 is left as it was', '!!not base64!!' in broken_note, broken_note[:120])
check(
    'an SVG (it can carry script) is not written to the brain',
    'image/svg+xml' in svg_note,
    svg_note[:120],
)
check(
    'an error result still reads as an error', error_note.startswith('ERROR: boom'), error_note[:80]
)
check(
    'only the one valid image above was written',
    len(files_under(guarded_brain)) == 1,
    files_under(guarded_brain),
)

absent_brain = os.path.join(guarded_brain, 'missing-brain')
absent_note = format_inside(absent_brain, 't')
check(
    'a brain folder that does not exist is not created',
    not os.path.exists(absent_brain) and untouched_block in absent_note,
)
check('the scope ends with the with-block', tool_images.current() == ('', ''))

# ------------------------------------------------------------------
# Part 3: through the hub. A model's call stores into its brain; an internal caller is untouched.
# ------------------------------------------------------------------
BROWSER_CONN = {
    'id': 'pw1',
    'connector_id': 'custom-test-browser',
    'label': 'Browser',
    'slug': 'browser',
    'namespace': 'browser',
    'perm': 'full',
    'deny_tools': [],
}
BROWSER_CATALOG_ENTRY = {
    'id': 'custom-test-browser',
    'name': 'Browser',
    'tool_meta': {'read': ['browser_take_*'], 'write': []},
}


class ScreenshotPool:
    async def call_tool(self, spec, tool, arguments):
        # Real sessions call _format_result inside call_tool, so the scope has to reach this deep.
        return mcp_client._format_result(screenshot_reply())


async def discover_browser_only(conns, bo_qua=None):
    spec = {'transport': 'stdio', 'command': 'npx', 'args': []}
    route = {TOOL_FN: {'spec': spec, 'tool': 'browser_take_screenshot', 'conn': dict(BROWSER_CONN)}}
    tool = {
        'fn': TOOL_FN,
        'server': 'browser',
        'name': 'browser_take_screenshot',
        'description': 'screenshot',
        'schema': {'type': 'object', 'properties': {}},
        'conn_id': 'pw1',
        'connector_id': BROWSER_CONN['connector_id'],
        'namespace': 'browser',
        'label': 'Browser',
    }
    return [tool], route


real_catalog_get = mcp_catalog.get
mcp_catalog.get = (
    lambda cid: BROWSER_CATALOG_ENTRY if cid == 'custom-test-browser' else real_catalog_get(cid)
)
mcp_store.resolved = lambda enabled_only=True: [
    dict(BROWSER_CONN, transport='stdio', command='npx', args=[], env={})
]
mcp_client.discover_resolved = discover_browser_only
mcp_client.pool = ScreenshotPool()
mcp_hub._builtin_tools = lambda *a, **k: ([], {})
config.read_settings = lambda: {'mcp': {'lazy_tools': 'off'}}
shaper.settings(force=True)
mcp_hub._cache.clear()

hub_brain = tempfile.mkdtemp(prefix='brain-hub-')
_tools, route = asyncio.run(
    mcp_hub.discover_all('full', vault_root=hub_brain, include_plugins=False, force_refresh=True)
)
check('the test tool is routed', TOOL_FN in route, sorted(route))


async def call_as_model():
    with shaper.for_model():
        return await mcp_client.call_route(route, TOOL_FN, {})


model_note = asyncio.run(call_as_model())
hub_files = files_under(hub_brain)
check("a model's call stores the screenshot in its brain", len(hub_files) == 1, hub_files)
check(
    'the model reads the note, not base64',
    '![screenshot](attachments/tool-images/' in model_note and PNG_B64 not in model_note,
    model_note[:200],
)

internal_text = asyncio.run(mcp_client.call_route(route, TOOL_FN, {}))
check("an internal caller gets the tool's own text", PNG_B64 in internal_text, internal_text[:120])
check('an internal call writes nothing', len(files_under(hub_brain)) == 1)

if failures:
    raise SystemExit(f'{len(failures)} FAIL: ' + '; '.join(failures))
print('All green')
