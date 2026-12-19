"""Inbox channels and channel accounts: one API that serves EVERY channel the same way.

The Conversations page used to ask `/conversations/channels` and get two differently shaped
lists (bots one way, personal Zalo another), while the Chatbot page asked `/chatbots` which
channels existed. Now:

    GET  /channels                          the channel TYPES Naota supports, with capabilities
    GET  /channels/accounts                 EVERY channel account, in ONE shape
    POST /channels/verify-token             ask the platform which bot a token is; refuse dups
    POST /channels/accounts                 add a token account (kind=bot channels)
    POST /channels/accounts/{id}/update     change label or token
    POST /channels/accounts/{id}/rotate-key new key for a channel whose key Naota generates
    POST /channels/accounts/{id}/watch      inbox recording on/off (kind=account channels)
    POST /channels/accounts/{id}/delete     delete a token account
    POST /channels/accounts/{id}/bot        choose the bot on duty for it (Chatbot v5, Channels)
    POST /channels/no-bot                   mark an account "No bot needed" (Chatbot v5)

Account ids here are RAW ids (`acc_...`, migrated `bot_...`, or a Zalo connection id). The
conversation store keys accounts as f"{channel}:{raw id}", and every row carries both (`id`
and `account_key`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from fastapi import APIRouter, Form
from fastapi.responses import JSONResponse

import channel_accounts
import channels
import chatbot_store
import conversations
import localefmt

router = APIRouter()


@dataclass
class ChannelsDeps:
    # chatbot_runtime.status
    bot_status: Callable[[str], dict]
    # The owner's MAIN Telegram bot token (Channels page), so it is never reused as a
    # dedicated bot.
    main_bot_token: Callable[[], str]
    # Same guard for the owner's Zalo Bot on the Admin channels page.
    main_zalo_token: Callable[[], str] = None


_DEPS: 'ChannelsDeps' = None  # type: ignore

_INVALID_TOKEN = ('Token không hợp lệ', 'Invalid token')


def _400(msg: str, **them):
    payload = {'ok': False, 'error': msg}
    payload.update(them)
    return JSONResponse(payload, status_code=400)


def _404(msg: str = channel_accounts.LOI_KHONG_CO):
    text = msg
    if text == channel_accounts.LOI_KHONG_CO:
        text = localefmt.chu(text, 'No channel account with that id')
    return JSONResponse({'ok': False, 'error': text}, status_code=404)


def _refused_token(result: dict):
    """400 for a credential the channel rejected, with its code (default invalid_credentials)."""
    return _400(
        result.get('error') or localefmt.chu(*_INVALID_TOKEN),
        code=result.get('code') or 'invalid_credentials',
    )


def _bat(v) -> bool:
    return str(v or '').strip().lower() not in ('', '0', 'false', 'off', 'no')


def _channel_id(value) -> str:
    return str(value or '').strip().lower()


def _restart(bot_id: str) -> None:
    if _DEPS and getattr(_DEPS, 'restart_bot', None):
        _DEPS.restart_bot(bot_id)


def _generated_key(channel: str) -> bool:
    """True when the channel's secret is a key Naota generates (`GENERATED_KEY`, internal API)."""
    mod = channels.module(_channel_id(channel))
    return bool(getattr(mod, 'GENERATED_KEY', False))


def _create_generated(channel: str, label: str, brain: str):
    """Create an account on a generated-key channel. The raw key appears in this response only:
    the store keeps just its hash, so the owner copies it now or rotates it later."""
    channel_id = _channel_id(channel)
    mod = channels.module(channel_id)
    raw, stored = mod.new_key()
    meta = dict(mod.default_settings())
    meta.update(mod.key_meta(raw))
    record = {
        'channel': channel_id,
        'token': stored,
        'label': label,
        'external_id': '',
        'meta': meta,
        'brain': brain,
    }
    account_id, error = channel_accounts.create_account(record)
    if error:
        return _400(error)
    return {
        'ok': True,
        'id': account_id,
        'account': channel_accounts.get_account(account_id),
        'secret': raw,
    }


def _bot_owners() -> dict:
    """{account id: the bot serving it}."""
    owners = {}
    for bot in chatbot_store.list_bots():
        for account_id in chatbot_store.account_ids_of(bot):
            owners[account_id] = bot
    return owners


