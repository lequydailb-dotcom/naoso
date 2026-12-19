"""Drives the browser page from end to end against a real Chromium.

Design: docs/dev/2026-12-trinh-duyet-tren-naota-spec.txt, section 9.

With no Chromium, Chrome or Edge on the machine (and none downloaded from the Tools page) the test
skips, so a runner without a browser stays green. The Windows CI job relies on the Chrome that ships
with windows-latest and counts a skip as a failure. With a browser around it checks: launch over the
pipe, frames arrive, Vietnamese typing lands exactly as typed, cookies of the private context never
reach the on-disk profile, and nothing is left running after stop.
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

EXPECTED_TEXT = 'Quý ơi đây'
SECRET = 'SMOKEVALUE'
PAGE_HTML = b''.join(
    [
        b'<!doctype html><html><head><meta charset="utf-8"><title>Smoke</title></head>',
        b'<body style="margin:0">',
        b'<input id="f" style="position:absolute;left:10px;top:10px;width:300px;height:40px">',
        b'</body></html>',
    ]
)


class OneFieldPage(http.server.BaseHTTPRequestHandler):
    """Answers every GET with the single-input page and logs nothing."""

    def log_message(self, *args) -> None:
        return None

    def do_GET(self) -> None:
        self.send_response(200)
        for header, value in (
            ('Content-Type', 'text/html; charset=utf-8'),
            ('Content-Length', str(len(PAGE_HTML))),
        ):
            self.send_header(header, value)
        self.end_headers()
        self.wfile.write(PAGE_HTML)


def children_of(pid: int) -> list:
    """Child pids from /proc (Linux); an empty list anywhere else."""
    try:
        with open(f'/proc/{pid}/task/{pid}/children') as fh:
            text = fh.read()
    except OSError:
        return []
    return [int(token) for token in text.split()]


def is_alive(pid):
    path = f'/proc/{pid}/status'
    if os.path.exists(path):
        with open(path) as fh:
            return 'zombie' not in fh.read()
    return False


def assert_secret_not_on_disk(profile, secret):
    for folder, _, names in os.walk(profile):
        for name in names:
            try:
                with open(os.path.join(folder, name), 'rb') as fh:
                    assert secret not in fh.read(), name
            except OSError:
                continue


async def take_first(viewer, pick, timeout=15):
    """Pop outbox items until pick(item) returns something other than None."""

    async def scan():
        while True:
            chosen = pick(await viewer.outbox.get())
            if chosen is not None:
                return chosen

    return await asyncio.wait_for(scan(), timeout)


async def wait_message(viewer, kind, timeout=15):
    """The next JSON message of type `kind`; everything before it is thrown away."""
    return await take_first(
        viewer,
        lambda item: item if isinstance(item, dict) and item.get('type') == kind else None,
        timeout,
    )


def split_frame(item):
    """A binary frame is a 4-byte length, a JSON header of that length, then the JPEG."""
    if not isinstance(item, (bytes, bytearray)):
        return None
    (size,) = struct.unpack('>I', item[:4])
    body = item[4:]
    return json.loads(body[:size]), bytes(body[size:])


async def wait_frame(viewer, timeout=15):
    return await take_first(viewer, split_frame, timeout)


async def poll(fetch, good, tries, delay):
    """Run fetch() at most `tries` times, stopping once good(value); give back the last value."""
    value = None
    for _ in range(tries):
        value = await fetch()
        if good(value):
            return value
        await asyncio.sleep(delay)
    return value


def test_real_browser_end_to_end(tmp_path) -> None:
    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), OneFieldPage)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = 'http://127.0.0.1:%d/' % httpd.server_address[1]

    async def drive() -> None:
        panel = bp.BrowserPanel(
            bp.PanelDeps(
                state_dir=lambda: tmp_path,
                naota_port=lambda: 1,
                vault=lambda: None,
                ui_lang=lambda: 'vi',
            )
        )
        viewer = bp.Viewer(brain_root=str(tmp_path / 'brain'))

        async def say(**msg):
            await panel.handle(viewer, msg)

        async def js(tab, params):
            return await panel._run.conn.call('Runtime.evaluate', params, session=tab.session)

        await panel.connect(viewer)
        hello = await wait_message(viewer, 'hello')
        assert hello['max_tabs'] == bp.max_tabs()
        # The first tab is Naota's own: the dashboard draws its start page there.
        assert [t['own'] for t in hello['tabs']] == [True]

        run_state = panel._run
        proc, pid, profile = run_state.proc, run_state.proc.pid, run_state.profile
        if os.name == 'nt':
            # On Windows DevTools sits on a port; without a job object a crashed Naota would
            # leave the browser alive by itself.
            assert run_state.job, 'the browser runs inside a Windows job object'
        try:
            await say(type='resize', w=800, h=600, dpr=1, mode='desktop')
            await say(type='navigate', url=url)

            async def current():
                return panel._tabs.get(panel._active)

            def loaded(tab):
                return tab and tab.title == 'Smoke' and not tab.loading

            await poll(current, loaded, 60, 0.25)
            header, jpeg = await wait_frame(viewer)
            assert jpeg[:2] == b'\xff\xd8' and header['w'] and header['tab'] == panel._active
            await say(type='ack', seq=header['seq'])

            # Click the input, type with one stray letter, delete it, carry on typing.
            await say(type='mouse', kind='down', x=50, y=30, button='left')
            await say(type='mouse', kind='up', x=50, y=30, button='left')
            for msg in (
                {'type': 'text', 'text': 'Quý ơii'},
                {'type': 'backspace', 'count': 1},
                {'type': 'text', 'text': ' đây'},
            ):
                await say(**msg)
            typing_tab = panel._tabs[panel._active]
            read_field = {'expression': "document.getElementById('f').value", 'returnByValue': True}

            async def field():
                answer = await js(typing_tab, read_field)
                return (answer.get('result') or {}).get('value')

            assert await poll(field, lambda v: v == EXPECTED_TEXT, 40, 0.1) == EXPECTED_TEXT

            await run_state.conn.call(
                'Storage.setCookies',
                {
                    'browserContextId': run_state.context,
                    'cookies': [
                        {'name': 'smoke_sid', 'value': SECRET, 'url': url, 'expires': 4102444800}
                    ],
                },
            )
            jar = await panel._context_cookies()
            assert 'smoke_sid' in [c['name'] for c in jar]
            await asyncio.sleep(1.5)  # let Chromium flush whatever it would write to disk
            assert_secret_not_on_disk(profile, SECRET.encode())

            await say(type='navigate', url='file:///etc/passwd')
            assert (await wait_message(viewer, 'error'))['code'] == 'bad_url'

            # A blank window the page opens on its own (a printed receipt, say) is the site's,
            # not Naota's, so no start page may cover it.
            opener = panel._tabs[panel._active]
            await js(
                opener,
                {
                    'expression': "window.open('').document.write('<h1>Receipt</h1>')",
                    'userGesture': True,
                },
            )

            async def popup_tab():
                for other in panel._tabs.values():
                    if other.id != opener.id:
                        return other
                return None

            popup = await poll(popup_tab, bool, 40, 0.1)
            assert popup is not None
            assert popup.public()['own'] is False
            assert opener.public()['own'] is True

            # A tab the user opens carries `own` from its very first nav message, so the start
            # page never blinks away and eats what is being typed.
            for _ in range(viewer.outbox.qsize()):
                viewer.outbox.get_nowait()  # drop what is queued so far
            await say(type='tab_new')
            seen = {opener.id, popup.id}
            for attempt in range(40):
                nav = await wait_message(viewer, 'nav')
                if nav['tab'] not in seen:
                    break
            assert nav['tab'] not in seen
            assert nav['own'] is True

            await say(type='tab_new')
            second_last = panel._active
            await say(type='tab_new')
            newest = panel._active
            await asyncio.sleep(1)
            assert second_last != newest
            assert panel._active == newest
        finally:
            await panel.stop('manual', save_back=False)

        assert panel._run is None
        assert not profile.exists()
        if os.name == 'nt':
            assert (
                proc.poll() is not None
            )  # the /proc checks that follow only mean something on Linux
        for attempt in range(20):
            if children_of(pid) or os.path.exists(f'/proc/{pid}/status'):
                await asyncio.sleep(0.25)
                continue
            break
        assert not is_alive(pid)
        assert not children_of(pid)

    try:
        asyncio.run(drive())
    finally:
        httpd.shutdown()
