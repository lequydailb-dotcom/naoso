"""server/ui_bridge.py, the link from a tool to the open dashboard, and the naota_ui tool on it.

    python tests/run.py ui_bridge

Voice V1 lets the model call `naota_ui` to open a page, a file or a task on the dashboard. The
tool runs on the server while the action happens in the browser, so the server needs somewhere
to WAIT for the browser's answer. The fragile spots:
  1. with no tab open, fail AT ONCE with one sentence instead of hanging for 4 seconds;
  2. with a tab, send a well-formed `ui_action` frame (id, action, target, session_id) and let
     the ack settle the pending future;
  3. a tab on another session answering `skipped` must NOT settle it, since the right tab may
     still answer;
  4. if nobody answers, time out with a message that names the seconds.
Also: naota_ui rejects unknown pages and `..` paths BEFORE asking the dashboard, and /ws has a
ui_result branch.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-uib-'))

import ui_bridge  # noqa: E402
from chat_runtime import ChatRuntime  # noqa: E402

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


def load_ui_plugin():
    plugin_file = ROOT / 'system' / 'plugins' / 'naota-ui' / 'plugin.py'
    spec = importlib.util.spec_from_file_location('naota_ui_plugin', plugin_file)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    return plugin


def fresh_runtime():
    runtime = ChatRuntime()
    ui_bridge.attach(runtime)
    return runtime


async def bridge_checks():
    runtime = fresh_runtime()

    # No dashboard tab at all.
    answer = await ui_bridge.request('open_page', 'kanban')
    expect('không tab: ok=False', answer['ok'] is False)
    expect('không tab: nói rõ không có dashboard', 'dashboard' in answer['detail'])

    # One tab that acknowledges the frame it gets.
    frames = []

    async def acking_tab(event):
        frames.append(event)
        if event.get('type') == 'ui_action':
            ui_bridge.resolve(event['id'], True, 'trang Việc')

    runtime.add_client('c1', acking_tab)
    answer = await ui_bridge.request('open_page', 'kanban', session_id='abc')
    expect('có tab: ok', answer['ok'] is True and answer['detail'] == 'trang Việc')
    frame = frames[-1]
    expect('frame type ui_action', frame.get('type') == 'ui_action')
    expect(
        'frame mang action/target/session_id',
        (frame.get('action'), frame.get('target'), frame.get('session_id'))
        == ('open_page', 'kanban', 'abc'),
    )
    expect('frame có id', bool(frame.get('id')))
    expect('không còn future treo', ui_bridge.pending_count() == 0)
    runtime.remove_client('c1')

    # A tab that first says "skipped" and then, a moment later, really acknowledges.
    async def other_session_then_real_ack(event):
        if event.get('type') != 'ui_action':
            return
        ui_bridge.resolve(event['id'], False, 'khác phiên', skipped=True)
        asyncio.get_running_loop().call_later(
            0.05, lambda: ui_bridge.resolve(event['id'], True, 'đã mở')
        )

    runtime.add_client('c2', other_session_then_real_ack)
    answer = await ui_bridge.request('open_file', 'Wiki/a.md', timeout=1.0)
    expect(
        'skipped bị bỏ qua, ack thật thắng', answer['ok'] is True and answer['detail'] == 'đã mở'
    )
    runtime.remove_client('c2')

    # A tab that never answers.
    async def silent_tab(event):
        pass

    runtime.add_client('c3', silent_tab)
    answer = await ui_bridge.request('scroll', 'bottom', timeout=0.2)
    expect('hết giờ: ok=False, nêu số giây', answer['ok'] is False and '0.2' in answer['detail'])
    expect('hết giờ: dọn future', ui_bridge.pending_count() == 0)
    runtime.remove_client('c3')

    expect('resolve id lạ trả False', ui_bridge.resolve('nope', True) is False)


def plugin_target_checks(plugin):
    """naota_ui validates and normalises targets before it ever asks the dashboard."""
    expect("resolve_page: alias 'việc' -> tasks", plugin.resolve_page('việc') == 'tasks')
    expect(
        'resolve_page: old ids kanban/selfimprove -> tasks',
        plugin.resolve_page('kanban') == 'tasks' and plugin.resolve_page('selfimprove') == 'tasks',
    )
    expect(
        "resolve_page: 'trang Cài đặt' -> settings",
        plugin.resolve_page('trang Cài đặt') == 'settings',
    )
    expect('resolve_page: id chuẩn giữ nguyên', plugin.resolve_page('models') == 'models')
    expect('resolve_page: lạ -> rỗng', plugin.resolve_page('trang lạ hoắc') == '')
    # The sidebar is in Vietnamese now, so saying the words on screen must open the page. The
    # last two are old plural ids that stale prompts and bookmarks still send.
    spoken_pages = [
        ('công cụ', 'plugins'),
        ('mở trang kỹ năng', 'skills'),
        ('trợ lý', 'workspace'),
        ('cho xem trang quy trình', 'workspace'),
        ('cộng sự', 'workspace'),
        ('agents', 'workspace'),
        ('workflows', 'workspace'),
    ]
    for words, page in spoken_pages:
        expect(f"resolve_page: '{words}' -> {page}", plugin.resolve_page(words) == page)
    expect(
        "resolve_group: 'mở mục Năng lực' -> nang_luc",
        plugin.resolve_group('mở mục Năng lực') == 'nang_luc',
    )
    # The Code group was removed and Terminal moved to Advanced, so the old words lead there.
    expect(
        "resolve_group: 'nhóm code' / 'lập trình' -> nang_cao (Code group removed)",
        plugin.resolve_group('nhóm code') == 'nang_cao'
        and plugin.resolve_group('lập trình') == 'nang_cao'
        and 'code' not in plugin.GROUPS,
    )
    expect(
        "resolve_group: 'mở mục Nâng cao' -> nang_cao",
        plugin.resolve_group('mở mục Nâng cao') == 'nang_cao',
    )

    def refused(action, target):
        return bool(plugin.check_target(action, target))

    expect('open_file chặn ..', refused('open_file', '../x.md'))
    expect(
        'open_file chặn tuyệt đối',
        refused('open_file', 'C:/x.md') and refused('open_file', '/etc/passwd'),
    )
    expect('open_file nhận tương đối', plugin.check_target('open_file', 'Wiki/a.md') == '')
    expect(
        'scroll chỉ top/bottom',
        refused('scroll', 'left') and plugin.check_target('scroll', 'xuống') == '',
    )
    expect(
        "normalize scroll 'xuống' -> bottom", plugin.normalize_target('scroll', 'xuống') == 'bottom'
    )
    # BUG-001: "scroll down" means the thing the owner is looking at, so the target keeps a scope.
    expect(
        "scroll: 'cuộn trang này xuống' -> page_bottom",
        plugin.normalize_target('scroll', 'cuộn trang này xuống') == 'page_bottom',
    )
    expect(
        "scroll: 'cuộn khung chat lên' -> chat_top",
        plugin.normalize_target('scroll', 'cuộn khung chat lên') == 'chat_top',
    )
    expect(
        "scroll: 'cuộn màn hình xuống dưới' -> page_bottom",
        plugin.resolve_scroll('cuộn màn hình xuống dưới') == 'page_bottom',
    )
    expect(
        'scroll: nói trống không thì để dashboard tự chọn',
        plugin.resolve_scroll('cuộn xuống dưới') == 'bottom',
    )
    expect(
        'scroll: dạng chuẩn đi qua nguyên vẹn',
        all(plugin.resolve_scroll(target) == target for target in plugin.SCROLL_TARGETS),
    )
    expect('action lạ bị chặn', refused('nuke', 'x'))


async def plugin_handler_checks(plugin):
    # An unknown page is refused without touching the bridge, so even with no tab the error is
    # about the page.
    runtime = fresh_runtime()
    reply = await plugin._ui({'action': 'open_page', 'target': 'trang lạ'}, None)
    expect(
        'handler: trang lạ -> ERROR nêu trang hợp lệ',
        reply.startswith('ERROR') and 'tasks' in reply,
    )
    reply = await plugin._ui({'action': 'open_page', 'target': 'việc'}, None)
    expect(
        'handler: không tab -> ERROR không có dashboard',
        reply.startswith('ERROR') and 'dashboard' in reply,
    )

    async def tab_checking_session(event):
        if event.get('type') == 'ui_action':
            expect('handler bỏ tiền tố web: ở session_id', event.get('session_id') == 's1')
            ui_bridge.resolve(event['id'], True, '')

    runtime.add_client('x', tab_checking_session)
    reply = await plugin._ui(
        {'action': 'open_page', 'target': 'việc', 'session_id': 'web:s1'}, None
    )
    expect(
        'handler: success says it opened the tasks page',
        reply.startswith('[done] Đã mở trang tasks'),
    )

    # The sentence the model repeats to the owner must name what the dashboard REALLY scrolled,
    # not a guessed "chat box" as before; a wrong guess becomes a wrong statement.
    runtime = fresh_runtime()

    async def tab_scrolling_page(event):
        if event.get('type') == 'ui_action':
            ui_bridge.resolve(event['id'], True, 'nội dung trang')

    runtime.add_client('y', tab_scrolling_page)
    reply = await plugin._ui({'action': 'scroll', 'target': 'cuộn trang này xuống'}, None)
    expect(
        'handler scroll: thuật đúng thứ dashboard vừa cuộn',
        reply == '[done] Đã cuộn nội dung trang xuống cuối.',
    )


def main_wiring_checks():
    main_py = (SERVER / 'main.py').read_text(encoding='utf-8')
    expect('main gắn runtime vào ui_bridge', 'ui_bridge.attach(_CHAT_RUNTIME)' in main_py)
    expect(
        '/ws xử lý action ui_result',
        'if action == "ui_result":' in main_py and 'ui_bridge.resolve(' in main_py,
    )
    # The voice SHORTCUT (a NAOTA_UI: line) has to look up aliases before firing at the
    # dashboard; otherwise a spoken "công cụ" got "page does not exist" back (an old bug).
    expect(
        'đường tắt giọng nói chuẩn hoá target qua ui_targets',
        'ui_targets.normalize_target(action, target)' in main_py,
    )


async def run_all():
    await bridge_checks()
    plugin = load_ui_plugin()
    plugin_target_checks(plugin)
    await plugin_handler_checks(plugin)
    main_wiring_checks()


asyncio.run(run_all())
if failed_labels:
    print('\nFAIL:', len(failed_labels), failed_labels)
    raise SystemExit(1)
print('\nOK - ui_bridge + naota_ui')
