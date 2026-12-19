"""Signed-in browser: a sign-in saved on the Cookies page is loaded into the browser Naota drives.

`naota_login` op=fetch only downloads a page and reads its text. Clicking a button or filling a form while
signed in needs a real browser holding that sign-in. The parts already existed separately: the login vault
stores cookies in Playwright's own format, and the Playwright connection drives Chromium. This module
connects the two.

The sign-in travels through the Playwright connection's code tool (`browser_run_code_unsafe`, earlier
`browser_run_code`), which this module calls with three fixed scripts: read the cookies, add cookies, clear
cookies. Nothing touches the disk, the connection is not restarted and needs no extra flag, and the script's
reply stays inside this process. The model sees the page, never the cookies handled here.

What this module guarantees:

- Only a sign-in with its "act" switch on goes in, and only for an address its cookies cover
  (`LoginVault.pick`).
- Once in, the browser's copy is the one that counts. Sites refresh session cookies while they are used, so
  a later open only adds cookies the browser lacks and never overwrites its values with the older stored
  ones. The whole stored copy goes in when it was never loaded, when the owner pasted fresh cookies, or when
  another account for the same site had taken the browser.
- After a page load that looks signed in, the cookies the browser holds for those sites are saved back,
  encrypted, so op=fetch and page watches keep using the refreshed session.
- A single browser has a single cookie jar, so opens are serialised (`_LOCK`).
- The vault is SQLite; every call into it from here runs on a worker thread, never on the event loop.
- A customer bot never gets a browser that has held a sign-in (`in_use`, read by mcp_hub.discover_all).
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time

import localefmt
import login_vault

CALL_TIMEOUT = 120  # a single tool call; the first may need to launch the browser
LIST_TIMEOUT = 150  # a fresh `npx` connection downloads its package on the first tools/list
MAX_PAGE = 15000  # how many characters of the opened page the model receives
_RESULT = re.compile(r'### Result\n(.*?)(?:\n### |\Z)', re.S)
_PAGE_URL = re.compile(r'^- Page URL: (\S+)', re.M)
_PAGE_TITLE = re.compile(r'^- Page Title: (.*)$', re.M)
_LOCK = asyncio.Lock()

_CODE_MARK = '### Ran Playwright code'
_ERROR_PREFIX = 'ERROR:'
_NAVIGATE = 'browser_navigate'


def _read_script() -> str:
    return 'async (page) => await page.context().cookies()'


def _add_script(cookies_json: str) -> str:
    # One addCookies call per cookie: a cookie the browser rejects is noted and the others still go in.
    return (
        'async (page) => { const ctx = page.context(); const bad = []; '
        f'for (const c of {cookies_json}) {{ '
        'try { await ctx.addCookies([c]); } catch (e) { bad.push(c.name); } } return { bad }; }'
    )


def _clear_script(keys_json: str) -> str:
    return (
        'async (page) => { const ctx = page.context(); '
        f'for (const c of {keys_json}) {{ '
        'await ctx.clearCookies({ name: c.name, domain: c.domain, path: c.path }); } return { ok: true }; }'
    )


def _as_json(value) -> str:
    return json.dumps(value, ensure_ascii=False)


class BrowserError(Exception):
    """Its message is already phrased for the owner. `missing`: there is no browser connection at all."""

    def __init__(self, text: str, missing: bool = False):
        Exception.__init__(self, text)
        self.missing = missing


def is_browser_spec(conn_spec) -> bool:
    """Whether a connection is Playwright, judged from its command line as mcp_store does, since it can
    come from the catalog, from a pack or from a command the owner typed."""
    fields = conn_spec or {}
    words = [str(fields.get('command') or '')]
    words += [str(arg) for arg in (fields.get('args') or [])]
    return 'playwright' in ' '.join(words).lower()


def in_use():
    """True once the browser has held any of the owner's sign-ins. From then on mcp_hub removes the
    browser connection from customer bots' tools, so a stranger never browses as the owner."""
    try:
        current = login_vault.current()
        return bool(current and current.browser_in_use())
    except Exception as exc:  # noqa: BLE001 - in doubt, keep the bot out
        print(f'[browser_login] in_use: {type(exc).__name__}: {exc}', file=sys.stderr)
        return True


