"""Browser page (spec docs/dev/2026-12-trinh-duyet-tren-naota-spec.txt;
server/browser_panel.py, server/browser_downloads.py, server/routes/browser.py,
and the browser side of server/login_vault.py).

A real Chromium runs on the Naota machine and streams its picture to the
dashboard. Everything here runs without a browser and pins down: what the address
bar is allowed to open, the page size in each mode, the addresses a page can
never reach, the frame flow (only one frame on the wire at a time, and every
frame Chromium sends gets acked so the stream never stalls), handing cookies to
and from the Cookies vault, downloads that can only ever be deleted under
attachments/browser/, and every endpoint requiring a real dashboard sign-in.
test_browser_panel_smoke.py drives a real Chromium when one is installed.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import asyncio
import base64
import json
import os
import struct
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import browser_downloads as bd
import browser_panel as bp
import localefmt
import login_vault as lv
from routes import browser as rb

GOOGLE = bp.DEFAULT_SEARCH
DAY = 86400
DOWNLOAD_DAY = 'attachments/browser/2026-12-01'


# Address bar.


def test_address_bar_opens_sites_and_searches_the_rest() -> None:
    expected_urls = {
        'shopee.vn': 'https://shopee.vn',
        'banhang.shopee.vn/portal?x=1': 'https://banhang.shopee.vn/portal?x=1',
        'localhost:3000': 'http://localhost:3000',
        '192.168.1.5:8080/a': 'http://192.168.1.5:8080/a',
        'https://a.vn/x': 'https://a.vn/x',
        'about:blank': 'about:blank',
    }
    for typed, url in expected_urls.items():
        assert bp.normalize_address(typed, GOOGLE) == url
    search_url = bp.normalize_address('giá vàng hôm nay', GOOGLE)
    assert (
        search_url.startswith('https://www.google.com/search?q=')
        and 'gi%C3%A1+v%C3%A0ng' in search_url
    )
    assert bp.normalize_address('', GOOGLE) == ''


def test_address_bar_refuses_schemes_that_reach_the_server_or_run_script() -> None:
    refused = (
        'file:///etc/passwd',
        'javascript:alert(1)',
        'chrome://settings',
        'data:text/html,<b>x</b>',
        'view-source:https://a.vn',
        'ftp://a.vn/x',
        'http://',
        'x' * (bp.MAX_URL + 1),
    )
    for typed in refused:
        assert bp.normalize_address(typed, GOOGLE) == '', typed


def test_search_engine_comes_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv('NAOTA_BROWSER_SEARCH', 'https://duckduckgo.com/?q=%s')
    assert bp.search_template() == 'https://duckduckgo.com/?q=%s'
    # Not http(s), or no %s placeholder: the default engine stays.
    monkeypatch.setenv('NAOTA_BROWSER_SEARCH', 'file:///x?%s')
    assert bp.search_template() == GOOGLE
    monkeypatch.setenv('NAOTA_BROWSER_SEARCH', 'https://no-placeholder.example/')
    assert bp.search_template() == GOOGLE


def test_limits_from_the_environment(monkeypatch) -> None:
    assert bp.max_tabs() == 6 and bp.idle_minutes() == 10
    monkeypatch.setenv('NAOTA_BROWSER_MAX_TABS', '99')
    monkeypatch.setenv('NAOTA_BROWSER_IDLE_MIN', 'abc')
    assert 1 <= bp.max_tabs() < 99 and bp.idle_minutes() == 10
    monkeypatch.setenv('NAOTA_BROWSER', '0')
    assert not bp.enabled()


# Page size in each mode.


def test_viewport_desktop_phone_and_mobile_modes() -> None:
    assert bp.viewport_for(1200, 700, 2, 'desktop', False) == {
        'width': 1200,
        'height': 700,
        'deviceScaleFactor': 1,
        'mobile': False,
    }
    # A phone asking for the desktop site gets a desktop-wide page, scaled to its shape.
    phone_desktop = bp.viewport_for(390, 700, 3, 'desktop', True)
    assert (
        phone_desktop['width'] == bp.PHONE_DESKTOP_WIDTH
        and not phone_desktop['mobile']
        and phone_desktop['deviceScaleFactor'] == 1
    )
    assert abs(phone_desktop['height'] - bp.PHONE_DESKTOP_WIDTH * 700 / 390) < 2
    assert bp.viewport_for(390, 700, 3, 'mobile', True) == {
        'width': 390,
        'height': 700,
        'deviceScaleFactor': 2.0,
        'mobile': True,
    }
    assert bp.viewport_for(1200, 700, 1, 'mobile', False)['width'] == 412
    nonsense = bp.viewport_for('x', None, -5, 'desktop', False)
    assert nonsense['width'] == 1280 and nonsense['height'] == 800
    assert bp.viewport_for(99999, 1, 1, 'desktop', False)['width'] == 3840


# Addresses a page may never reach.


def test_pages_cannot_reach_naota_or_cloud_metadata() -> None:
    rules = bp.block_patterns(8765)
    patterns = [rule['urlPattern'] for rule in rules]
    for naota_address in ('*://127.*:8765/*', '*://localhost:8765/*', '*://*:8765/*'):
        assert naota_address in patterns
    assert '*://169.254.169.254/*' in patterns and '*://metadata.google.internal/*' in patterns
    assert all(rule['requestStage'] == 'Request' for rule in rules)
    assert not any(':3000' in pattern for pattern in patterns)
    # Naota on 443 must not block every https site.
    assert '*://*:443/*' not in [rule['urlPattern'] for rule in bp.block_patterns(443)]


# Frames.


def split_packet(packet: bytes):
    """A frame packet is a 4-byte big-endian header length, the JSON header, then the JPEG."""
    header_len = struct.unpack('>I', packet[:4])[0]
    return json.loads(packet[4 : 4 + header_len]), packet[4 + header_len :]


def test_frame_packet_round_trips() -> None:
    header, jpeg = split_packet(bp.frame_packet({'seq': 3, 'tab': 't1', 'w': 800}, b'\xff\xd8JPEG'))
    assert header == {'seq': 3, 'tab': 't1', 'w': 800} and jpeg == b'\xff\xd8JPEG'


class FakeConn:
    """Records every DevTools call and answers each with an empty result."""

    def __init__(self) -> None:
        self.calls = []

    async def call_quiet(self, method, params=None, session=''):
        self.calls.append((method, (params or {}).get('sessionId'), session))
        return {}

    async def call(self, method, params=None, session=''):
        return await self.call_quiet(method, params, session)

    def acks(self):
        return [
            frame_id for method, frame_id, _ in self.calls if method == 'Page.screencastFrameAck'
        ]

    def methods(self):
        return [method for method, _, _ in self.calls]


def fake_run(conn, tmp_path, **extra):
    return bp._Run(
        proc=None,
        conn=conn,
        context='ctx',
        profile=tmp_path,
        download_dir=tmp_path,
        kind='test',
        agents={},
        **extra,
    )


def panel_showing_one_tab(tmp_path):
    """A panel with one casting tab 't1' on screen and one viewer attached."""
    panel = bp.BrowserPanel(bp.PanelDeps(state_dir=lambda: tmp_path, naota_port=lambda: 8765))
    conn = FakeConn()
    panel._run = fake_run(conn, tmp_path)
    tab = bp.Tab(id='t1', session='S1', casting=True)
    panel._tabs = {'t1': tab}
    panel._active = 't1'
    viewer = bp.Viewer()
    panel._viewer = viewer
    return panel, conn, tab, viewer


def screencast_frame(frame_id):
    return {
        'sessionId': frame_id,
        'data': base64.b64encode(b'jpg%d' % frame_id).decode(),
        'metadata': {'deviceWidth': 800, 'deviceHeight': 600, 'offsetTop': 0, 'pageScaleFactor': 1},
    }


def take_outbox(viewer):
    taken = []
    while not viewer.outbox.empty():
        taken.append(viewer.outbox.get_nowait())
    return taken


def test_one_frame_in_flight_newest_waits_and_every_frame_is_acked(tmp_path) -> None:
    async def scenario() -> None:
        panel, conn, tab, viewer = panel_showing_one_tab(tmp_path)
        # Frame 1 goes straight out to the dashboard.
        assert panel._on_frame(tab, screencast_frame(1)) is None
        sent = take_outbox(viewer)
        assert (
            len(sent) == 1
            and split_packet(sent[0])[0]['seq'] == 1
            and split_packet(sent[0])[1] == b'jpg1'
        )
        # Frame 2 is held, because only one frame travels at a time.
        assert panel._on_frame(tab, screencast_frame(2)) is None
        # Frame 3 replaces the held frame 2, which is acked to Chromium straight away.
        await panel._on_frame(tab, screencast_frame(3))
        assert conn.acks() == [2] and not take_outbox(viewer)
        # The dashboard has drawn frame 1: ack it and send frame 3.
        await panel._ack(1)
        assert conn.acks() == [2, 1]
        sent = take_outbox(viewer)
        assert (
            len(sent) == 1
            and split_packet(sent[0])[1] == b'jpg3'
            and split_packet(sent[0])[0]['seq'] == 2
        )
        # An old or made-up sequence number changes nothing.
        await panel._ack(99)
        assert conn.acks() == [2, 1]
        await panel._ack(2)
        assert conn.acks() == [2, 1, 3] and panel._cast.pending is None and panel._cast.held is None

    asyncio.run(scenario())


def test_held_frame_of_a_tab_no_longer_shown_is_acked_not_sent(
    tmp_path,
) -> None:
    async def scenario() -> None:
        panel, conn, tab, viewer = panel_showing_one_tab(tmp_path)
        panel._on_frame(tab, screencast_frame(1))
        panel._on_frame(tab, screencast_frame(2))
        take_outbox(viewer)
        panel._active = 't2'  # the owner moved to another tab in the meantime
        await panel._ack(1)
        assert conn.acks() == [1, 2] and not take_outbox(viewer)

    asyncio.run(scenario())


def test_frames_nobody_wants_are_acked_and_the_stream_stops(tmp_path) -> None:
    async def scenario() -> None:
        panel, conn, tab, viewer = panel_showing_one_tab(tmp_path)
        viewer.paused = True  # the dashboard is hidden
        await panel._on_frame(tab, screencast_frame(7))
        assert conn.acks() == [7] and not take_outbox(viewer)
        panel._viewer = None
        viewer.paused = False
        await panel._on_frame(tab, screencast_frame(8))
        assert (
            conn.acks() == [7, 8]
            and ('Page.stopScreencast', None, 'S1') in conn.calls
            and not tab.casting
        )

    asyncio.run(scenario())


def test_a_viewer_that_stops_reading_is_dropped() -> None:
    viewer = bp.Viewer()
    for number in range(400):
        viewer.send({'i': number})
    assert viewer.gone and viewer.outbox.qsize() <= 302


# User agent.


def test_user_agent_does_not_say_headless() -> None:
    agents = bp.user_agents(
        'Mozilla/5.0 (X11; Linux x86_64) HeadlessChrome/131.0.6778.33 Safari/537.36',
        'HeadlessChrome/131.0.6778.33',
        'linux',
    )
    desktop_ua = agents['desktop'][0]
    assert 'Headless' not in desktop_ua and 'Chrome/131' in desktop_ua
    assert 'Android' in agents['mobile'][0] and agents['mobile'][1]['mobile'] is True
    assert bp.accept_language('vi') == 'vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7'
    assert bp.accept_language('en') == 'en-US,en;q=0.9'


# Cookies to and from the vault.


def test_site_of_groups_hosts_into_one_sign_in() -> None:
    expected_sites = {
        'banhang.shopee.vn': 'shopee.vn',
        '.shopee.vn': 'shopee.vn',
        'shop.abc.com.vn': 'abc.com.vn',
        'www.bbc.co.uk': 'bbc.co.uk',
        'a.b.example.com': 'example.com',
    }
    for host, site in expected_sites.items():
        assert lv.site_of(host) == site
    assert lv.site_of('127.0.0.1') == '127.0.0.1' and lv.site_of('localhost') == 'localhost'


def test_cookies_from_the_browser_skip_expired_and_partitioned() -> None:
    now = time.time()
    from_chromium = [
        {
            'name': 'sid',
            'value': 'v1',
            'domain': '.shopee.vn',
            'path': '/',
            'expires': now + 3600,
            'httpOnly': True,
            'secure': True,
            'session': False,
            'sameSite': 'None',
            'size': 5,
            'priority': 'Medium',
        },
        {
            'name': 'old',
            'value': 'x',
            'domain': 'shopee.vn',
            'path': '/',
            'expires': now - 10,
            'session': False,
        },
        {
            'name': 'embed',
            'value': 'y',
            'domain': 'ads.example',
            'path': '/',
            'expires': -1,
            'session': True,
            'partitionKey': {'topLevelSite': 'https://shopee.vn'},
        },
        {
            'name': 'tmp',
            'value': 'z',
            'domain': 'banhang.shopee.vn',
            'path': '/a',
            'expires': -1,
            'session': True,
        },
    ]
    kept = lv.from_browser(from_chromium, now)
    assert sorted(cookie['name'] for cookie in kept) == ['sid', 'tmp']
    assert all('size' not in cookie and 'priority' not in cookie for cookie in kept)
    assert lv.sites_of(kept) == ['shopee.vn']


def test_cookies_to_the_browser_keep_host_only_cookies_host_only() -> None:
    domain_cookie, host_only_cookie = lv.to_browser(
        [
            {
                'name': 'a',
                'value': '1',
                'domain': '.shopee.vn',
                'path': '/',
                'expires': time.time() + 99,
                'secure': True,
                'httpOnly': True,
                'sameSite': 'None',
            },
            {
                'name': 'b',
                'value': '2',
                'domain': 'banhang.shopee.vn',
                'path': '/x',
                'expires': -1,
                'sameSite': 'None',
            },
        ]
    )
    assert (
        domain_cookie['domain'] == '.shopee.vn'
        and 'url' not in domain_cookie
        and domain_cookie['expires'] > 0
    )
    assert (
        host_only_cookie['url'] == 'https://banhang.shopee.vn/x'
        and 'domain' not in host_only_cookie
        and 'expires' not in host_only_cookie
    )
    # Chromium refuses SameSite=None without Secure, so it becomes Lax.
    assert host_only_cookie['sameSite'] == 'Lax'


def new_vault(tmp_path):
    return lv.LoginVault(lv.LoginVaultDeps(state_dir=lambda: tmp_path, has_session=lambda r: True))


def test_saving_from_the_browser_creates_and_updates_a_sign_in(tmp_path) -> None:
    vault = new_vault(tmp_path)
    cookies = lv.from_browser(
        [
            {
                'name': 'sid',
                'value': 'SECRET',
                'domain': '.shopee.vn',
                'path': '/',
                'expires': time.time() + 3600,
                'session': False,
                'secure': True,
            }
        ]
    )
    created = vault.create_from_cookies('', cookies, 'https://banhang.shopee.vn/')
    assert (
        created['name'] == 'shopee.vn'
        and created['count'] == 1
        and 'SECRET' not in json.dumps(created)
    )
    assert 'SECRET' not in vault.store.get(created['id'])['cookies_enc']
    with_second_cookie = cookies + lv.from_browser(
        [{'name': 'two', 'value': '2', 'domain': 'shopee.vn', 'path': '/', 'session': True}]
    )
    updated = vault.replace_from_cookies(created['id'], with_second_cookie)
    assert updated['count'] == 2 and updated['id'] == created['id']
    with pytest.raises(lv.VaultError):
        vault.create_from_cookies('x', [])  # nothing is signed in yet
    with pytest.raises(lv.VaultError):
        vault.replace_from_cookies('nope', cookies)
    vault.store.close()


def test_preload_picks_one_sign_in_per_site_even_when_the_ai_switch_is_off(
    tmp_path,
) -> None:
    vault = new_vault(tmp_path)
    cookies = lv.from_browser(
        [{'name': 'sid', 'value': '1', 'domain': '.shopee.vn', 'path': '/', 'session': True}]
    )
    working = vault.create_from_cookies('A', cookies)
    expired = vault.create_from_cookies('B', cookies)
    vault.store.update(working['id'], status='ok', allow_ai=0)
    vault.store.update(expired['id'], status='expired')
    picked = vault.pick_per_site()
    assert list(picked) == ['shopee.vn'] and picked['shopee.vn'][0]['id'] == working['id']
    vault.store.close()


class JarConn(FakeConn):
    """A fake browser holding a cookie jar: Storage.setCookies writes into it and
    Storage.getCookies reads it back."""

    def __init__(self) -> None:
        super().__init__()
        self.jar = []

    async def call_quiet(self, method, params=None, session=''):
        if method == 'Storage.setCookies':
            for incoming in params['cookies']:
                domain = incoming.get('domain') or incoming['url'].split('/')[2]
                self.jar = [
                    cookie
                    for cookie in self.jar
                    if (cookie['name'], cookie['domain']) != (incoming['name'], domain)
                ]
                self.jar.append(
                    {
                        'name': incoming['name'],
                        'value': incoming['value'],
                        'domain': domain,
                        'path': incoming.get('path', '/'),
                        'session': True,
                        'secure': incoming.get('secure', False),
                    }
                )
            return {}
        if method == 'Storage.getCookies':
            return {'cookies': [dict(cookie) for cookie in self.jar]}
        return await super().call_quiet(method, params, session)


def session_cookie(name, value, domain):
    return {
        'name': name,
        'value': value,
        'domain': domain,
        'path': '/',
        'session': True,
        'secure': True,
    }


def stored_values(vault, login_id):
    """{(name, domain): value} of the cookies a sign-in holds, decrypted."""
    return {
        (cookie['name'], cookie['domain']): cookie['value']
        for cookie in lv._decrypt(vault.store.get(login_id)['cookies_enc'])
    }


def test_each_site_gets_only_its_own_sign_in_and_saving_back_keeps_the_other_sites(
    tmp_path,
) -> None:
    """Shop 1 holds shopee.vn; Shop 2 holds shopee.vn and zalo.me. Shopee comes
    from Shop 1, so Shop 2's Shopee cookie must stay out of the browser. Saving
    back must not hand Shop 2's session to Shop 1, nor take from Shop 2 the site
    it was not picked for."""
    vault = new_vault(tmp_path)
    shop_one = vault.create_from_cookies(
        'Shop 1', lv.from_browser([session_cookie('SPC_EC', 'SHOP1', '.shopee.vn')])
    )
    shop_two = vault.create_from_cookies(
        'Shop 2',
        lv.from_browser(
            [
                session_cookie('SPC_EC', 'SHOP2', '.shopee.vn'),
                session_cookie('zpw', 'Z2', '.zalo.me'),
            ]
        ),
    )
    vault.store.update(shop_one['id'], status='ok')
    panel = bp.BrowserPanel(
        bp.PanelDeps(state_dir=lambda: tmp_path, naota_port=lambda: 8765, vault=lambda: vault)
    )
    conn = JarConn()
    panel._run = fake_run(conn, tmp_path)
    asyncio.run(panel._preload_logins())
    browser_jar = {(cookie['name'], cookie['domain']): cookie['value'] for cookie in conn.jar}
    assert browser_jar == {('SPC_EC', '.shopee.vn'): 'SHOP1', ('zpw', '.zalo.me'): 'Z2'}
    assert (
        panel._site_login['shopee.vn']['id'] == shop_one['id']
        and panel._site_login['zalo.me']['id'] == shop_two['id']
    )

    panel._site_state = {'shopee.vn': 'in', 'zalo.me': 'in'}  # both sites used while signed in
    for cookie in conn.jar:
        cookie['value'] += '-renewed'
    assert asyncio.run(panel._save_back()) == 2
    assert stored_values(vault, shop_one['id']) == {('SPC_EC', '.shopee.vn'): 'SHOP1-renewed'}
    assert stored_values(vault, shop_two['id']) == {
        ('SPC_EC', '.shopee.vn'): 'SHOP2',
        ('zpw', '.zalo.me'): 'Z2-renewed',
    }

    shop_two_after_update = {
        ('SPC_EC', '.shopee.vn'): 'SHOP2',
        ('zpw', '.zalo.me'): 'Z3',
    }
    vault.replace_from_cookies(
        shop_two['id'], lv.from_browser([session_cookie('zpw', 'Z3', '.zalo.me')]), {'zalo.me'}
    )
    assert stored_values(vault, shop_two['id']) == shop_two_after_update
    assert vault.store.get(shop_two['id'])['count'] == 2
    with pytest.raises(lv.VaultError):
        vault.replace_from_cookies(shop_two['id'], [], {'shopee.vn'})
    assert stored_values(vault, shop_two['id']) == shop_two_after_update
    vault.store.close()


def test_a_merge_over_the_cookie_limit_never_drops_another_sites_cookies(
    tmp_path,
) -> None:
    """A sign-in that is nearly full: Update refuses with a clear reason, and the
    save on stop keeps the stored copy instead of trimming cookies of a site the
    owner did not pick."""
    vault = new_vault(tmp_path)
    filler = [session_cookie(f'c{n}', 'v', '.big.vn') for n in range(lv.MAX_COOKIES - 10)]
    nearly_full = vault.create_from_cookies(
        'Big', lv.from_browser(filler + [session_cookie('sid', 'OLD', '.shopee.vn')])
    )
    stored_before = stored_values(vault, nearly_full['id'])
    fresh = lv.from_browser([session_cookie(f's{n}', 'NEW', '.shopee.vn') for n in range(20)])
    with pytest.raises(lv.VaultError) as refusal:
        vault.replace_from_cookies(nearly_full['id'], fresh, {'shopee.vn'})
    assert str(lv.MAX_COOKIES) in str(refusal.value)
    assert vault.save_browser_cookies(nearly_full['id'], fresh, {'shopee.vn'}) is False
    assert stored_values(vault, nearly_full['id']) == stored_before
    # Under the limit, the save goes through.
    assert vault.save_browser_cookies(nearly_full['id'], fresh[:5], {'shopee.vn'}) is True
    stored_after = stored_values(vault, nearly_full['id'])
    assert len(stored_after) == lv.MAX_COOKIES - 5 and stored_after[('s0', '.shopee.vn')] == 'NEW'
    assert ('sid', '.shopee.vn') not in stored_after and stored_after[('c0', '.big.vn')] == 'v'
    vault.store.close()


class ExitedProcess:
    """A launched browser that has already exited (poll returns 0)."""

    pid = 4242

    def __init__(self, argv, **kw) -> None:
        self.argv = argv
        self.kw = kw

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return 0


def pretend_windows_with_jobs(monkeypatch, job_for_proc, closed_jobs):
    import winproc

    monkeypatch.setattr(bp, '_windows', lambda: True)
    monkeypatch.setattr(winproc, 'job_kill_on_close', job_for_proc)
    monkeypatch.setattr(winproc, 'close_job', lambda job: closed_jobs.append(job))
    monkeypatch.setattr(bp.BrowserPanel, '_kill', staticmethod(lambda proc: None))
    return winproc


def test_on_windows_the_browser_sits_in_a_job_that_dies_with_naota(tmp_path, monkeypatch) -> None:
    """On Windows there is no DevTools pipe to close when Naota crashes, so the
    browser is put in a Job object, and every way the browser can stop (a failed
    start, a normal stop) closes that job."""
    launched = []
    closed_jobs = []
    winproc = pretend_windows_with_jobs(monkeypatch, lambda proc: ('JOB', proc), closed_jobs)
    monkeypatch.setattr(
        bp.subprocess,
        'Popen',
        lambda argv, **kw: launched.append(ExitedProcess(argv, **kw)) or launched[-1],
    )
    panel = bp.BrowserPanel(bp.PanelDeps(state_dir=lambda: tmp_path, naota_port=lambda: 8765))
    proc, profile, downloads, pipe_fds, job = panel._spawn('/opt/chrome/chrome')
    assert pipe_fds is None and job == ('JOB', proc) and '--remote-debugging-port=0' in proc.argv
    assert proc.kw['creationflags'] & winproc.CREATE_NEW_PROCESS_GROUP
    panel._discard(proc, profile, downloads, job)  # the start failed
    assert closed_jobs == [job] and not profile.exists() and not downloads.exists()

    class ClosableConn:
        async def close(self) -> None:
            pass

    _, profile, downloads, _, job = panel._spawn('/opt/chrome/chrome')
    run = bp._Run(
        proc=launched[-1],
        conn=ClosableConn(),
        context='ctx',
        profile=profile,
        download_dir=downloads,
        kind='test',
        agents={},
        job=job,
    )
    panel._run = run
    asyncio.run(panel._teardown(run))  # an ordinary stop
    assert closed_jobs[-1] == job and panel._run is None and not profile.exists()


def test_on_windows_a_start_that_fails_before_devtools_is_worded_and_cleaned_up(
    tmp_path, monkeypatch
) -> None:
    """On Windows the wait for DevToolsActivePort is timed by the clock (a cold
    first start took over ten seconds on a CI runner). A browser that exits
    early, or never writes the port, must end as a worded start_failed carrying
    its stderr, with the job closed and its folders removed. Never a bare
    CdpError, and the reason is in the owner's language."""
    closed_jobs = []
    pretend_windows_with_jobs(monkeypatch, lambda proc: 'JOB', closed_jobs)
    panel = bp.BrowserPanel(bp.PanelDeps(state_dir=lambda: tmp_path, naota_port=lambda: 8765))

    class StillRunningProcess(ExitedProcess):
        def poll(self) -> None:
            return

    # (process kind, seconds to wait for DevTools, language, words in the error)
    cases = (
        (ExitedProcess, 30, 'en', 'exited while starting'),
        (StillRunningProcess, 0.3, 'en', 'no DevTools port'),
        (ExitedProcess, 30, 'vi', 'tự tắt khi đang bật'),
        (StillRunningProcess, 0.3, 'vi', 'chưa mở cổng DevTools'),
    )
    for process_class, devtools_wait_s, language, expected_words in cases:

        def popen_writing_stderr(argv, _cls=process_class, **kw):
            Path(kw['stderr'].name).parent.joinpath('stderr.txt').write_text(
                "GPU process isn't usable", 'utf-8'
            )
            return _cls(argv, **kw)

        monkeypatch.setattr(bp.subprocess, 'Popen', popen_writing_stderr)
        monkeypatch.setattr(bp, 'DEVTOOLS_WAIT_S', devtools_wait_s)
        closed_jobs.clear()
        started_at = time.monotonic()
        language_token = localefmt.dat_ngon_ngu_yeu_cau(language)
        try:
            with pytest.raises(bp.PanelError) as failure:
                asyncio.run(panel._launch('/opt/chrome/chrome', 'test'))
        finally:
            localefmt.bo_ngon_ngu_yeu_cau(language_token)
        message = str(failure.value)
        assert failure.value.code == 'start_failed' and expected_words in message, message
        assert "GPU process isn't usable" in message
        assert closed_jobs == ['JOB'] and time.monotonic() - started_at < 5
        leftover_dirs = [
            path
            for path in tmp_path.rglob('*')
            if path.is_dir() and path.name.startswith(('profile-', 'downloads-'))
        ]
        assert not leftover_dirs, leftover_dirs