def _live_status(bot, account_id: str) -> dict:
    """The poller state of `bot` on this exact account (or the bot's overall status)."""
    status = {}
    if bot:
        try:
            status = _DEPS.bot_status(bot['id']) if _DEPS else {}
        except Exception:
            status = {}
        per_account = status.get('accounts') or []
        status = next((x for x in per_account if x.get('account_id') == account_id), status)
    return status


def _token_account_row(entry, account: dict, bot, recorded: dict, caps: dict) -> dict:
    status = _live_status(bot, account['id']) or {}
    owner = bot or {}
    key = f'{entry.id}:{account["id"]}'
    counts = recorded.get(key) or {}
    return {
        'id': account['id'],
        'account_key': key,
        'kind': 'bot',
        'channel': entry.id,
        'channel_label': entry.nhan,
        'logo': entry.logo,
        'mau': entry.mau,
        'label': account.get('label') or account.get('external_id') or entry.nhan,
        'external_id': account.get('external_id') or '',
        'tien_to_ten': entry.tien_to_ten,
        'token_set': bool(account.get('token_set')),
        'meta': account.get('meta') or {},
        # The bot on duty, and its poller's live state on THIS account.
        'bot_id': owner.get('id') or '',
        'bot_name': owner.get('name') or '',
        'bot_icon': owner.get('icon') or '',
        'bot_enabled': bool(owner.get('enabled')),
        # Brain of the bot on duty. Channel accounts are global (a token is a real account out
        # in the world) while each bot lives in one brain, so this list always mixes bots of
        # every brain; without the brain a user sees a bot name and cannot find it, since the
        # Chatbot page only lists the open brain's bots (a bug we hit).
        'bot_brain': owner.get('brain') or '',
        # The account's OWN brain, which exists even with no bot yet. Empty = unassigned, and
        # the card shows in every brain until a bot takes it.
        'brain': account.get('brain') or '',
        # Is this the bot's ONLY account? Removing it leaves the bot without a token and
        # unable to start, so the delete question has to say so.
        'bot_mot_tk': bool(bot) and len(chatbot_store.account_ids_of(bot)) <= 1,
        'state': status.get('state') or ('off' if bot else 'chua_gan'),
        'loi': status.get('last_error') or '',
        'lan_cuoi': status.get('last_at') or 0,
        # A bot records into the inbox while it is on; there is no separate switch.
        'watch': None,
        'ghi': bool(owner.get('enabled')),
        'so_hoi_thoai': int(counts.get('so_hoi_thoai') or 0),
        'chua_doc': int(counts.get('chua_doc') or 0),
        'nang_luc': caps,
        'xoa_duoc': not bot,
        'sua_duoc': True,
    }


def _signin_account_row(entry, account: dict, owner: dict, recorded: dict, caps: dict) -> dict:
    key = f'{entry.id}:{account["id"]}'
    counts = recorded.get(key) or {}
    # A bot can serve personal Zalo too, and an enabled bot keeps the reader running even with
    # the recording switch off, so "running" counts the bot as well.
    running = bool(account.get('theo_doi')) or bool(owner.get('enabled'))
    if account.get('loi'):
        state = 'error'
    elif running:
        state = 'running'
    else:
        state = 'off'
    return {
        'id': account['id'],
        'account_key': key,
        'kind': 'account',
        'channel': entry.id,
        'channel_label': entry.nhan,
        'logo': entry.logo,
        'mau': entry.mau,
        'label': account.get('label') or entry.nhan,
        'external_id': '',
        'tien_to_ten': '',
        'token_set': True,
        'meta': {},
        'bot_id': owner.get('id') or '',
        'bot_name': owner.get('name') or '',
        'bot_icon': owner.get('icon') or '',
        'bot_enabled': bool(owner.get('enabled')),
        'bot_brain': owner.get('brain') or '',
        'brain': '',  # a Connections-page sign-in belongs to no brain
        'state': state,
        'loi': account.get('loi') or '',
        'lan_cuoi': account.get('lan_cuoi') or 0,
        'watch': bool(account.get('theo_doi')),
        'ghi': running,
        'so_hoi_thoai': int(counts.get('so_hoi_thoai') or 0),
        'chua_doc': int(counts.get('chua_doc') or 0),
        'nang_luc': caps,
        'xoa_duoc': False,
        'sua_duoc': False,
    }


