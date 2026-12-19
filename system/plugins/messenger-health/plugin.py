"""System plugin: a Messenger health check every engine can call.

A Page bot that stops answering is nearly always a Meta-side problem: a user token where a Page
token belongs, a missing permission, an app webhook without the `messages` field, or a Page that
is not subscribed to the app. `messenger_check` walks the same list as the Connections page card
(`messenger_setup.run_checks`). `messenger_repair` registers the webhook and the Page subscription
again, which changes settings on Meta, so it needs `min_mode: full`.

No token or app secret ever appears in a result."""

from __future__ import annotations

import json
from urllib.parse import urlsplit, urlunsplit

_QUICK_TUNNEL_SUFFIX = '.trycloudflare.com'
# An unsigned GET normally fails verification with 403; these statuses all prove the receiver
# is there.
_REACHED_STATUSES = (200, 400, 403, 405)
_STATUS_WORD = {True: 'ok', False: 'FAIL', None: 'warn'}
_URL_ERRORS = (ImportError, AttributeError, TypeError, ValueError)


def _is_quick_tunnel(parts, *, origin_only: bool) -> bool:
    """An https quick-tunnel address without credentials (and, for the live one, nothing but
    the host on the default port)."""
    host = parts.hostname
    plain = (
        parts.scheme == 'https'
        and bool(host)
        and host.endswith(_QUICK_TUNNEL_SUFFIX)
        and not parts.username
        and not parts.password
    )
    if not plain or not origin_only:
        return plain
    bare = parts.path in ('', '/') and not parts.query and not parts.fragment
    return parts.port in (None, 443) and bare


def _tunnel_running(state: dict) -> bool:
    return (
        state.get('enabled') is True
        and state.get('mode') == 'quick'
        and state.get('state') == 'running'
    )


def _live_callback(stored: str) -> str | None:
    """The callback rebased on the running quick tunnel, None when it should stay as it is."""
    saved = urlsplit(stored)
    if not _is_quick_tunnel(saved, origin_only=False):
        return None
    from remote_tunnel import MANAGER

    status = MANAGER.status()
    live = urlsplit(str(status.get('url') or ''))
    if not (_tunnel_running(status) and _is_quick_tunnel(live, origin_only=True)):
        return None
    return urlunsplit((live.scheme, live.netloc, saved.path, saved.query, saved.fragment))


def _expected_webhook_url(stored: str) -> str:
    """Move a quick-tunnel callback to the tunnel address running now, keeping the receiver path
    (and query) chosen for the account. Anything else is returned unchanged."""
    try:
        rebased = _live_callback(stored)
    except _URL_ERRORS:
        rebased = None
    return rebased or stored


async def _webhook_reachable(client, url: str) -> dict:
    """Probe the callback with an unsigned GET; reaching the receiver is all that is asked."""
    from httpx import RequestError

    if not url.startswith('https://'):
        return {'ok': False, 'detail': 'HTTPS callback required'}
    try:
        reply = await client.get(url, timeout=8, follow_redirects=False)
    except RequestError:
        return {'ok': False, 'detail': 'HTTPS callback unreachable (DNS, TLS or network)'}
    code = reply.status_code
    return {
        'ok': code in _REACHED_STATUSES,
        'detail': f'HTTP {code}; no verification token or message sent',
    }


def _accounts(page: str = ''):
    """Messenger accounts, narrowed to the one whose page id, account id or label is `page`."""
    from channel_accounts import list_accounts

    every = list_accounts(channel='messenger')
    if not page:
        return list(every)
    return [
        account
        for account in every
        if page
        in (
            str(account.get('external_id') or ''),
            str(account.get('id') or ''),
            str(account.get('label') or ''),
        )
    ]


def _row(item: dict) -> dict:
    """One checklist item in the shape the tool returns."""
    passed = item['ok']
    return {
        'check': item['label'],
        'status': _STATUS_WORD[passed],
        'detail': item['detail'],
        'fix': '' if passed is True else item['fix'],
    }


async def _app_id_of(client, meta: dict, token: str) -> str:
    """The Meta app id saved for the account, or the one the token itself reports."""
    known = meta.get('app_id', '')
    if known:
        return known
    from messenger_setup import debug_token

    info = await debug_token(client, token)
    return info.get('app_id', '') if info.get('ok') else ''


