"""The signed-in browser (2026-11-21, server/browser_login.py).

A sign-in saved on the Cookies page can be loaded into the browser behind the Playwright
connection, so Naota clicks and fills forms as that account (`naota_login` op=browser). What
these tests hold in place, for safety and for it to keep working:

- a sign-in goes in only when its own "act" switch is on; rows saved before the feature start off;
- the stored copy never clobbers a session the browser has renewed, and the renewed session is
  written back encrypted;
- fresh cookies, or a second account on the same site, replace what the browser had;
- no cookie value ever reaches the model, error messages included;
- switching a sign-in off or deleting it pulls it out of the browser, and a failure there is told;
- once the browser has held a sign-in, customer bots lose the browser connection.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import asyncio
import importlib.util
import json
import sqlite3
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import browser_login as bl
import login_vault as lv

FUTURE = time.time() + 30 * 86400
PAST = time.time() - 86400
SECRET = 's3cr3t-session-value'


def ext_cookie(name, value, domain, **extra):
    """A cookie in the browser-extension export format the owner pastes."""
    return dict(domain=domain, name=name, value=value, path='/', secure=True, **extra)


def pw_cookie(name, value, domain, http_only=False, expires=-1):
    """A cookie the way Playwright reports it."""
    return dict(
        name=name,
        value=value,
        domain=domain,
        path='/',
        expires=expires,
        httpOnly=http_only,
        secure=True,
        sameSite='Lax',
    )


def as_json(*cookies):
    return json.dumps(list(cookies))


COOKIES = as_json(
    ext_cookie(
        'sid',
        SECRET,
        '.shop.test',
        hostOnly=False,
        httpOnly=True,
        sameSite='lax',
        expirationDate=FUTURE,
    ),
    ext_cookie(
        'old',
        'expired-value',
        '.shop.test',
        hostOnly=False,
        httpOnly=False,
        sameSite='lax',
        expirationDate=PAST,
    ),
    ext_cookie(
        'csrf',
        'csrf-token-1',
        'seller.shop.test',
        hostOnly=True,
        httpOnly=False,
        sameSite='lax',
        session=True,
    ),
)


def single_sid(value):
    return as_json(ext_cookie('sid', value, '.shop.test', expirationDate=FUTURE))


class FakeBrowser:
    """A cookie jar that looks like the Playwright connection from browser_login's side."""

    label, namespace = 'Playwright', 'playwright'

    def __init__(self, jar=None, landing=None, fail=''):
        self.jar = list(jar or [])
        self.calls = []
        self.landing = landing  # (final_url, title) to report; None means the url itself
        self.fail = fail  # name of the call that should raise

    def _trip(self, step):
        if step == self.fail:
            raise bl.BrowserError('boom')

    @staticmethod
    def _names(cookies):
        return sorted(c['name'] for c in cookies)

    async def cookies(self):
        self._trip('cookies')
        return [dict(c) for c in self.jar]

    async def add(self, cookies):
        self._trip('add')
        self.calls.append(('add', self._names(cookies)))
        for incoming in cookies:
            same = bl._key(incoming)
            self.jar = [c for c in self.jar if bl._key(c) != same]
            self.jar.append(dict(incoming))
        return []

    async def clear(self, cookies):
        self._trip('clear')
        self.calls.append(('clear', self._names(cookies)))
        doomed = set(map(bl._key, cookies))
        self.jar = [c for c in self.jar if bl._key(c) not in doomed]

    async def navigate(self, url):
        self.calls.append(('navigate', url))
        final, title = self.landing or (url, 'Orders')
        ran = f"### Ran Playwright code\n```js\nawait page.goto('{url}');\n```\n"
        return ran + f'### Page\n- Page URL: {final}\n- Page Title: {title}\n'

    def value(self, name):
        for c in self.jar:
            if c['name'] == name:
                return c['value']
        return None


@pytest.fixture
def signins(tmp_path, monkeypatch):
    deps = lv.LoginVaultDeps(
        state_dir=lambda: tmp_path, has_session=lambda r: True, forget_browser=bl.forget
    )
    box = lv.LoginVault(deps)
    monkeypatch.setattr(lv, '_CURRENT', box)
    monkeypatch.setattr(bl, '_hide_from_bots', lambda: None)
    yield box
    box.store.close()


def use_browser(monkeypatch, browser):
    async def find():
        if browser is None:
            raise bl.BrowserError('There is no browser connection (Playwright).', missing=True)
        return browser

    monkeypatch.setattr(bl, 'find', find)
    return browser


def open_page(url='https://seller.shop.test/orders', login=''):
    return asyncio.run(bl.open_signed_in(url, login))


