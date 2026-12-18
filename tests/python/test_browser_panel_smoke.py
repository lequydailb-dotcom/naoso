"""End-to-end run of the browser page against a real Chromium.

Design notes: docs/dev/2026-12-trinh-duyet-tren-naota-spec.txt, section 9.

The test skips itself when neither Chromium, Chrome nor Edge can be found (nor one fetched
from the Tools page), so a CI runner without a browser stays green. The Windows CI job uses
the Chrome bundled with windows-latest and treats a skip as a failure. When a browser is
present we check that it launches over the pipe, sends frames, receives Vietnamese text
exactly as typed, keeps cookies of the private context off the on-disk profile, and leaves
no process behind once stopped.
"""

import _paths  # noqa: F401
import asyncio
import http.server
import json
import os
import struct
import threading

import pytest

import browser_panel as bp

pytestmark = pytest.mark.skipif(not bp.find_executable()[0], reason='no Chromium on this machine')

TYPED_RESULT = 'Quý ơi đây'
COOKIE_SECRET = 'SMOKEVALUE'
TEST_PAGE = (
    b'<!doctype html><html><head><meta charset="utf-8"><title>Smoke</title></head>'
    b'<body style="margin:0">'
    b'<input id="f" style="position:absolute;left:10px;top:10px;width:300px;height:40px">'
    b'</body></html>'
)


class _StaticPage(http.server.BaseHTTPRequestHandler):
    """Serves the one-field test page for every path, quietly."""

    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(TEST_PAGE)))
        self.end_headers()
        self.wfile.write(TEST_PAGE)


def _child_pids(pid: int) -> list:
    """Linux-only view of a process's children; elsewhere it is simply empty."""
    try:
        with open(f'/proc/{pid}/task/{pid}/children') as listing:
            return [int(child) for child in listing.read().split()]
    except OSError:
        return []


async def _drain_until(viewer, accept, timeout=15):
    async def pull():
        while True:
            item = await viewer.outbox.get()
            picked = accept(item)
            if picked is not None:
                return picked

    return await asyncio.wait_for(pull(), timeout)


async def _next_message(viewer, kind, timeout=15):
    """Return the next JSON message of the given type, discarding anything else."""

    def accept(item):
        if isinstance(item, dict) and item.get('type') == kind:
            return item
        return None

    return await _drain_until(viewer, accept, timeout)


async def _next_frame(viewer, timeout=15):
    """Return (header, jpeg bytes) of the next binary frame: 4-byte length, JSON, image."""

    def accept(item):
        if not isinstance(item, (bytes, bytearray)):
            return None
        header_size = struct.unpack('>I', item[:4])[0]
        return json.loads(item[4 : 4 + header_size]), bytes(item[4 + header_size :])

    return await _drain_until(viewer, accept, timeout)


async def _retry(probe, done, attempts, pause):
    """Call probe() up to `attempts` times until done(result); return the last result."""
    result = None
    for _ in range(attempts):
        result = await probe()
        if done(result):
            break
        await asyncio.sleep(pause)
    return result


def _expect_profile_free_of(profile, secret):
    for folder, _, file_names in os.walk(profile):
        for file_name in file_names:
            try:
                with open(os.path.join(folder, file_name), 'rb') as stored:
                    assert secret not in stored.read(), file_name
            except OSError:
                pass


def _process_alive(pid):
    status_path = f'/proc/{pid}/status'
    if not os.path.exists(status_path):
        return False
    with open(status_path) as status:
        return 'zombie' not in status.read()