def _mask(text: str, cookies, shortest: int) -> str:
    for cookie in cookies or ():
        secret = str(cookie.get('value') or '')
        if len(secret) >= shortest:
            text = text.replace(secret, '***')
    return text


def _scrub(raw, cookies=()) -> str:
    """A safe error line: the script (which contains cookie values) and the values themselves are removed."""
    before_code = str(raw or '').split(_CODE_MARK, 1)[0]
    return ' '.join(_mask(before_code, cookies, 4).split())[:240]


def _say(vi: str, en: str) -> str:
    return localefmt.chu(vi, en)


class Browser:
    """A Playwright connection: how to dial it, which code tool it has, and the name the model knows."""

    def __init__(self, dial: dict, conn: dict, runner: str):
        self.spec = dial
        self.conn = conn
        self.code_tool = runner
        self.label = conn.get('label') or conn.get('namespace') or 'Playwright'
        self.namespace = conn.get('namespace') or conn.get('slug') or conn.get('id') or ''

    async def _call(self, tool_name: str, arguments: dict) -> str:
        pending = _client().pool.call_tool(self.spec, tool_name, arguments)
        try:
            reply = await asyncio.wait_for(pending, CALL_TIMEOUT)
        except (asyncio.TimeoutError, TimeoutError):
            late = _say('trình duyệt không trả lời kịp', 'the browser did not answer in time')
            return _ERROR_PREFIX + ' ' + late
        return str(reply)

    async def _run(self, script: str, secrets=()):
        reply = await self._call(self.code_tool, {'code': script})
        if reply.startswith(_ERROR_PREFIX):
            raise BrowserError(_scrub(reply[len(_ERROR_PREFIX) :], secrets))
        found = _RESULT.search(reply)
        if found is None:
            raise BrowserError(
                _say('trình duyệt trả lời không đúng mẫu', 'the browser gave an unexpected answer')
            )
        try:
            return json.loads(found.group(1).strip())
        except ValueError as exc:
            unreadable = _say(
                'không đọc được câu trả lời của trình duyệt',
                "the browser's answer could not be read",
            )
            raise BrowserError(unreadable) from exc

    async def cookies(self) -> list[dict]:
        reply = await self._run(_read_script())
        if not isinstance(reply, list):
            return []
        return [item for item in reply if isinstance(item, dict)]

    async def add(self, jar: list) -> list[str]:
        """Add the cookies one by one, so one rejection does not lose the rest. Returns the rejected names."""
        reply = await self._run(_add_script(_as_json(jar)), jar)
        if not isinstance(reply, dict):
            return []
        return list((reply or {}).get('bad') or [])

    async def clear(self, jar: list):
        keys = []
        for cookie in jar:
            keys.append(
                {
                    'name': cookie.get('name'),
                    'domain': cookie.get('domain'),
                    'path': cookie.get('path') or '/',
                }
            )
        await self._run(_clear_script(_as_json(keys)))

    async def navigate(self, address: str) -> str:
        return await self._call(_NAVIGATE, {'url': address})


def _blocked_reason(conn: dict) -> str:
    """Why this connection may not open pages for us, or '' when it may."""
    import mcp_catalog

    if _NAVIGATE in (conn.get('deny_tools') or []):
        return _say(
            f"kết nối '{conn.get('label')}' đang chặn tool mở trang",
            f"the connection '{conn.get('label')}' blocks its navigate tool",
        )
    permitted, reason = mcp_catalog.allowed(
        conn.get('connector'), conn.get('perm'), 'full', _NAVIGATE, {}
    )
    return '' if permitted else reason


def _code_tool(tool_names) -> str:
    # The owner may keep the code tool away from the MODEL (it runs any script). The three fixed scripts
    # above are not model code, so this module may still call it.
    return next((name for name in tool_names if name.startswith('browser_run_code')), '')


def _client():
    import mcp_client

    return mcp_client


def _no_cookie_tool(conn: dict) -> str:
    return _say(
        f"kết nối '{conn.get('label')}' không có tool để nạp cookie",
        f"the connection '{conn.get('label')}' has no tool that can add cookies",
    )