def _tai_khoan_thong_nhat(brain: str = '') -> list:
    """Every channel account in ONE shape. Nothing branches on a channel's name: each kind has
    its own way of LISTING accounts, but the rows look alike.

    Empty `brain` means every brain. With a brain only that brain's BOT accounts come back
    (plus unassigned ones). `kind == "account"` rows (personal Zalo) are never filtered: they
    are Connections-page sign-ins that belong to no brain, so filtering would hide a real
    channel.
    """
    recorded = {row['id']: row for row in conversations.tai_khoan()}
    owners = _bot_owners()
    rows = []
    for entry in channels.danh_sach():
        mod = channels.module(entry.id)
        caps = dict(entry.nang_luc)
        if entry.kind == 'bot':
            for account in channel_accounts.list_accounts(entry.id, brain=brain):
                bot = owners.get(account['id'])
                rows.append(_token_account_row(entry, account, bot, recorded, caps))
        elif entry.kind == 'account' and mod and callable(getattr(mod, 'tai_khoan', None)):
            for account in mod.tai_khoan():
                owner = owners.get(account['id']) or {}
                rows.append(_signin_account_row(entry, account, owner, recorded, caps))
        # kind == "webhook" has no channel yet; one would list itself through `tai_khoan()`.
    # Chatbot v5: accounts the owner marked "No bot needed" (Channels tab) are not open jobs.
    no_bot = conversations.no_bot_accounts()
    for row in rows:
        row['no_bot'] = row['account_key'] in no_bot
    return rows


def _release_from_bots(account_id: str):
    """Detach the account from every bot serving it. A bot that keeps other accounts reloads its
    poller; a bot left with none is switched off (no token, nothing to serve).

    Returns (name of the bot switched off, error)."""
    switched_off = ''
    for bot in chatbot_store.bots_using_account(account_id):
        remaining = [aid for aid in chatbot_store.account_ids_of(bot) if aid != account_id]
        ok, error = chatbot_store.update_bot(bot['id'], {'account_ids': remaining})
        if not ok:
            return switched_off, error
        if remaining:
            # A running poller still holds the removed account until it reloads.
            if bot.get('enabled'):
                _restart(bot['id'])
            continue
        # No account left means no token, so the bot could never start again. Turn it fully
        # off so the settings tell the truth instead of showing an "on" bot serving nothing.
        chatbot_store.set_enabled(bot['id'], False)
        if _DEPS and getattr(_DEPS, 'stop_bot', None):
            _DEPS.stop_bot(bot['id'])
        switched_off = bot.get('name') or ''
    return switched_off, ''


async def _unsubscribe_meta_page(account_id: str) -> dict:
    """Removing a Facebook Page: ask Meta to stop delivering its messages and comments to this
    app's webhook. Otherwise Meta keeps calling and, once the last app secret is gone, each call
    fails the signature check. Best effort: the Page leaves Naota whatever Meta says.

    Returns {"meta_unsubscribed": bool} for Messenger, {} for other channels."""
    account = channel_accounts.get_account(account_id) or {}
    if account.get('channel') != 'messenger':
        return {}
    try:
        import httpx
        import messenger_bot

        creds = messenger_bot.split_credentials(channel_accounts.get_token(account_id))
        if not (creds.get('page_id') and creds.get('access_token')):
            return {'meta_unsubscribed': False}
        async with httpx.AsyncClient(timeout=15) as client:
            answer = await messenger_bot.unsubscribe_page(
                client, creds['page_id'], creds['access_token']
            )
        return {'meta_unsubscribed': bool(answer.get('ok'))}
    except Exception as exc:  # noqa: BLE001 - removing it locally must not wait on Meta
        print(f'[messenger unsubscribe] {type(exc).__name__}: {exc}')
        return {'meta_unsubscribed': False}


def _modules_matching(wanted: str):
    """(spec, module) of registry channels, limited to `wanted` when it is set."""
    for entry in channels.danh_sach():
        if wanted and entry.id != wanted:
            continue
        yield entry, channels.module(entry.id)