def test_the_job_helpers_do_nothing_off_windows() -> None:
    import winproc

    if os.name == 'nt':
        pytest.skip('test_winproc_job.py runs the real job on Windows')
    assert winproc.job_kill_on_close(object()) is None
    winproc.close_job(None)
    winproc.close_job(12345)


class SlowNavConn(FakeConn):
    """Page.navigate only answers once `release` is set, like a slow site."""

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()

    async def call(self, method, params=None, session=''):
        if method == 'Page.navigate':
            await self.release.wait()
            return {'errorText': 'net::ERR_NAME_NOT_RESOLVED'}
        return await super().call(method, params, session)


def test_a_slow_page_load_does_not_hold_up_the_next_packets(tmp_path) -> None:
    async def scenario():
        panel, _, _, viewer = panel_showing_one_tab(tmp_path)
        conn = SlowNavConn()
        panel._run.conn = conn
        await asyncio.wait_for(panel.handle(viewer, {'type': 'navigate', 'url': 'shopee.vn'}), 1)
        # Stop is handled right away even though the navigation has not answered.
        await asyncio.wait_for(panel.handle(viewer, {'type': 'stop'}), 1)
        assert 'Page.stopLoading' in conn.methods()
        conn.release.set()
        await asyncio.gather(*panel._nav_tasks)
        return [
            item
            for item in take_outbox(viewer)
            if isinstance(item, dict) and item.get('type') == 'notice'
        ]

    notices = asyncio.run(scenario())
    assert len(notices) == 1 and 'net::ERR_NAME_NOT_RESOLVED' in notices[0]['message']
    # The raw error is wrapped in a sentence, not shown bare.
    assert notices[0]['message'] != 'net::ERR_NAME_NOT_RESOLVED'