async def _try_connection(conn: dict):
    """(Browser, '') when this Playwright connection can be used, else (None, the reason)."""
    blocked = _blocked_reason(conn)
    if blocked:
        return None, blocked
    client = _client()
    dial = client._conn_spec(conn)
    try:
        listed = await asyncio.wait_for(client.pool.list_tools(dial), LIST_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - the caller moves on and reports the last reason
        return None, f'{type(exc).__name__}: {str(exc)[:160]}'
    tool_names = sorted(str(tool.get('name') or '') for tool in (listed or []))
    runner = _code_tool(tool_names)
    if runner and _NAVIGATE in tool_names:
        return Browser(dial, conn, runner), ''
    return None, _no_cookie_tool(conn)


async def find() -> Browser:
    """The Playwright connection to use. Raises BrowserError worded for the owner."""
    import mcp_store

    every = await asyncio.to_thread(mcp_store.resolved, True)
    candidates = [conn for conn in every if is_browser_spec(conn)]
    last_reason = ''
    for conn in candidates:
        usable, last_reason = await _try_connection(conn)
        if usable is not None:
            return usable
    if candidates:
        raise BrowserError(
            _say(
                f'Chưa dùng được kết nối trình duyệt: {last_reason}',
                f'The browser connection is not usable: {last_reason}',
            )
        )
    raise BrowserError(
        _say(
            'Chưa có kết nối trình duyệt (Playwright). Chủ thêm kết nối Playwright ở trang Kết nối rồi thử lại.',
            'There is no browser connection (Playwright). The owner adds the Playwright connection on the '
            'Connections page, then tries again.',
        ),
        missing=True,
    )


async def _off_loop(func, *args):
    # The vault is SQLite: run its calls on a worker thread, away from the event loop.
    return await asyncio.to_thread(func, *args)


def _domain(cookie: dict) -> str:
    return str(cookie.get('domain') or '').lstrip('.').lower()


def _key(cookie: dict) -> tuple:
    # After an import with a leading dot a site may set the same cookie host-only. Here one name on one host
    # and path is a single cookie; adding the stored one next to it would send both, stale value included.
    return (cookie.get('name'), _domain(cookie), cookie.get('path') or '/')


def _clean(raw: dict) -> dict | None:
    """A cookie read back from the browser, converted to the vault's format by the vault's own checks."""
    return login_vault._cookie(
        raw.get('name'),
        raw.get('value'),
        raw.get('domain'),
        raw.get('path') or '/',
        raw.get('expires', -1),
        raw.get('httpOnly'),
        raw.get('secure'),
        raw.get('sameSite'),
    )


def merge(saved: list, from_browser: list) -> list:
    """What to keep after a signed-in page load: the browser's cookies, then those only the vault has."""
    kept = []
    for raw in from_browser:
        cleaned = _clean(raw)
        if cleaned:
            kept.append(cleaned)
    present = {_key(cookie) for cookie in kept}
    kept.extend(cookie for cookie in saved if _key(cookie) not in present)
    return kept[: login_vault.MAX_COOKIES]


def _page(reply: str) -> tuple[str, str]:
    body = reply or ''
    url_match = _PAGE_URL.search(body)
    title_match = _PAGE_TITLE.search(body)
    page_url = url_match.group(1) if url_match else ''
    page_title = title_match.group(1).strip() if title_match else ''
    return page_url, page_title


def _failure(message: str, login_name: str | None = None, **extra) -> dict:
    reply = {'ok': False}
    if login_name is not None:
        reply['login'] = login_name
    reply.update(extra)
    reply['error'] = message
    return reply


def _not_expired(cookies: list, now: float) -> list:
    alive = []
    for cookie in cookies:
        expires = cookie.get('expires', -1)
        if expires > 0 and cookie['expires'] <= now:
            continue
        alive.append(cookie)
    return alive


async def _held_for(driver, sites: set) -> list:
    return [cookie for cookie in await driver.cookies() if _domain(cookie) in sites]


async def _drop(driver, held: list) -> None:
    if held:
        await driver.clear(held)


async def _load_sign_in(browser, row: dict, live: list, sites: set) -> list:
    """Put the stored sign-in into the browser. Returns the cookie names the browser rejected."""
    held = await _held_for(browser, sites)
    to_add = live
    if not row.get('browser_at'):
        # Never loaded (or replaced since): start from a clean jar for these sites.
        await _drop(browser, held)
    else:
        # Already loaded before: the browser's (renewed) values stay, only missing cookies are added.
        present = {_key(cookie) for cookie in held}
        to_add = [cookie for cookie in live if _key(cookie) not in present]
    if not to_add:
        return []
    return await browser.add(to_add)


async def _open_locked(vault, browser, row: dict, url: str, stored: list, live: list) -> dict:
    """The part of open_signed_in that drives the browser; the caller holds `_LOCK`."""
    name, row_id = row['name'], row['id']
    sites = {_domain(cookie) for cookie in stored}
    refused = await _load_sign_in(browser, row, live, sites)
    if await _off_loop(vault.claim_browser, row_id):
        _hide_from_bots()
    page_text = await browser.navigate(url)
    if page_text.startswith(_ERROR_PREFIX):
        note = _scrub(page_text[len(_ERROR_PREFIX) :], stored)
        await _off_loop(vault.mark, row_id, 'error', note, True)
        return _failure(note, name)
    final_url, title = _page(page_text)
    signed_out = login_vault.looks_signed_out(final_url, title)
    if signed_out:
        note = _say('Trang chuyển về màn đăng nhập', 'The site sent us to its sign-in page')
        await _off_loop(vault.mark, row_id, 'signed_out', note, True)
        # Released, so the next open loads the whole stored copy again.
        await _off_loop(vault.release_browser, row_id)
        return _failure(note, name, signed_out=True, final_url=final_url, title=title)
    await _off_loop(vault.mark, row_id, 'ok', title[:120], True)
    if final_url:
        # Only a page we could actually read counts as signed in.
        renewed = merge(stored, await _held_for(browser, sites))
        if renewed != stored:
            await _off_loop(vault.save_browser_cookies, row_id, renewed)
    return {
        'ok': True,
        'login': name,
        'login_id': row_id,
        'browser': browser.label,
        'namespace': browser.namespace,
        'final_url': final_url,
        'title': title,
        'page': _scrub_page(page_text, stored),
        'refused': refused,
    }


async def open_signed_in(url: str, login: str = '') -> dict:
    """Load the sign-in for `url` into the browser and open the page there.

    Success gives ok, login, login_id, browser, namespace, final_url, title, page and refused; a failure
    gives ok False with error, plus login and signed_out when they apply."""
    store = login_vault.current()
    if store is None:
        return _failure(_say('Trang Cookies chưa sẵn sàng', 'The Cookies page is not ready'))
    address = str(url or '').strip()
    if not address.lower().startswith(('http://', 'https://')):
        return _failure(
            _say(
                'url phải bắt đầu bằng http:// hoặc https://',
                'url must start with http:// or https://',
            )
        )
    row, stored, problem = await _off_loop(store.pick, address, login, True, True)
    if problem:
        return _failure(problem)
    try:
        driver = await find()
    except BrowserError as exc:
        return _failure(str(exc), row['name'])
    live = _not_expired(stored, time.time())
    async with _LOCK:
        try:
            return await _open_locked(store, driver, row, address, stored, live)
        except BrowserError as exc:
            return _failure(
                _say(
                    f'Trình duyệt chưa nhận được đăng nhập: {exc}',
                    f'The browser did not take the sign-in: {exc}',
                ),
                row['name'],
            )
        except login_vault.VaultError as exc:
            return _failure(str(exc), row['name'])


def _scrub_page(page_text: str, cookies) -> str:
    """The page as Playwright described it. A page may print its own cookies, so the values this module
    loaded are still masked and never reach the model through this tool."""
    return _mask(page_text, cookies, 8)[:MAX_PAGE]


def _hide_from_bots():
    try:
        import mcp_hub

        mcp_hub.drop_bot_cache()
    except Exception as exc:  # noqa: BLE001 - the cached list also refreshes on its own TTL
        print(f'[browser_login] bot cache: {type(exc).__name__}: {exc}', file=sys.stderr)


async def forget(domains) -> str:
    """Remove every cookie of these sites from the browser. "" when nothing is left there, else the reason."""
    wanted = {str(domain or '').lstrip('.').lower() for domain in (domains or [])}
    if not wanted:
        return ''
    try:
        target = await find()
    except BrowserError as exc:
        # Without a browser connection no model can drive that profile either.
        return '' if exc.missing else str(exc)
    async with _LOCK:
        try:
            await _drop(target, await _held_for(target, wanted))
        except BrowserError as exc:
            return str(exc)
    return ''