def test_real_browser_end_to_end(tmp_path) -> None:
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _StaticPage)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    site_url = f'http://127.0.0.1:{server.server_address[1]}/'

    async def scenario() -> None:
        deps = bp.PanelDeps(
            state_dir=lambda: tmp_path,
            naota_port=lambda: 1,
            vault=lambda: None,
            ui_lang=lambda: 'vi',
        )
        panel = bp.BrowserPanel(deps)
        viewer = bp.Viewer(brain_root=str(tmp_path / 'brain'))

        async def send(**message):
            await panel.handle(viewer, message)

        async def evaluate(tab, params):
            return await panel._run.conn.call('Runtime.evaluate', params, session=tab.session)

        await panel.connect(viewer)
        hello = await _next_message(viewer, 'hello')
        assert hello['max_tabs'] == bp.max_tabs()
        # Naota owns the first tab, which is where the dashboard shows its start page.
        assert [tab_info['own'] for tab_info in hello['tabs']] == [True]

        browser_proc = panel._run.proc
        browser_pid = browser_proc.pid
        profile = panel._run.profile
        if os.name == 'nt':
            # On Windows DevTools listens on a port; without the job object a crashed
            # Naota would leave the browser running on its own.
            assert panel._run.job, 'the browser runs inside a Windows job object'
        try:
            await send(type='resize', w=800, h=600, dpr=1, mode='desktop')
            await send(type='navigate', url=site_url)

            async def active_tab():
                return panel._tabs.get(panel._active)

            await _retry(
                active_tab, lambda tab: tab and tab.title == 'Smoke' and not tab.loading, 60, 0.25
            )
            header, jpeg = await _next_frame(viewer)
            assert jpeg[:2] == b'\xff\xd8' and header['w'] and header['tab'] == panel._active
            await send(type='ack', seq=header['seq'])

            # Click into the field, type with a typo, fix it, keep typing.
            for button_state in ('down', 'up'):
                await send(type='mouse', kind=button_state, x=50, y=30, button='left')
            await send(type='text', text='Quý ơii')
            await send(type='backspace', count=1)
            await send(type='text', text=' đây')
            page_tab = panel._tabs[panel._active]

            async def field_value():
                reply = await evaluate(
                    page_tab,
                    {'expression': "document.getElementById('f').value", 'returnByValue': True},
                )
                return (reply.get('result') or {}).get('value')

            typed = await _retry(field_value, lambda value: value == TYPED_RESULT, 40, 0.1)
            assert typed == TYPED_RESULT

            cookie = {
                'name': 'smoke_sid',
                'value': COOKIE_SECRET,
                'url': site_url,
                'expires': 4102444800,
            }
            await panel._run.conn.call(
                'Storage.setCookies',
                {'browserContextId': panel._run.context, 'cookies': [cookie]},
            )
            assert any(item['name'] == 'smoke_sid' for item in await panel._context_cookies())
            # Give Chromium time to flush anything it would write to disk.
            await asyncio.sleep(1.5)
            _expect_profile_free_of(profile, COOKIE_SECRET.encode())

            await send(type='navigate', url='file:///etc/passwd')
            refusal = await _next_message(viewer, 'error')
            assert refusal['code'] == 'bad_url'

            # A blank window the page opens itself (say, a printed receipt) belongs to the
            # site, not to Naota, so no start page may be drawn over it.
            page_tab = panel._tabs[panel._active]
            await evaluate(
                page_tab,
                {
                    'expression': "window.open('').document.write('<h1>Receipt</h1>')",
                    'userGesture': True,
                },
            )

            async def opened_popup():
                others = (item for item in panel._tabs.values() if item.id != page_tab.id)
                return next(others, None)

            popup = await _retry(opened_popup, lambda found: found, 40, 0.1)
            assert (
                popup is not None
                and popup.public()['own'] is False
                and page_tab.public()['own'] is True
            )

            # A tab the user opens is marked `own` from its very first nav message, so the
            # start page never flickers away and swallows what is being typed.
            while not viewer.outbox.empty():
                viewer.outbox.get_nowait()
            await send(type='tab_new')
            known_tabs = (page_tab.id, popup.id)
            nav = None
            for _ in range(40):
                nav = await _next_message(viewer, 'nav')
                if nav['tab'] not in known_tabs:
                    break
            assert nav['tab'] not in known_tabs and nav['own'] is True

            await send(type='tab_new')
            earlier_tab = panel._active
            await send(type='tab_new')
            latest_tab = panel._active
            await asyncio.sleep(1.0)
            assert earlier_tab != latest_tab and panel._active == latest_tab
        finally:
            await panel.stop('manual', save_back=False)

        assert panel._run is None and not profile.exists()
        if os.name == 'nt':
            assert browser_proc.poll() is not None  # the /proc checks below are Linux only
        for _ in range(20):
            if not _child_pids(browser_pid) and not os.path.exists(f'/proc/{browser_pid}/status'):
                break
            await asyncio.sleep(0.25)
        still_running = _process_alive(browser_pid)
        assert not still_running and not _child_pids(browser_pid)

    try:
        asyncio.run(scenario())
    finally:
        server.shutdown()