# Downloads.


def brain_with_downloads(tmp_path):
    """A brain with three downloads (one 40 days old, one used by a note) plus
    files outside the downloads folder that must never be touched."""
    root = tmp_path / 'brain'
    day_folder = root / DOWNLOAD_DAY
    day_folder.mkdir(parents=True)
    old_csv = day_folder / 'old.csv'
    old_csv.write_text('a,b\n')
    os.utime(old_csv, (time.time() - 40 * DAY,) * 2)
    (day_folder / 'new.pdf').write_bytes(b'%PDF')
    (day_folder / 'used.png').write_bytes(b'png')
    (root / 'notes').mkdir()
    (root / 'notes' / 'n.md').write_text('Xem ![[used.png]]\n', encoding='utf-8')
    (root / 'attachments' / 'keep.txt').write_text('not a download')
    return root


def test_downloads_listing_marks_files_a_note_uses(tmp_path) -> None:
    root = brain_with_downloads(tmp_path)
    listing = bd.listing(root)
    by_name = {entry['name']: entry for entry in listing['files']}
    assert set(by_name) == {'old.csv', 'new.pdf', 'used.png'} and listing['scan_complete']
    assert by_name['used.png']['in_use'] and not by_name['new.pdf']['in_use']
    assert by_name['old.csv']['path'] == f'{DOWNLOAD_DAY}/old.csv'
    assert bd.downloads_dir(root) == root / 'attachments' / 'browser'