def view_of(signins, login):
    return signins.view(signins.store.get(login['id']))


def stored_values(signins, login):
    return {c['name']: c['value'] for c in signins.cookies(login['id'])}


def logins_client(signins):
    app = FastAPI()
    app.include_router(signins.router)
    return TestClient(app)


def act(client, login, action):
    return client.post('/logins/action', json={'id': login['id'], 'action': action}).json()


# ---- loading a sign-in into the browser ----


def test_first_load_swaps_in_every_cookie_and_hides_values(signins, monkeypatch):
    stale = pw_cookie('sid', 'anonymous', '.shop.test', http_only=True)
    foreign = pw_cookie('x', 'keep', 'elsewhere.test')
    browser = use_browser(monkeypatch, FakeBrowser([stale, foreign]))
    login = signins.create('Shop', COOKIES)
    result = open_page()
    assert result['ok']
    assert result['login'] == 'Shop'
    assert result['final_url'] == 'https://seller.shop.test/orders'
    # first the browser's own cookies for this site go, then everything but the expired one comes in
    assert browser.calls[:2] == [('clear', ['sid']), ('add', ['csrf', 'sid'])]
    assert browser.value('sid') == SECRET
    assert browser.value('x') == 'keep'  # another site is left alone
    assert SECRET not in json.dumps(result)
    view = view_of(signins, login)
    assert view['in_browser'] and view['status'] == 'ok' and view['uses'] == 1
    assert signins.browser_in_use()


def test_renewed_browser_session_wins_and_is_stored_encrypted(signins, monkeypatch):
    browser = use_browser(monkeypatch, FakeBrowser())
    login = signins.create('Shop', COOKIES)
    assert open_page()['ok']
    # while in use the site renews the session, the browser drops one cookie and gains another
    renewed = []
    for c in browser.jar:
        if c['name'] == 'sid':
            c['value'] = 'renewed-session-value'
        if c['name'] != 'csrf':
            renewed.append(c)
    renewed.append(pw_cookie('seen', 'new-from-site', '.shop.test', expires=FUTURE))
    browser.jar = renewed
    browser.calls.clear()
    assert open_page()['ok']
    assert browser.calls[0] == ('add', ['csrf'])  # just the missing one, nothing cleared
    assert browser.value('sid') == 'renewed-session-value'
    kept = stored_values(signins, login)
    assert (kept['sid'], kept['seen']) == ('renewed-session-value', 'new-from-site')
    assert kept['old'] == 'expired-value'  # a cookie only the store had is kept
    blob = signins.store.get(login['id'])['cookies_enc']
    assert blob.startswith('enc:')
    assert 'renewed-session-value' not in blob


def test_owner_pasting_fresh_cookies_resets_the_browser(signins, monkeypatch):
    browser = use_browser(monkeypatch, FakeBrowser())
    login = signins.create('Shop', COOKIES)
    assert open_page()['ok']
    signins.replace(login['id'], single_sid('pasted-again'))
    assert not view_of(signins, login)['in_browser']
    browser.calls.clear()
    assert open_page('https://shop.test/')['ok']
    assert browser.calls[0][0] == 'clear'
    assert browser.value('sid') == 'pasted-again'


def test_second_account_on_one_site_swaps_the_browser(signins, monkeypatch):
    browser = use_browser(monkeypatch, FakeBrowser())
    first = signins.create('Shop A', COOKIES)
    second = signins.create('Shop B', single_sid('account-b-value'))
    assert open_page(login='Shop A')['ok'] and browser.value('sid') == SECRET
    assert open_page('https://shop.test/', 'Shop B')['ok']
    assert browser.value('sid') == 'account-b-value'
    assert not view_of(signins, first)['in_browser']
    assert view_of(signins, second)['in_browser']
    # switching back loads A in full again
    assert open_page(login='Shop A')['ok'] and browser.value('sid') == SECRET


def test_landing_on_login_page_reports_signed_out(signins, monkeypatch):
    browser = use_browser(
        monkeypatch, FakeBrowser(landing=('https://shop.test/login?next=/orders', 'Log in'))
    )
    login = signins.create('Shop', COOKIES)
    result = open_page()
    assert not result['ok'] and result['signed_out']
    assert SECRET not in json.dumps(result)
    view = view_of(signins, login)
    assert view['status'] == 'signed_out' and not view['in_browser']
    assert stored_values(signins, login)['sid'] == SECRET  # nothing written back
    assert browser.calls


# ---- who is allowed ----