def register(app, deps: ChannelsDeps):
    global _DEPS
    _DEPS = deps

    @router.get('/channels')
    async def channels_list():
        """Channel types Naota supports, with capabilities and how to connect; the UI draws
        from this."""
        return {'ok': True, 'channels': channels.cho_giao_dien()}

    @router.get('/channels/accounts')
    async def channels_accounts(channel: str = '', brain: str = '', tat_ca: str = ''):
        """`brain` limits bot accounts to that brain; `tat_ca=1` drops the filter.

        Passing nothing still means EVERY brain, which internal code and older callers expect.
        """
        show_all = bool(_bat(tat_ca))
        brain_filter = '' if show_all else str(brain or '').strip()
        rows = _tai_khoan_thong_nhat(brain=brain_filter)
        wanted = _channel_id(channel)
        if wanted:
            rows = [row for row in rows if row['channel'] == wanted]
        return {
            'ok': True,
            'accounts': rows,
            'channels': channels.cho_giao_dien(),
            'brain': brain_filter,
            'tat_ca': show_all,
        }

    @router.post('/channels/verify-token')
    async def channels_verify_token(
        channel: str = Form(...),
        token: str = Form(...),
        account_id: str = Form(''),
        bot_id: str = Form(''),
    ):
        """Ask the platform which bot owns the token (getMe) and refuse duplicates, through the
        channel's module."""
        return await verify_token(channel, token, account_id=account_id, bot_id=bot_id)

    @router.post('/channels/accounts')
    async def channels_account_create(
        channel: str = Form(...),
        token: str = Form(''),
        label: str = Form(''),
        bot_username: str = Form(''),
        brain: str = Form(''),
        dup_ack: str = Form(''),
    ):
        """Add a token account; verified here when the form did not verify it (no bot_username)."""
        channel = _channel_id(channel)
        if _generated_key(channel):
            return _create_generated(channel, label, brain)
        external_id = str(bot_username or '').strip()
        meta = {}
        prepared = _prepare_token(channel, token, None)
        if prepared is not None:
            if not prepared.get('ok'):
                return _refused_token(prepared)
            # A channel that rewrites its credential is always verified here, whatever username
            # the form sent along.
            token = prepared['token']
            external_id = ''
        if not external_id:
            checked = await verify_token(channel, token)
            if isinstance(checked, JSONResponse):
                return checked
            if not checked.get('ok'):
                return _refused_token(checked)
            external_id = checked.get('username') or ''
            for field_name in ('vao_duoc_nhom', 'account_type', 'bot_name'):
                if field_name in checked:
                    meta[field_name] = checked[field_name]
            meta.update(checked.get('meta') or {})
            refusal = _covered_network_refusal(channel, checked.get('network'), dup_ack)
            if refusal:
                return refusal
            if checked.get('network'):
                meta['network'] = checked['network']
        new_id, error = channel_accounts.create_account(
            {
                'channel': channel,
                'token': token,
                'label': label,
                'external_id': external_id,
                'meta': meta,
                # The account belongs to the brain it was added from. None given = unassigned,
                # shown in every brain until a bot takes it.
                'brain': brain,
            }
        )
        if error:
            return _400(error)
        return {'ok': True, 'id': new_id, 'account': channel_accounts.get_account(new_id)}

    @router.post('/channels/accounts/{account_id}/rotate-key')
    async def channels_account_rotate_key(account_id: str):
        """New key for an account whose key Naota generates (internal API). The old key dies at
        once, because every call is hashed against the stored hash, so no restart is needed. The
        new key is shown once."""
        account = channel_accounts.get_account(account_id)
        if not account:
            return _404()
        channel_id = account.get('channel') or ''
        mod = channels.module(channel_id)
        if not _generated_key(channel_id):
            return _400(
                localefmt.chu(
                    'Kênh này không có khoá do Naota sinh.',
                    'This channel has no key generated by Naota.',
                )
            )
        raw, stored = mod.new_key()
        meta = dict(account.get('meta') or {})
        meta.update(mod.key_meta(raw))
        ok, error = channel_accounts.update_account(account_id, {'token': stored, 'meta': meta})
        if not ok:
            return _400(error)
        return {'ok': True, 'account': channel_accounts.get_account(account_id), 'secret': raw}

    @router.post('/channels/accounts/{account_id}/update')
    async def channels_account_update(
        account_id: str,
        label: str = Form(''),
        token: str = Form(''),
        bot_username: str = Form(''),
        brain: str = Form(None),
        settings: str = Form(None),
        dup_ack: str = Form(''),
    ):
        changes = {}
        current = channel_accounts.get_account(account_id)
        channel_id = (current or {}).get('channel') or ''
        mod = channels.module(channel_id)
        if current and _generated_key(channel_id) and token.strip():
            # The stored secret is the HASH of a generated key; a pasted value matches no call.
            return _400(
                localefmt.chu(
                    'Khoá của kênh này do Naota sinh: dùng nút Xoay khoá.',
                    "Naota generates this channel's key: use Rotate key.",
                )
            )
        # Numeric account settings, for any module that declares them (not only generated keys).
        if current and isinstance(settings, str) and callable(getattr(mod, 'clean_settings', None)):
            cleaned, error = mod.clean_settings(settings)
            if error:
                return _400(error)
            changes['meta'] = {**(current.get('meta') or {}), **cleaned}
        prepared = None
        if current and token.strip():
            prepared = _prepare_token(channel_id, token, channel_accounts.get_token(account_id))
        if prepared is not None:
            if not prepared.get('ok'):
                return _refused_token(prepared)
            token = prepared['token']
            checked = await verify_token(channel_id, token, account_id=account_id)
            if isinstance(checked, JSONResponse):
                return checked
            if not checked.get('ok'):
                return _refused_token(checked)
            bot_username = checked.get('username') or ''
            # Keeping the network the account already had is not asked again. An account saved
            # before this check existed (no network recorded) passes only with an unchanged
            # identity: it can be re-saved, never repointed to another account on a covered
            # network without the acknowledgement.
            recorded = str((current.get('meta') or {}).get('network') or '')
            unchanged_identity = bool(current.get('external_id')) and str(
                checked.get('username') or ''
            ) == str(current.get('external_id'))
            network = checked.get('network')
            if network and network != recorded:
                refusal = _covered_network_refusal(
                    channel_id, network, dup_ack, legacy=not recorded and unchanged_identity
                )
                if refusal:
                    return refusal
            if checked.get('meta'):
                base = changes.get('meta') or current.get('meta') or {}
                changes['meta'] = {**base, **checked['meta']}
            if network:
                base = changes.get('meta') or current.get('meta') or {}
                changes['meta'] = {**base, 'network': network}
        if label.strip():
            changes['label'] = label
        # `brain` absent = left alone (older clients keep their behaviour); an empty string
        # unassigns the account so it shows in every brain again.
        if isinstance(brain, str):
            changes['brain'] = brain.strip()
        if token.strip():
            changes['token'] = token
            if bot_username.strip():
                changes['external_id'] = bot_username
        ok, error = channel_accounts.update_account(account_id, changes)
        if not ok:
            return _404(error) if error == channel_accounts.LOI_KHONG_CO else _400(error)
        # A new token only takes effect once the running poller restarts.
        if token.strip():
            for bot in chatbot_store.bots_using_account(account_id):
                if bot.get('enabled'):
                    _restart(bot['id'])
        return {'ok': True, 'account': channel_accounts.get_account(account_id)}

    @router.post('/channels/accounts/{account_id}/watch')
    async def channels_account_watch(account_id: str, on: str = Form('1'), channel: str = Form('')):
        """Inbox recording on/off for a kind=account channel. Bot channels have no such switch
        (a bot records while it runs) and get a 400 that says so."""
        switchable = [
            (entry, mod)
            for entry, mod in _modules_matching(_channel_id(channel))
            if entry.kind == 'account' and mod and callable(getattr(mod, 'bat', None))
        ]
        for _entry, mod in switchable:
            result = mod.bat(account_id, _bat(on))
            if result.get('ok'):
                return result
        if channel_accounts.get_account(account_id):
            return _400(
                localefmt.chu(
                    'Tài khoản bot ghi vào hộp thư khi bot đang bật; không có công tắc riêng.',
                    'A bot account writes to the inbox while its bot is on; it has no separate '
                    'switch.',
                )
            )
        return _404(
            localefmt.chu(
                'không có tài khoản kênh nào id đó (hoặc đang tắt ở trang Kết nối)',
                'no channel account with that id (or it is off on the Connections page)',
            )
        )

    @router.post('/channels/accounts/{account_id}/import-history')
    async def channels_account_import_history(account_id: str, channel: str = Form('')):
        """Import a channel account's old messages into the inbox (personal Zalo for now). Runs
        only when the owner asks, never on its own."""
        wanted = _channel_id(channel)
        for _entry, mod in _modules_matching(wanted):
            importer = getattr(mod, 'nhap_lich_su', None) if mod else None
            if not callable(importer):
                continue
            result = await importer(account_id)
            if result.get('ok'):
                return result
            if wanted:
                return _400(result.get('loi') or '')
        return _404(
            localefmt.chu(
                'kênh này không nhập được tin cũ, hoặc không có tài khoản id đó',
                'this channel cannot import old messages, or there is no account with that id',
            )
        )

    @router.post('/channels/accounts/{account_id}/bot')
    async def channels_account_bot(account_id: str, bot_id: str = Form('')):
        """Chatbot v5 Channels tab: put bot `bot_id` on duty for this account, or none (empty).
        The account first leaves the bot that had it (one bot per account), under the same
        rules as removing it from that bot."""
        if not channel_accounts.get_account(account_id):
            return _404()
        chosen = chatbot_store.get_bot(bot_id) if bot_id else None
        if bot_id and not chosen:
            return JSONResponse(
                {'ok': False, 'error': localefmt.chu('Không có bot này', 'No such bot')},
                status_code=404,
            )
        serving = chatbot_store.bots_using_account(account_id)
        if chosen and [bot['id'] for bot in serving] == [bot_id]:
            return {'ok': True, 'bot_tat': ''}
        if chosen:
            # The cap is per channel (100 Facebook Pages, 20 for a polling channel), see
            # chatbot_store.
            error = chatbot_store.account_limit_error(
                chatbot_store.account_ids_of(chosen) + [account_id]
            )
            if error:
                return _400(error)
        switched_off, error = _release_from_bots(account_id)
        if error:
            return _400(error)
        channel_id = (channel_accounts.get_account(account_id) or {}).get('channel') or ''
        key = f'{channel_id}:{account_id}'
        conversations.set_account_bot(key, '')
        if chosen:
            ok, error = chatbot_store.update_bot(
                bot_id, {'account_ids': chatbot_store.account_ids_of(chosen) + [account_id]}
            )
            if not ok:
                return _400(error)
            if chosen.get('enabled'):
                _restart(bot_id)
            conversations.set_account_bot(key, bot_id)
            conversations.set_no_bot(key, False)
        return {'ok': True, 'bot_tat': switched_off}

    @router.post('/channels/no-bot')
    async def channels_no_bot(account_key: str = Form(...), on: str = Form('1')):
        """Mark a nick or Page "No bot needed" (Chatbot v5): its chats are only logged and it no
        longer counts as a job on the Channels tab. `account_key` is "<channel>:<raw id>" as
        GET /channels/accounts returns it."""
        key = str(account_key or '').strip()
        known = {row.get('account_key') for row in _tai_khoan_thong_nhat()}
        if key not in known:
            return _404()
        conversations.set_no_bot(key, _bat(on))
        return {'ok': True, 'account_key': key, 'no_bot': _bat(on)}

    @router.post('/channels/accounts/{account_id}/delete')
    async def channels_account_delete(account_id: str, go_khoi_bot: str = Form('')):
        """Delete a channel account; with `go_khoi_bot=1` it is first taken off the bot serving it.

        Why a flag instead of asking the user to detach it first: channel accounts are global
        but bots live in one brain, so the bot holding the account is often in ANOTHER brain
        than the open one. The old path (refuse, then jump to the Chatbot tab with that bot's
        form) dead-ended exactly there: the tab only loads the open brain's bots, could not find
        it, and told the user to "switch brain and retry" without saying which. Both records
        live in global stores, so the server is the right place to do it in one go.
        """
        serving = chatbot_store.bots_using_account(account_id)
        if serving and not _bat(go_khoi_bot):
            bot = serving[0]
            name = bot.get('name')
            # Enough data for the UI to word the RIGHT question (bot name, its brain, whether
            # this is its last account) without another round trip.
            return _400(
                localefmt.chu(
                    f'Tài khoản đang do bot "{name}" trực. Gỡ khỏi bot trước '
                    '(sửa bot, bỏ chọn tài khoản này) rồi mới xoá được.',
                    f'This account is served by bot "{name}". Remove it from the bot first '
                    '(edit the bot, untick this account) before deleting it.',
                ),
                bot_id=bot.get('id') or '',
                bot_name=bot.get('name') or '',
                bot_brain=bot.get('brain') or '',
                bot_mot_tk=len(chatbot_store.account_ids_of(bot)) <= 1,
            )
        switched_off, error = _release_from_bots(account_id)
        if error:
            return _400(error)
        meta_result = await _unsubscribe_meta_page(account_id)
        ok, error = channel_accounts.delete_account(account_id)
        if not ok:
            return _404(error)
        return {'ok': True, 'bot_tat': switched_off, **meta_result}

    app.include_router(router)