def test_cleanup_plans_by_age_keeps_files_in_use_and_only_narrows(tmp_path) -> None:
    root = brain_with_downloads(tmp_path)
    plan = bd.cleanup(root, 30)  # only a plan unless told otherwise
    assert [entry['name'] for entry in plan['files']] == ['old.csv'] and 'deleted' not in plan
    assert (root / f'{DOWNLOAD_DAY}/old.csv').exists()
    everything = bd.cleanup(root, 0)
    assert (
        sorted(entry['name'] for entry in everything['files']) == ['new.pdf', 'old.csv']
        and everything['kept_in_use'] == 1
    )
    # `only` can narrow the plan but never widen it.
    result = bd.cleanup(root, 0, dry_run=False, only=[f'{DOWNLOAD_DAY}/old.csv'])
    assert result['deleted'] == 1
    assert not (root / f'{DOWNLOAD_DAY}/old.csv').exists()
    assert (root / f'{DOWNLOAD_DAY}/new.pdf').exists()
    assert (root / f'{DOWNLOAD_DAY}/used.png').exists()


def test_delete_refuses_anything_outside_the_downloads_folder(tmp_path) -> None:
    root = brain_with_downloads(tmp_path)
    secret = tmp_path / 'secret.txt'
    secret.write_text('x')
    (root / DOWNLOAD_DAY / 'link.txt').symlink_to(secret)
    must_refuse = [
        'attachments/keep.txt',
        '../secret.txt',
        str(secret),
        'attachments/browser/../keep.txt',
        f'{DOWNLOAD_DAY}/link.txt',
        'notes/n.md',
    ]
    result = bd.delete_paths(root, must_refuse + [f'{DOWNLOAD_DAY}/new.pdf'])
    assert result['deleted'] == [f'{DOWNLOAD_DAY}/new.pdf']
    assert len(result['refused']) == 6
    assert (
        secret.exists()
        and (root / 'attachments' / 'keep.txt').exists()
        and (root / 'notes/n.md').exists()
    )