async def _check_page(client, account, repair: bool, verify: str, probes: dict) -> dict:
    """Check (and with `repair`, fix) one Messenger account; `probes` caches reachability per URL."""
    from channel_accounts import get_token, update_account
    from chatbot_store import bots_using_account
    from messenger_bot import registered, split_credentials
    from messenger_setup import inbound_check, run_checks
    from messenger_setup import repair as repair_on_meta

    creds = split_credentials(get_token(account['id']))
    page_id, token, secret = creds['page_id'], creds['access_token'], creds['app_secret']
    meta = account.get('meta') or {}
    app_id = await _app_id_of(client, meta, token)
    saved_url = str(meta.get('webhook_url') or '')
    url = _expected_webhook_url(saved_url)

    errors = []
    if repair and not (app_id and verify):
        errors.append(
            'App id or verify token unknown; reconnect the Page from the Connections page.'
        )
    elif repair:
        fixed = await repair_on_meta(client, page_id, token, app_id, secret, url, verify)
        errors = fixed.get('errors', [])

    on_duty = page_id in registered() or any(
        bot.get('enabled') for bot in bots_using_account(account['id'])
    )
    report = await run_checks(client, page_id, token, secret, app_id, url, on_duty)
    items = report.setdefault('items', [])

    # The shared app callback is probed once per run, however many Pages use it.
    if url not in probes:
        probes[url] = await _webhook_reachable(client, url)
    probe = probes[url]
    items.append(
        {
            'label': 'Đường HTTPS webhook truy cập được',
            'ok': probe['ok'],
            'detail': probe['detail'],
            'fix': 'Kiểm tra tunnel hoặc tên miền, rồi kiểm lại trước khi sửa đăng ký Meta.',
        }
    )
    if probe['ok'] is not True:
        report['ok'] = False

    # Real delivery: compare the Page's own inbox with NAOTA's; repair files what was missed.
    delivery = await inbound_check(client, account['id'], page_id, token, secret, repair=repair)
    report['items'].append(delivery['item'])
    if delivery['item']['ok'] is False:
        report['ok'] = False

    moved = url != saved_url
    if repair and moved and not errors and report.get('ok') is True:
        kept, _ = update_account(account['id'], {'meta': {'webhook_url': url}})
        if not kept:
            errors.append(
                'Meta callback updated, but the expected callback could not be saved locally.'
            )
            report['ok'] = False

    return {
        'account': account.get('label'),
        'page_id': page_id,
        'page_name': report.get('page_name'),
        'ok': report.get('ok'),
        'repair_errors': errors,
        'items': [_row(item) for item in report.get('items', [])],
    }


async def _run(arguments, repair: bool):
    """Check every matching Messenger account and return the JSON text of the result."""
    import config
    from httpx import AsyncClient

    wanted = str((arguments or {}).get('page') or '').strip()
    accounts = _accounts(wanted)
    if not accounts:
        missing = {
            'ok': False,
            'error': 'No Messenger account matches. Connect a Page on the Connections page '
            '(card Facebook Messenger) first.',
        }
        return json.dumps(missing, ensure_ascii=False)
    messenger_cfg = config.read_settings().get('messenger') or {}
    verify = str(messenger_cfg.get('verify_token') or '')
    probes = {}
    async with AsyncClient(timeout=25) as client:
        pages = [await _check_page(client, acc, repair, verify, probes) for acc in accounts]
    return json.dumps({'ok': True, 'pages': pages}, ensure_ascii=False)


async def _check(args, ctx):
    return await _run(args, repair=False)


async def _repair(args, ctx):
    return await _run(args, repair=True)


_SCHEMA = {
    'type': 'object',
    'properties': {
        'page': {
            'type': 'string',
            'description': 'Page ID, account id or account label. Empty = every Messenger account.',
        }
    },
}

_CHECK_HELP = (
    "Check a Facebook Page's Messenger bot connection: Page token, permissions, expiry, App "
    'secret, the app webhook pointing at Naota with the messages field, the Page subscribed to '
    "the app, a bot on duty, the HTTPS address reachable, and whether the customers' messages of "
    'the last 24 hours on the Page actually reached Naota. A quick link follows the running '
    'tunnel address. Use when the Messenger bot does not answer customers or messages seem '
    'missing. Returns ok/FAIL/warn rows with the fix.'
)
_REPAIR_HELP = (
    'Repair the Messenger connection: register the Meta app webhook again, subscribe the Page '
    "to the app again, file the customers' messages Naota missed in the inbox (the bot does not "
    'answer them), then check again. Changes settings on Meta. Call only when messenger_check '
    'reports FAIL on the webhook, Page subscription or customer messages rows.'
)


_TOOLS = (
    {
        'name': 'messenger_check',
        'description': _CHECK_HELP,
        'handler': _check,
        'min_mode': 'readonly',
    },
    {
        'name': 'messenger_repair',
        'description': _REPAIR_HELP,
        'handler': _repair,
        'min_mode': 'full',
    },
)


def register(ctx):
    for tool in _TOOLS:
        ctx.register_tool(**tool, schema=_SCHEMA)