def _is_owner_token(channel_id: str, token: str) -> dict | None:
    """The refusal when `token` is one of the owner's own main bots, else None."""
    if not _DEPS:
        return None
    if channel_id == 'telegram':
        main = _DEPS.main_bot_token()
        if main and main == token:
            return {
                'ok': False,
                'error': localefmt.chu(
                    'Đây là token bot chính của bạn. Bot chuyên trách phải dùng một bot Telegram '
                    'RIÊNG (tạo thêm ở BotFather).',
                    'This is your main bot token. A dedicated bot must use a SEPARATE Telegram '
                    'bot (create another one in BotFather).',
                ),
            }
    # One Zalo Bot token on both the Admin channels page and a dedicated bot meant two pollers
    # splitting the messages, and the owner's admin chat vanished into the customer inbox.
    if channel_id == 'zalo' and _DEPS.main_zalo_token and _DEPS.main_zalo_token() == token:
        return {
            'ok': False,
            'error': localefmt.chu(
                'Đây là token bot Zalo của Kênh Admin. Bot chuyên trách phải dùng một bot Zalo '
                'RIÊNG. Muốn cộng sự trả lời trong chat admin thì gõ /agent <tên> ngay trong Zalo.',
                "This is the Admin channel's Zalo bot token. A dedicated bot must use a SEPARATE "
                'Zalo bot. To have a partner answer in the admin chat, type /agent <name> right '
                'in Zalo.',
            ),
        }
    return None