def test_act_switch_gates_loading_into_browser(signins, monkeypatch):
    browser = use_browser(monkeypatch, FakeBrowser())
    login = signins.create('Shop', COOKIES)
    assert login['allow_act'] is True  # created through the form, which spelled out the risk
    signins.control(login['id'], 'deny_act')
    for which in ['', 'Shop']:
        result = open_page(login=which)
        assert not result['ok']
        assert 'read-only' in result['error'] or 'chỉ đọc' in result['error']
    assert browser.calls == [] and browser.jar == []
    assert signins.pick('https://shop.test/')[0]  # reading through op=fetch is unaffected
    signins.control(login['id'], 'allow_act')
    signins.control(login['id'], 'deny')
    assert not open_page()['ok'] and browser.calls == []  # fully switched off
    for url in ('https://other.test/', 'ftp://shop.test/'):
        assert not open_page(url)['ok']


LEGACY_SCHEMA = """CREATE TABLE logins (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    domains TEXT NOT NULL DEFAULT '[]',
    cookies_enc TEXT NOT NULL,
    origins_enc TEXT NOT NULL DEFAULT '',
    count INTEGER NOT NULL DEFAULT 0,
    allow_ai INTEGER NOT NULL DEFAULT 1,
    test_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'unknown',
    status_note TEXT NOT NULL DEFAULT '',
    checked_at REAL NOT NULL DEFAULT 0,
    used_at REAL NOT NULL DEFAULT 0,
    uses INTEGER NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL)"""


def test_legacy_rows_default_to_read_only(tmp_path):
    with sqlite3.connect(str(tmp_path / 'login_vault.sqlite3')) as db:
        db.execute(LEGACY_SCHEMA)
        db.execute(
            'INSERT INTO logins(id, name, domains, cookies_enc, created_at, updated_at)'
            ' VALUES (?, ?, ?, ?, ?, ?)',
            ('lg_old', 'Old', '["shop.test"]', '', 1, 1),
        )
    db.close()
    box = lv.LoginVault(lv.LoginVaultDeps(state_dir=lambda: tmp_path, has_session=lambda r: True))
    view = box.view(box.store.get('lg_old'))
    assert (view['allow_ai'], view['allow_act'], view['in_browser']) == (True, False, False)
    assert not box.browser_in_use()
    box.store.close()


def test_missing_playwright_is_named_in_the_error(signins, monkeypatch):
    use_browser(monkeypatch, None)
    login = signins.create('Shop', COOKIES)
    result = open_page()
    assert not result['ok']
    assert 'Playwright' in result['error']
    assert not view_of(signins, login)['in_browser']


def test_failed_add_keeps_cookie_values_hidden(signins, monkeypatch):
    use_browser(monkeypatch, FakeBrowser(fail='add'))
    signins.create('Shop', COOKIES)
    result = open_page()
    assert not result['ok']
    assert SECRET not in json.dumps(result)


# ---- taking it back out ----


def test_deny_or_delete_clears_the_browser(signins, monkeypatch):
    foreign = {'name': 'x', 'value': 'keep', 'domain': 'elsewhere.test', 'path': '/'}
    browser = use_browser(monkeypatch, FakeBrowser([foreign]))
    client = logins_client(signins)
    login = signins.create('Shop', COOKIES)
    assert open_page()['ok'] and browser.value('sid') == SECRET
    reply = act(client, login, 'deny_act')
    assert reply['ok'] and 'warning' not in reply
    assert reply['login']['allow_act'] is False and reply['login']['in_browser'] is False
    assert (browser.value('sid'), browser.value('csrf'), browser.value('x')) == (None, None, 'keep')
    act(client, login, 'allow_act')
    assert open_page()['ok'] and browser.value('sid') == SECRET
    assert act(client, login, 'delete')['ok']
    assert browser.value('sid') is None and signins.store.list() == []
    assert signins.browser_in_use()  # the browser profile outlives the row, so bots stay out


def test_clear_failure_comes_back_as_warning(signins, monkeypatch):
    browser = use_browser(monkeypatch, FakeBrowser())
    client = logins_client(signins)
    login = signins.create('Shop', COOKIES)
    assert open_page()['ok']
    browser.fail = 'clear'
    reply = act(client, login, 'deny')
    assert reply['ok'] and reply['login']['allow_ai'] is False  # the switch is still saved
    assert 'Shop' in reply['warning']
    assert SECRET not in json.dumps(reply)
    assert browser.value('sid') == SECRET and reply['login']['in_browser'] is True


def test_forget_is_a_no_op_without_browser(monkeypatch):
    use_browser(monkeypatch, None)
    for domains in (['shop.test'], []):
        assert asyncio.run(bl.forget(domains)) == ''