def test_an_emptied_date_folder_goes_but_the_downloads_folder_stays(tmp_path) -> None:
    root = tmp_path / 'b'
    day_folder = root / 'attachments' / 'browser' / '2026-11-30'
    day_folder.mkdir(parents=True)
    (day_folder / 'x.bin').write_bytes(b'1')
    bd.delete_paths(root, ['attachments/browser/2026-11-30/x.bin'])
    assert not day_folder.exists() and (root / 'attachments' / 'browser').is_dir()


def test_download_names_are_safe_and_never_overwrite(tmp_path) -> None:
    assert bd.safe_name('../../etc/passwd') == 'passwd'
    assert bd.safe_name('a<b>:c"d|e?.txt') == 'a_b__c_d_e_.txt'
    assert bd.safe_name('..') == 'download' and bd.safe_name('.bashrc') == 'bashrc'
    long_name = 'x' * 400 + '.pdf'
    assert len(bd.safe_name(long_name)) <= bd.MAX_NAME and bd.safe_name(long_name).endswith('.pdf')
    (tmp_path / 'bao cao.csv').write_text('1')
    assert bd.unique_path(tmp_path, 'bao cao.csv').name == 'bao cao (1).csv'


def test_media_sweeper_keeps_the_downloads_folder(tmp_path) -> None:
    root = brain_with_downloads(tmp_path)
    kept = bd.kept_dirs(root)
    assert kept == [os.path.abspath(str(root / 'attachments' / 'browser')) + os.sep]
    assert 'browser_downloads.kept_dirs(' in (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
    import media_gc

    now = time.time()
    long_ago = now - 90 * DAY
    big_download = str(root / DOWNLOAD_DAY / 'old.csv')
    old_picture = str(root / 'attachments' / 'pic.png')
    swept = media_gc.plan_deletions(
        [(big_download, 500 * 1024 * 1024, long_ago), (old_picture, 10, long_ago)],
        now,
        30,
        300,
        giu_path=set(kept),
    )
    # Neither the age rule nor the size cap reaches a download.
    assert swept == [old_picture]


# Routes.


def browser_app(tmp_path, session):
    root = str(brain_with_downloads(tmp_path))
    deps = rb.BrowserDeps(
        has_session=lambda r: session,
        brain_root=lambda b: root,
        kept_files=lambda root: set(),
        state_dir=lambda: tmp_path,
        naota_port=lambda: 8765,
    )
    app = FastAPI()
    rb.register(app, deps)
    return TestClient(app)


def test_every_endpoint_needs_a_dashboard_sign_in(tmp_path) -> None:
    client = browser_app(tmp_path, session=False)
    endpoints = (
        ('get', '/browser/status', None),
        ('post', '/browser/close', {}),
        ('get', '/browser/save-login/preview', None),
        ('post', '/browser/save-login', {}),
        ('get', '/browser/downloads', None),
        ('post', '/browser/downloads/delete', {'paths': ['a']}),
        ('post', '/browser/downloads/cleanup', {}),
        ('post', '/browser/downloads/auto-clean', {}),
    )
    for method, url, body in endpoints:
        assert client.request(method.upper(), url, json=body).status_code == 401, url
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect('/ws/browser') as sock:
            sock.receive_text()
    assert closed.value.code == 1008


def test_downloads_routes_list_and_validate(tmp_path) -> None:
    client = browser_app(tmp_path, session=True)
    listing = client.get('/browser/downloads').json()
    assert (
        listing['ok'] and listing['folder'] == 'attachments/browser' and len(listing['files']) == 3
    )
    bad_requests = (
        ('/browser/downloads/cleanup', {'older_than_days': -1}),
        ('/browser/downloads/delete', {'paths': []}),
        ('/browser/downloads/auto-clean', {'days': 7}),
    )
    for url, body in bad_requests:
        assert client.post(url, json=body).status_code == 400
    plan = client.post('/browser/downloads/cleanup', json={'older_than_days': 30}).json()
    assert (
        plan['ok']
        and [entry['name'] for entry in plan['files']] == ['old.csv']
        and 'deleted' not in plan
    )


# Boundaries.


def test_the_ai_has_no_tool_for_this_browser() -> None:
    """Spec D2: the Browser page belongs to the owner. The AI keeps its own
    Playwright browser and only reaches sign-ins through the Cookies vault."""
    for name in ('mcp_hub.py', 'tools_registry.py'):
        source = Path(SERVER) / name
        if source.exists():
            assert 'browser_panel' not in source.read_text(encoding='utf-8'), name


def test_pipe_launch_uses_a_trampoline_not_preexec(tmp_path) -> None:
    import cdp_client

    argv, child_read, child_write, parent_read, parent_write = cdp_client.pipe_launch_args(
        '/bin/true', ['--headless']
    )
    try:
        assert argv[1:3] == ['-I', '-S'] and argv[-2:] == ['/bin/true', '--headless']
    finally:
        for fd in (child_read, child_write, parent_read, parent_write):
            os.close(fd)
    assert 'preexec_fn' not in (Path(SERVER) / 'browser_panel.py').read_text(encoding='utf-8')
