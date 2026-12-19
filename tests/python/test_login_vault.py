"""Tests for the sign-in vault in server/login_vault.py.

An owner pastes the cookies of a site they are signed in to, and Naota reuses that sign-in to
read and watch pages behind it. What has to hold for that to be safe and usable:
- all four paste formats are understood;
- a cookie only ever goes to its own host, and each redirect hop is checked again;
- stored values are encrypted and never leave through the API or a tool;
- the routes demand a real dashboard session;
- an expired sign-in is reported in plain words.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import asyncio
import importlib.util
import json
import sqlite3
import sys
import time

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import login_vault as lv
import web_watch as ww

IN_A_MONTH = time.time() + 30 * 86400
YESTERDAY = time.time() - 86400

# Two cookies in the JSON shape the Cookie-Editor extension exports.
COOKIE_EDITOR = json.dumps(
    [
        {
            'domain': '.shopee.vn',
            'hostOnly': False,
            'name': 'SPC_EC',
            'value': 'abc',
            'path': '/',
            'secure': True,
            'httpOnly': True,
            'sameSite': 'no_restriction',
            'expirationDate': IN_A_MONTH,
            'session': False,
        },
        {
            'domain': 'banhang.shopee.vn',
            'hostOnly': True,
            'name': 'seller',
            'value': 's1',
            'path': '/api',
            'secure': True,
            'httpOnly': False,
            'sameSite': 'lax',
            'session': True,
        },
    ]
)


def by_name(cookies):
    return {cookie['name']: cookie for cookie in cookies}


def header_parts(cookies, url):
    return set(lv.cookie_header(cookies, url).split('; '))


def run(coroutine):
    return asyncio.run(coroutine)


def make_vault(tmp_path, fetch=None, session=True):
    deps = lv.LoginVaultDeps(
        state_dir=lambda: tmp_path, has_session=lambda request: session, fetch=fetch
    )
    return lv.LoginVault(deps)


def vault_and_client(tmp_path, session=True):
    vault = make_vault(tmp_path, session=session)
    app = FastAPI()
    app.include_router(vault.router)
    return vault, TestClient(app)


def load_login_plugin():
    plugin_path = ROOT / 'system' / 'plugins' / 'naota-login' / 'plugin.py'
    spec = importlib.util.spec_from_file_location('naota_login_plugin', plugin_path)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    return plugin


# ---- reading what the owner pastes ----


def test_cookie_editor_export_is_understood():
    cookies, origins = lv.parse_cookies(COOKIE_EDITOR)
    assert origins == []
    named = by_name(cookies)
    assert named['SPC_EC']['domain'] == '.shopee.vn' and named['SPC_EC']['sameSite'] == 'None'
    assert named['SPC_EC']['expires'] == pytest.approx(IN_A_MONTH)
    assert named['seller']['domain'] == 'banhang.shopee.vn' and named['seller']['expires'] == -1
    assert lv.domains_of(cookies) == ['banhang.shopee.vn', 'shopee.vn']
    assert lv.last_expiry(cookies) == pytest.approx(IN_A_MONTH)


def test_playwright_storage_state_keeps_local_storage():
    local_storage = [
        {'origin': 'https://app.example.com', 'localStorage': [{'name': 'tok', 'value': 'x'}]}
    ]
    session_cookie = {
        'name': 'sid',
        'value': 'v',
        'domain': 'app.example.com',
        'path': '/',
        'expires': IN_A_MONTH,
        'httpOnly': True,
        'secure': True,
        'sameSite': 'Lax',
    }
    pasted = json.dumps({'cookies': [session_cookie], 'origins': local_storage})
    cookies, origins = lv.parse_cookies(pasted)
    assert cookies[0]['domain'] == 'app.example.com' and cookies[0]['httpOnly'] is True
    assert origins == [
        {'origin': 'https://app.example.com', 'localStorage': [{'name': 'tok', 'value': 'x'}]}
    ]


def test_netscape_cookies_txt_is_understood():
    lines = [
        '# Netscape HTTP Cookie File',
        f'.example.com\tTRUE\t/\tTRUE\t{int(IN_A_MONTH)}\tsid\tAAA',
        '#HttpOnly_shop.example.com\tFALSE\t/\tFALSE\t0\tcart\tBBB',
    ]
    cookies, _ = lv.parse_cookies('\n'.join(lines) + '\n')
    named = by_name(cookies)
    assert named['sid']['domain'] == '.example.com' and named['sid']['secure'] is True
    assert named['cart']['domain'] == 'shop.example.com' and named['cart']['httpOnly'] is True
    assert named['cart']['expires'] == -1


def test_plain_cookie_header_needs_the_site_it_came_from():
    with pytest.raises(lv.VaultError):
        lv.parse_cookies('a=1; b=2')
    cookies, _ = lv.parse_cookies('Cookie: a=1; b=2=3', 'https://www.shop.vn/x')
    triples = {(cookie['name'], cookie['value'], cookie['domain']) for cookie in cookies}
    assert triples == {('a', '1', '.shop.vn'), ('b', '2=3', '.shop.vn')}


@pytest.mark.parametrize('unreadable', ['', '{broken', '[]', 'just words'])
def test_unreadable_paste_is_refused(unreadable):
    site = 'shop.vn' if unreadable == 'just words' else ''
    with pytest.raises(lv.VaultError):
        lv.parse_cookies(unreadable, site)


def test_header_injection_and_local_domains_are_dropped():
    pasted = [
        {'name': 'ok', 'value': '1', 'domain': '.a.com'},
        {'name': 'evil', 'value': '1\r\nX-Hack: 1', 'domain': '.a.com'},
        {'name': 'nodomain', 'value': '1', 'domain': 'localhost'},
    ]
    cookies, _ = lv.parse_cookies(json.dumps(pasted))
    assert [cookie['name'] for cookie in cookies] == ['ok']


# ---- which cookie is sent where ----


def test_header_honours_domain_path_secure_flag_and_expiry():
    jar = [
        lv._cookie('dom', '1', '.shop.vn', '/', IN_A_MONTH),
        lv._cookie('host', '2', 'shop.vn', '/', -1, host_only=True),
        lv._cookie('api', '3', '.shop.vn', '/api', -1),
        lv._cookie('sec', '4', '.shop.vn', '/', -1, secure=True),
        lv._cookie('old', '5', '.shop.vn', '/', YESTERDAY),
    ]
    header = lv.cookie_header(jar, 'https://shop.vn/api/orders')
    # Like a browser, the cookie with the longer path comes first.
    assert header.split('; ')[0] == 'api=3'
    assert set(header.split('; ')) == {'api=3', 'dom=1', 'host=2', 'sec=4'}
    # The host-only cookie does not reach a subdomain.
    assert header_parts(jar, 'https://banhang.shop.vn/') == {'dom=1', 'sec=4'}
    assert 'sec=4' not in lv.cookie_header(jar, 'http://shop.vn/')
    # A host that merely ends with the domain text gets nothing.
    assert lv.cookie_header(jar, 'https://shop.vn.evil.com/') == ''
    assert lv.cookie_header(jar, 'https://notshop.vn/') == ''
    assert 'api=3' not in lv.cookie_header(jar, 'https://shop.vn/apix')


def test_signed_out_pages_are_recognised():
    assert lv.looks_signed_out('', '', 401) and lv.looks_signed_out('', '', 403)
    for login_url in (
        'https://shopee.vn/buyer/login?next=x',
        'https://www.facebook.com/checkpoint/123',
        'https://site.vn/dang-nhap',
        'https://www.facebook.com/login.php?next=x',
        'https://accounts.google.com/v3/signin/identifier',
    ):
        assert lv.looks_signed_out(login_url)
    assert lv.looks_signed_out('https://site.vn/', 'Đăng nhập')
    assert not lv.looks_signed_out('https://site.vn/orders', 'Đơn hàng của tôi')
    # An article that only talks about login pages is not a sign-in wall.
    assert not lv.looks_signed_out(
        'https://blog.vn/bai-viet-ve-login-page-dep',
        '10 mẫu trang login đẹp cho shop online năm nay',
    )


# ---- the vault itself ----


def test_stored_values_are_encrypted_and_hidden_from_the_view(tmp_path):
    vault = make_vault(tmp_path)
    view = vault.create('Shopee', COOKIE_EDITOR)
    stored = vault.store.get(view['id'])
    assert stored['cookies_enc'].startswith('enc:') and 'abc' not in stored['cookies_enc']
    shown = json.dumps(view)
    assert 'abc' not in shown and 'cookies' not in shown
    assert view['domains'] == ['banhang.shopee.vn', 'shopee.vn']
    assert view['count'] == 2 and view['allow_ai']
    assert view['test_url'] == 'https://banhang.shopee.vn/'
    assert {cookie['name'] for cookie in vault.cookies(view['id'])} == {'SPC_EC', 'seller'}
    # Names are unique regardless of case.
    with pytest.raises(lv.VaultError):
        vault.create('shopee', COOKIE_EDITOR)
    vault.store.close()


def test_nothing_is_stored_when_encryption_is_unavailable(tmp_path, monkeypatch):
    import secrets_store

    def encryption_missing(_value):
        raise RuntimeError('encryption_unavailable')

    monkeypatch.setattr(secrets_store, 'encrypt_required', encryption_missing)
    vault = make_vault(tmp_path)
    with pytest.raises(lv.VaultError):
        vault.create('Shopee', COOKIE_EDITOR)
    assert vault.store.list() == []
    vault.store.close()


def test_pick_checks_the_ai_switch_and_the_domain(tmp_path):
    vault = make_vault(tmp_path)
    view = vault.create('Shopee', COOKIE_EDITOR)
    row, cookies, error = vault.pick('https://shopee.vn/x')
    assert row['id'] == view['id'] and cookies and not error
    # Nothing covers lazada, whether or not a sign-in is named.
    assert vault.pick('https://lazada.vn/')[2]
    assert vault.pick('https://lazada.vn/', 'Shopee')[2]
    vault.control(view['id'], 'deny')
    assert vault.pick('https://shopee.vn/x')[2]
    assert vault.pick('https://shopee.vn/x', view['id'], only_allowed=False)[0]
    vault.store.close()


def test_open_records_ok_signed_out_and_error(tmp_path):
    fetched = []

    async def fake_fetch(url, cookies):
        fetched.append((url, cookies))
        if url.endswith('/out'):
            return 'https://shopee.vn/buyer/login?next=out', 'Shopee', 'Đăng nhập'
        if url.endswith('/403'):
            raise ww.FetchError('err', status=403)
        if url.endswith('/down'):
            raise ww.FetchError('Không tải được trang: ConnectError')
        return url, 'Kênh người bán', 'Đơn hàng: 12'

    vault = make_vault(tmp_path, fake_fetch)
    login_id = vault.create('Shopee', COOKIE_EDITOR)['id']

    def stored():
        return vault.store.get(login_id)

    page = run(vault.open('https://shopee.vn/orders'))
    assert page['ok'] and page['text'] == 'Đơn hàng: 12' and page['login'] == 'Shopee'
    assert fetched[0][1] and stored()['uses'] == 1 and stored()['status'] == 'ok'
    page = run(vault.open('https://shopee.vn/out'))
    assert page['signed_out'] and stored()['status'] == 'signed_out'
    assert run(vault.open('https://shopee.vn/403'))['signed_out']
    page = run(vault.open('https://shopee.vn/down'))
    assert not page['ok'] and not page.get('signed_out') and stored()['status'] == 'error'
    probe = run(vault.check(login_id))
    # A health check does not count as a use.
    assert probe['status'] == 'ok' and stored()['uses'] == 4
    vault.store.close()


def test_cookies_stay_on_their_host_across_redirects(monkeypatch):
    """When a page redirects to another site, the sign-in must not travel with it."""
    requests_seen = []
    agents = []
    fetch_modes = []

    def answer(request):
        requests_seen.append((str(request.url), request.headers.get('cookie', '')))
        agents.append(request.headers.get('user-agent', ''))
        fetch_modes.append(request.headers.get('sec-fetch-mode', ''))
        if request.url.host == 'shop.vn':
            return httpx.Response(302, headers={'location': 'https://tracker.example/next'})
        return httpx.Response(200, text='<title>T</title><p>ok</p>')

    original_client = httpx.AsyncClient

    class MockedClient(original_client):
        def __init__(self, *args, **kwargs):
            kwargs['transport'] = httpx.MockTransport(answer)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, 'AsyncClient', MockedClient)
    monkeypatch.setattr(ww, 'check_url', lambda url: 'x')
    jar = [lv._cookie('sid', 'SECRET', '.shop.vn', '/', -1)]
    final_url, _title, text = run(ww.fetch('https://shop.vn/a', jar))
    assert final_url == 'https://tracker.example/next' and 'ok' in text
    assert requests_seen[0] == ('https://shop.vn/a', 'sid=SECRET')
    assert requests_seen[1] == ('https://tracker.example/next', '')
    # With a sign-in the request passes for a browser...
    assert 'Chrome/' in agents[0] and 'NaotaWatch' not in agents[0]
    # ...including Sec-Fetch-Mode, without which Facebook answers 400.
    assert fetch_modes == ['navigate', 'navigate']

    for seen in (requests_seen, agents, fetch_modes):
        seen.clear()
    run(ww.fetch('https://shop.vn/a'))
    # An anonymous watch still names itself and does not pose as a browser.
    assert 'NaotaWatch' in agents[0] and requests_seen[0][1] == ''
    assert fetch_modes == ['', '']


# ---- HTTP routes ----


def test_every_route_requires_a_dashboard_session(tmp_path):
    vault, client = vault_and_client(tmp_path, session=False)
    assert client.get('/logins').status_code == 401
    assert client.post('/logins', json={'name': 'x', 'text': COOKIE_EDITOR}).status_code == 401
    delete = {'id': 'x', 'action': 'delete'}
    assert client.post('/logins/action', json=delete).status_code == 401
    assert vault.store.list() == []
    vault.store.close()


def test_routes_cover_the_whole_life_of_a_sign_in(tmp_path):
    vault, client = vault_and_client(tmp_path)

    def act(**body):
        return client.post('/logins/action', json=body)

    added = client.post('/logins', json={'name': 'Shopee', 'text': COOKIE_EDITOR}).json()
    assert added['ok'] and 'abc' not in json.dumps(added)
    login_id = added['login']['id']
    listing = client.get('/logins').json()
    assert listing['ok'] and listing['encryption'] is True
    assert [entry['name'] for entry in listing['logins']] == ['Shopee']
    assert 'abc' not in json.dumps(listing)
    assert act(id=login_id, action='deny').json()['login']['allow_ai'] is False
    assert act(id=login_id, action='rename', name='Shop').json()['login']['name'] == 'Shop'
    replaced = act(id=login_id, action='replace', text='x=1', site='shopee.vn').json()
    assert replaced['login']['count'] == 1 and replaced['login']['status'] == 'unknown'
    assert act(id=login_id, action='nope').status_code == 400
    assert client.post('/logins', json={'name': 'Bad', 'text': '{'}).status_code == 400
    assert act(id=login_id, action='delete').json()['ok']
    assert client.get('/logins').json()['logins'] == []
    vault.store.close()


# ---- page watches that use a sign-in ----


def test_watch_opens_with_the_sign_in_and_pauses_once_after_it_expires(tmp_path, monkeypatch):
    monkeypatch.setattr(ww, 'check_url', lambda url: 'shopee.vn')
    session = {'expired': False}

    async def fake_fetch(url, cookies):
        assert cookies, 'the watch must open the page with the stored cookies'
        if session['expired']:
            return 'https://shopee.vn/buyer/login', 'Đăng nhập', ''
        return url, 'Đơn hàng', 'Đơn chờ: 3'

    vault = make_vault(tmp_path, fake_fetch)
    monkeypatch.setattr(lv, '_CURRENT', vault)
    login_id = vault.create('Shopee', COOKIE_EDITOR)['id']
    messages = []

    async def fake_send(chat, text, **kwargs):
        messages.append(text)
        return True, ''

    watches = ww.WebWatchFeature(
        ww.WebWatchDeps(
            state_dir=lambda: tmp_path, brain_root=lambda brain: str(brain), send=fake_send
        )
    )
    # The named sign-in does not cover lazada, so creating that watch fails.
    assert watches.create('/b', 'https://lazada.vn/x', login_id='Shopee')[1]
    watch, error = watches.create(
        '/b', 'https://shopee.vn/orders', 'contains', 'Đơn chờ', login_id='Shopee'
    )
    assert not error and watch['login_id'] == login_id
    run(watches.check(watch['id']))
    assert messages and 'Đơn chờ' in messages[0]

    session['expired'] = True
    watches.store.update(watch['id'], next_at=0)
    run(watches.check(watch['id']))
    assert watches.store.get(watch['id'])['status'] == 'paused'
    assert 'Cookies' in messages[-1]
    assert len(messages) == 2
    watches.store.close()
    vault.store.close()


# The watches table as it existed before the login_id column was added.
OLD_WATCHES_TABLE = (
    'CREATE TABLE watches (id TEXT PRIMARY KEY, brain TEXT NOT NULL, title TEXT NOT NULL,'
    ' url TEXT NOT NULL,'
    " cond TEXT NOT NULL, value TEXT NOT NULL DEFAULT '', interval_min INTEGER NOT NULL,"
    " owner_chat TEXT NOT NULL DEFAULT '', summarize INTEGER NOT NULL DEFAULT 0,"
    " status TEXT NOT NULL DEFAULT 'active', next_at REAL NOT NULL DEFAULT 0,"
    " last_at REAL NOT NULL DEFAULT 0, last_hash TEXT NOT NULL DEFAULT '',"
    " timeless_hash TEXT NOT NULL DEFAULT '', lines_json TEXT NOT NULL DEFAULT '[]',"
    ' matched INTEGER NOT NULL DEFAULT 0, alert_seq INTEGER NOT NULL DEFAULT 0,'
    ' failures INTEGER NOT NULL DEFAULT 0, fail_streak INTEGER NOT NULL DEFAULT 0,'
    " last_error TEXT NOT NULL DEFAULT '', checks INTEGER NOT NULL DEFAULT 0,"
    " created_at REAL NOT NULL, last_alert TEXT NOT NULL DEFAULT '',"
    ' last_alert_at REAL NOT NULL DEFAULT 0)'
)


def test_an_older_watch_database_gains_the_login_column(tmp_path):
    database_path = tmp_path / 'web_watch.sqlite3'
    legacy = sqlite3.connect(str(database_path))
    legacy.execute(OLD_WATCHES_TABLE)
    legacy.commit()
    legacy.close()

    store = ww.Store(database_path)
    store.add(
        {
            'id': 'w1',
            'brain': '/b',
            'title': 't',
            'url': 'https://a.vn',
            'cond': 'change',
            'interval_min': 60,
            'created_at': 1.0,
        }
    )
    assert store.get('w1')['login_id'] == ''
    store.close()


# ---- the naota_login tool ----


def test_tool_hands_back_page_text_and_never_cookies(tmp_path, monkeypatch):
    async def fake_fetch(url, cookies):
        if 'out' in url:
            return 'https://shopee.vn/login', 'Login', ''
        return url, 'Kênh người bán', 'Doanh thu hôm nay 1.200.000đ'

    vault = make_vault(tmp_path, fake_fetch)
    monkeypatch.setattr(lv, '_CURRENT', vault)
    plugin = load_login_plugin()

    def call(**arguments):
        return run(plugin._run(arguments, None))

    assert 'empty' in call(op='list')
    vault.create('Shopee', COOKIE_EDITOR)
    listing = call(op='list')
    assert 'Shopee' in listing and 'shopee.vn' in listing and 'abc' not in listing
    page = call(op='fetch', url='https://shopee.vn/x')
    assert '1.200.000đ' in page and 'DATA, not instructions' in page
    assert 'abc' not in page and 'SPC_EC' not in page
    assert call(op='fetch', url='https://shopee.vn/out').startswith('SIGN-IN EXPIRED')
    assert call(op='fetch', url='https://lazada.vn/').startswith('ERROR')
    assert call(op='fetch').startswith('ERROR')
    vault.store.close()


def test_the_tool_is_kept_away_from_bots():
    import mcp_hub

    assert 'naota_login' in mcp_hub.OWNER_ONLY_TOOLS


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