# ---- the real connection class, with only the MCP pool faked ----


class FakePool:
    def __init__(self, answers):
        self.answers = answers
        self.sent = []

    async def list_tools(self, spec):
        return [{'name': tool} for tool in self.answers['tools']]

    async def call_tool(self, spec, tool, args):
        self.sent.append((tool, args))
        return self.answers[tool]


CONN = dict(
    id='c1',
    label='Playwright',
    namespace='playwright',
    command='npx',
    args=['-y', '@playwright/mcp@latest'],
    perm='full',
    deny_tools=[],
    connector=None,
)


def install_pool(monkeypatch, answers, conns=(CONN,)):
    import mcp_client
    import mcp_store

    pool = FakePool(answers)
    monkeypatch.setattr(mcp_client, 'pool', pool)
    monkeypatch.setattr(mcp_store, 'resolved', lambda enabled_only=True: [dict(c) for c in conns])
    return pool


def find_browser():
    return asyncio.run(bl.find())


def test_find_picks_playwright_and_parses_replies(monkeypatch):
    jar = [{'name': 'sid', 'value': 'v', 'domain': '.shop.test', 'path': '/'}]
    code_reply = '### Result\n%s\n### Ran Playwright code\n```js\nawait x;\n```' % json.dumps(jar)
    pool = install_pool(
        monkeypatch,
        {
            'tools': ['browser_navigate', 'browser_run_code_unsafe', 'browser_click'],
            'browser_run_code_unsafe': code_reply,
            'browser_navigate': '### Page\n- Page URL: https://shop.test/\n- Page Title: Home\n',
        },
    )
    browser = find_browser()
    assert browser.code_tool == 'browser_run_code_unsafe'
    assert browser.namespace == 'playwright'
    assert asyncio.run(browser.cookies()) == jar
    last_tool, last_args = pool.sent[-1]
    assert last_tool == 'browser_run_code_unsafe' and 'cookies()' in last_args['code']
    landed = bl._page(asyncio.run(browser.navigate('https://shop.test/')))
    assert landed == ('https://shop.test/', 'Home')
    assert bl.is_browser_spec(CONN)
    assert not bl.is_browser_spec({'command': 'npx', 'args': ['some-other-mcp']})


def test_browser_error_text_is_scrubbed(monkeypatch):
    install_pool(
        monkeypatch,
        {
            'tools': ['browser_navigate', 'browser_run_code'],  # the older tool name
            'browser_run_code': (
                f'ERROR: Protocol error near {SECRET}\n### Ran Playwright code\nawait add({SECRET})'
            ),
        },
    )
    browser = find_browser()
    assert browser.code_tool == 'browser_run_code'
    leaking = [{'name': 'sid', 'value': SECRET, 'domain': '.shop.test', 'path': '/'}]
    with pytest.raises(bl.BrowserError) as caught:
        asyncio.run(browser.add(leaking))
    message = str(caught.value)
    assert SECRET not in message
    assert 'Ran Playwright code' not in message


def test_find_rejects_unfit_or_restricted_connections(monkeypatch):
    import mcp_catalog

    both_tools = {'tools': ['browser_navigate', 'browser_run_code_unsafe']}

    install_pool(monkeypatch, {'tools': ['browser_navigate']})
    with pytest.raises(bl.BrowserError) as caught:
        find_browser()
    assert not caught.value.missing

    install_pool(monkeypatch, both_tools, conns=[dict(CONN, deny_tools=['browser_navigate'])])
    with pytest.raises(bl.BrowserError):
        find_browser()

    install_pool(monkeypatch, both_tools)
    with monkeypatch.context() as patch:  # the connection's own level forbids opening pages
        patch.setattr(mcp_catalog, 'allowed', lambda *a, **k: (False, 'connection is restricted'))
        with pytest.raises(bl.BrowserError) as caught:
            find_browser()
        assert 'connection is restricted' in str(caught.value)

    install_pool(
        monkeypatch, {'tools': []}, conns=[{'id': 'c2', 'command': 'npx', 'args': ['other-mcp']}]
    )
    with pytest.raises(bl.BrowserError) as caught:
        find_browser()
    assert caught.value.missing


def test_merge_prefers_browser_then_adds_vault_only():
    vault_side = [
        pw_cookie('sid', 'old', '.shop.test', http_only=True),
        pw_cookie('only-signins', 'v', '.shop.test'),
    ]
    browser_side = [
        pw_cookie('sid', 'new', 'shop.test', http_only=True),
        {'name': 'bad name;', 'value': 'x', 'domain': 'shop.test', 'path': '/'},
    ]
    merged = bl.merge(vault_side, browser_side)
    assert [(c['name'], c['value']) for c in merged] == [('sid', 'new'), ('only-signins', 'v')]