def _duplicate_refusal(entry, channel_id: str, username: str, account_id: str, bot_id: str):
    """The refusal when another account already holds this platform bot, else None. Editing the
    account itself (or the bot's own account on this channel) is not a duplicate."""
    skip = account_id
    if not skip and bot_id:
        bot_accounts = chatbot_store.account_ids_of(chatbot_store.get_bot(bot_id) or {})
        skip = next(
            (
                aid
                for aid in bot_accounts
                if (channel_accounts.get_account(aid) or {}).get('channel') == channel_id
            ),
            '',
        )
    holder = channel_accounts.owner_of(username, channel_id, exclude_id=skip)
    if not holder:
        return None
    users = chatbot_store.bots_using_account(holder['id'])
    if users:
        other = users[0]['name']
        return {
            'ok': False,
            'error': localefmt.chu(
                f'Bot {entry.nhan} "{username}" đã được bot "{other}" dùng rồi. Mỗi bot phải '
                'một token riêng.',
                f'{entry.nhan} bot "{username}" is already used by bot "{other}". Each bot needs '
                'its own token.',
            ),
        }
    label = holder.get('label')
    return {
        'ok': False,
        'error': localefmt.chu(
            f'Bot {entry.nhan} "{username}" đã là tài khoản "{label}" ở tab Bot. Chọn tài khoản '
            'đó thay vì dán lại token.',
            f'{entry.nhan} bot "{username}" is already account "{label}" in the Bot tab. Pick '
            'that account instead of pasting the token again.',
        ),
        'account_id': holder['id'],
    }