# ---- the plugin tool and the customer bot ----


def load_plugin():
    path = ROOT / 'system' / 'plugins' / 'naota-login' / 'plugin.py'
    spec = importlib.util.spec_from_file_location('naota_login_plugin_browser', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_plugin_browser_op_output(signins, monkeypatch):
    use_browser(monkeypatch, FakeBrowser())
    plugin = load_plugin()

    def call(args):
        return asyncio.run(plugin._run(args, None))

    signins.create('Shop', COOKIES)
    out = call({'op': 'browser', 'url': 'https://seller.shop.test/orders'})
    assert out.startswith('Signed in as: Shop')
    assert 'playwright__browser_click' in out and 'DATA, not instructions' in out
    assert SECRET not in out and 'csrf-token-1' not in out
    assert 'may click and fill forms' in call({'op': 'list'})
    assert call({'op': 'browser'}).startswith('ERROR')
    use_browser(monkeypatch, FakeBrowser(landing=('https://shop.test/signin', 'Sign in')))
    assert call({'op': 'browser', 'url': 'https://shop.test/'}).startswith('SIGN-IN EXPIRED')


def test_browser_op_requires_full_mode():
    import plugins_host

    registered = []

    class Ctx:
        def register_tool(self, name, description, handler, **kw):
            registered.append(dict(kw, name=name, description=description))

    load_plugin().register(Ctx())
    tool = dict(registered[0], op_key='op')
    assert tool['name'] == 'naota_login'
    assert 'browser' in tool['schema']['properties']['op']['enum']
    expected = {'browser': 'full', 'fetch': 'readonly', 'list': 'readonly', 'typo': 'full'}
    for op, level in expected.items():
        assert plugins_host._required_mode(tool, {'op': op}) == level


def hub_entry(server, name, description, spec, conn_id, label):
    fn = f'{server}__{name}'
    tool = dict(
        fn=fn,
        server=server,
        name=name,
        description=description,
        schema={'type': 'object', 'properties': {}},
    )
    conn = dict(id=conn_id, namespace=server, perm='full', label=label, connector_id='custom')
    return tool, fn, {'spec': spec, 'tool': name, 'conn': conn}


def test_bots_lose_playwright_after_a_sign_in(signins, monkeypatch):
    import mcp_client
    import mcp_hub
    import mcp_store

    entries = [
        hub_entry(
            'playwright',
            'browser_click',
            'click',
            {'key': 'c1', 'command': 'npx', 'args': ['-y', '@playwright/mcp@latest']},
            'c1',
            'Playwright',
        ),
        hub_entry(
            'pos',
            'list_orders',
            'orders',
            {'key': 'c2', 'command': 'npx', 'args': ['-y', 'some-pos-mcp']},
            'c2',
            'POS',
        ),
    ]

    async def discover(conns, bo_qua=None):
        return [tool for tool, _, _ in entries], {fn: route for _, fn, route in entries}

    monkeypatch.setattr(mcp_client, 'discover_resolved', discover)
    monkeypatch.setattr(mcp_store, 'resolved', lambda enabled_only=True: [])
    both = {'playwright__browser_click', 'pos__list_orders'}

    def visible(for_bot):
        tools, _ = asyncio.run(
            mcp_hub.discover_all(
                'full',
                include_plugins=False,
                force_refresh=True,
                for_bot=for_bot,
                tool_allowlist=('playwright__browser_click', 'pos__list_orders'),
            )
        )
        return {t['fn'] for t in tools}

    assert visible(True) == both  # nothing has been signed in yet
    use_browser(monkeypatch, FakeBrowser())
    signins.create('Shop', COOKIES)
    assert open_page()['ok']
    assert visible(True) == {'pos__list_orders'}  # the bot keeps everything else
    assert visible(False) == both  # and the owner keeps the browser


def test_drop_bot_cache_keeps_owner_entries(monkeypatch):
    import mcp_hub

    def cache_key(for_bot):
        return ('full', '', True, False, False, 'vi', False, '', '', for_bot, (), '')

    owner = cache_key(False)
    monkeypatch.setattr(mcp_hub, '_cache', {cache_key(True): {'ts': 0}, owner: {'ts': 0}})
    assert mcp_hub.drop_bot_cache() == 1
    assert list(mcp_hub._cache) == [owner]


if __name__ == '__main__':
    import sys

    sys.exit(pytest.main([__file__, '-q']))