async def verify_token(channel: str, token: str, account_id: str = '', bot_id: str = ''):
    """Shared by /channels/verify-token and the older /chatbots/verify-token."""
    secret = (token or '').strip()
    if not secret:
        return _400(localefmt.chu('Thiếu token', 'Missing token'))
    channel_id = _channel_id(channel) or chatbot_store.KENH_DEFAULT
    entry = channels.spec(channel_id)
    mod = channels.module(channel_id)
    accepts_token = (
        entry is not None
        and entry.kind == 'bot'
        and mod
        and callable(getattr(mod, 'verify_token', None))
    )
    if not accepts_token:
        intro = localefmt.chu(
            f"Kênh '{channel_id}' không nhận token bot. Kênh có: ",
            f"Channel '{channel_id}' does not take a bot token. Available channels: ",
        )
        return _400(intro + ', '.join(channels.bot_token_ids()))
    own = _is_owner_token(channel_id, secret)
    if own:
        return own
    answer = await mod.verify_token(secret)
    if not answer.get('ok'):
        return {
            'ok': False,
            'code': answer.get('code') or 'invalid_credentials',
            'error': answer.get('error')
            or localefmt.chu(
                f'Token không hợp lệ ({entry.nhan} từ chối).',
                f'Invalid token ({entry.nhan} rejected it).',
            ),
        }
    username = answer.get('username') or ''
    duplicate = _duplicate_refusal(entry, channel_id, username, account_id, bot_id)
    if duplicate:
        return duplicate
    verified = {
        'ok': True,
        'username': username,
        'bot_name': answer.get('bot_name') or '',
        'channel': channel_id,
    }
    for field_name in ('vao_duoc_nhom', 'account_type'):
        if field_name in answer:
            verified[field_name] = answer[field_name]
    # Extra account meta a module wants stored (pack channels); only shown through PUBLIC_META.
    if isinstance(answer.get('meta'), dict):
        verified['meta'] = answer['meta']
    # The social network behind the account (a bridging pack channel), see
    # `_covered_network_refusal`.
    network = channels.clean_network(answer.get('network'))
    if network:
        verified['network'] = network
    return verified


def _covered_network_refusal(channel: str, network, ack: str, legacy: bool = False):
    """400 when an account would answer a network a CORE channel already answers and the owner
    has not acknowledged it.

    Messenger already answers Facebook and Instagram. A pack channel bridging many networks could
    connect the same Instagram account again, so one customer message would arrive twice and
    might be answered twice in the shop's name. The account form warns and sends
    `dup_ack=<network>` once the owner ticks the box; this check makes the warning impossible to
    bypass from outside the form. `legacy`: an account saved before the core recorded networks,
    edited without changing identity (same `external_id`), passes so it is never locked out; the
    caller decides that, and a repointed account is never legacy."""
    net = channels.clean_network(network)
    if not net or legacy:
        return None
    covered = channels.covered_networks()
    core_channel = covered.get(net)
    if core_channel is None or core_channel == channel:
        return None
    if str(ack or '').strip().lower() == net:
        return None
    core_spec = channels.spec(core_channel)
    via = core_spec.nhan if core_spec else core_channel
    title = net.capitalize()
    return _400(
        localefmt.chu(
            f'{title} đã nối qua kênh {via}. Nối thêm ở đây thì khách nhắn một lần, bot thấy hai '
            'lần và có thể trả lời hai lần. Hãy xác nhận trên form nếu vẫn muốn nối.',
            f'{title} is already connected through the {via} channel. Connecting it here too '
            'means one customer message arrives twice and may be answered twice. Confirm on the '
            'form if you still want it.',
        ),
        code='network_covered_by_core',
    )


def _prepare_token(channel: str, new: str, old):
    """Run the optional hook `prepare_token(new, old) -> {"ok", "token"} | {"ok": False, "error",
    "code"}`.

    It lets a channel turn what the form sent into the credential it stores (merge a partial
    edit into the stored one, refuse a switch of provider identity) before verification. None
    when the channel has no such hook."""
    hook = getattr(channels.module(channel), 'prepare_token', None)
    if not callable(hook):
        return None
    try:
        result = hook(str(new or ''), old)
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'error': f'{type(exc).__name__}: {exc}', 'code': 'invalid_credentials'}
    if isinstance(result, dict):
        return result
    return {'ok': False, 'code': 'invalid_credentials'}
