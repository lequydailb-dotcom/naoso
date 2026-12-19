"""Actions on an inbox row that act on the platform itself: profile, block, delete, leave a group.

These mirror the row menu of Messenger ("View profile", "Block", "Delete chat") for Facebook Pages
and for Zalo. What a platform's API permits decides what each action really does, and the
dashboard explains that before anyone clicks:

  - Profile. Messenger gives the name and picture through the User Profile API, never the
    person's profile link. Instagram gives the name, @username and picture, linked to
    instagram.com/<username>. A personal Zalo account gives display name, Zalo name, avatar and
    the phone number when the person shares it (`naota-zalo friend info`). Groups have no profile.
  - Block, offered on EVERY channel since the owner asked for it on 2026-11-20 ("chặn thì ở các
    kênh luôn"). Messenger uses the Page block list (`POST /<page>/blocked` with the PSID); a
    personal Zalo account uses `naota-zalo friend block`. Every other chat (Instagram, comments,
    Telegram, a Zalo group...) has no block in its API, so the block lives in Naota alone: the bot
    stays silent, the chat is hidden, and new messages neither bring it back nor count as unread.
    `unblock` reverses it, and on Messenger and Zalo it also lifts the platform block.
  - Leave (2026-11-20, owner: "nút rời nhóm ở zalo"): for a Zalo group the account belongs to,
    `naota-zalo group leave`.
  - Delete. For a Facebook or Instagram comment thread the top-level comment is deleted on the
    platform, taking its replies with it. Only the author can delete a Threads reply, so it is
    hidden under the post instead. On a personal Zalo account the conversation is deleted on Zalo
    (`naota-zalo conv delete`). Meta lets no app delete Messenger or Instagram direct messages, so
    only Naota's copy goes. In every case the conversation then leaves the Naota inbox. If the
    platform refuses, Naota deletes nothing either, so the owner can try again rather than lose
    track of something that is still online.

Every function takes a conversation in the shape `conversations.chi_tiet` returns and never
raises; failures come back as text.
"""

from __future__ import annotations

import json

import channel_accounts
import localefmt

PROFILE = 'profile'
BLOCK = 'block'
DELETE_REMOTE = 'delete_remote'
LEAVE = 'leave'
_CLI_TIMEOUT = 40
_REMOTE_DONE = {'ok': True, 'remote': True}
_LOCAL_ONLY = {'ok': True, 'remote': False}

# Comment and DM kinds on the Messenger channel, told apart by the chat id prefix.
_MESSENGER_PREFIXES = (('cmt:', 'fb_comment'), ('igc:', 'ig_comment'), ('ig:', 'ig_dm'))

# What each kind of chat can do on its platform; the dashboard reads this same table through
# `capabilities`. BLOCK here means blocked ON THE PLATFORM; any other chat can still be blocked
# inside Naota only (see `block`).
_CAN = {
    'messenger_dm': {PROFILE, BLOCK},
    'ig_dm': {PROFILE},
    'fb_comment': {DELETE_REMOTE},
    'ig_comment': {DELETE_REMOTE},
    'zalo_private': {PROFILE, BLOCK, DELETE_REMOTE},
    'zalo_group': {DELETE_REMOTE, LEAVE},
    # Threads: the profile is threads.net/@username, and since only the author can delete a
    # reply, "delete" hides it.
    'threads_comment': {PROFILE, DELETE_REMOTE},
}


def _account_key(conv: dict) -> str:
    """The account id without its "<channel>:" prefix."""
    key = str(conv.get('channel_account_id') or '')
    _prefix, sep, rest = key.partition(':')
    return rest if sep else key


def _chat_id(conv: dict) -> str:
    return str(conv.get('external_chat_id') or '')


def kind(conv: dict) -> str:
    """One of messenger_dm, fb_comment, ig_dm, ig_comment, zalo_private, zalo_group,
    threads_comment, or "" for any other chat."""
    channel = str(conv.get('channel') or '')
    if channel == 'messenger':
        chat = _chat_id(conv)
        return next(
            (name for prefix, name in _MESSENGER_PREFIXES if chat.startswith(prefix)),
            'messenger_dm',
        )
    if channel == 'zalo_personal':
        is_group = str(conv.get('chat_type') or '') == 'group'
        return 'zalo_group' if is_group else 'zalo_private'
    return 'threads_comment' if channel == 'threads' else ''


def _actions_for(conv: dict) -> set:
    return _CAN.get(kind(conv)) or set()


def _allowed(conv: dict, action: str) -> bool:
    return action in _actions_for(conv)


def capabilities(conv: dict) -> list:
    """The platform actions this chat supports, sorted (the dashboard shows matching buttons)."""
    return sorted(_actions_for(conv))


def _failure(message) -> dict:
    return {'ok': False, 'error': message}


def _not_offered(what: str) -> dict:
    return _failure(
        localefmt.chu(
            f'Kênh này không cho {what} qua Naota', f'This channel does not allow {what} from Naota'
        )
    )


def _page_credentials(conv: dict) -> dict:
    """page_id and access_token of the Messenger account behind the conversation."""
    import messenger_bot

    stored = channel_accounts.get_token(_account_key(conv))
    return messenger_bot.split_credentials(stored)


def _explain_graph(answer: dict, fallback: str) -> str:
    import messenger_bot

    problem = (answer or {}).get('error') or {}
    return messenger_bot._explain_error(
        problem.get('code'), problem.get('message') or fallback, problem.get('error_subcode')
    )


def _decode_reply(reply) -> dict:
    try:
        return reply.json() or {}
    except Exception:
        return {'error': {'message': f'HTTP {reply.status_code}'}}


async def _graph(
    method: str, path: str, token: str, params: dict | None = None, client=None
) -> dict:
    """One Graph API call. Network and decoding failures come back as {"error": {"message"}}."""
    import httpx
    import messenger_bot

    session = client if client is not None else httpx.AsyncClient(timeout=20)
    query = dict(params or {})
    query['access_token'] = token
    try:
        return _decode_reply(
            await session.request(method, f'{messenger_bot.GRAPH}/{path}', params=query)
        )
    except Exception as exc:
        return {'error': {'message': f'{type(exc).__name__}: {exc}'}}
    finally:
        if client is None:
            await session.aclose()


def _refused(answer: dict, success_key: str = 'success') -> bool:
    return bool(answer.get('error')) or not answer.get(success_key, True)


def _zalo_session(conv: dict) -> tuple:
    """(session {"home"}, error) for the personal Zalo account the conversation belongs to."""
    import zalo_cli
    import zalo_personal_channel as zc

    linked = zc.ket_noi_theo_id(_account_key(conv))
    home = zalo_cli.home_of(linked) if linked else ''
    if home:
        return {'home': home}, ''
    return None, localefmt.chu(
        'tài khoản Zalo này chưa đăng nhập hoặc đã tắt',
        'this Zalo account is not signed in or is off',
    )


async def _zalo(conv: dict, command: list, args: list, options=None):
    """Run one naota-zalo command for the conversation's account.

    Returns (ok, data, error text), or (None, None, error dict) when the account is not usable.
    """
    import zalo_cli

    session, problem = _zalo_session(conv)
    if not session:
        return None, None, _failure(problem)
    extra = {} if options is None else {'options': options}
    return await zalo_cli.run_cli(session, command, args, **extra, timeout=_CLI_TIMEOUT)


async def _zalo_action(conv: dict, command: list, args: list, done: dict, options=None) -> dict:
    """`done` when the command succeeds, otherwise the account or CLI error."""
    ok, _data, problem = await _zalo(conv, command, args, options)
    if ok is None:
        return problem
    return dict(done) if ok else _failure(str(problem or '')[:300])


def _threads_profile(base: dict) -> dict:
    handle = str(base['name'] or '').lstrip('@').strip()
    if not handle:
        note = localefmt.chu(
            'Chưa biết tên tài khoản Threads của người này.',
            "This person's Threads username is not known yet.",
        )
        return {**base, 'note': note}
    return {
        **base,
        'name': '@' + handle,
        'username': handle,
        'url': 'https://www.threads.net/@' + handle,
    }


async def _meta_profile(conv: dict, base: dict, instagram: bool) -> dict:
    creds = _page_credentials(conv)
    if not creds.get('access_token'):
        return _failure(
            localefmt.chu(
                'tài khoản Messenger này chưa có token', 'this Messenger account has no token'
            )
        )
    who = _chat_id(conv)
    if instagram:
        found = await _graph(
            'GET', who[3:], creds['access_token'], {'fields': 'name,username,profile_pic'}
        )
    else:
        found = await _graph(
            'GET', who, creds['access_token'], {'fields': 'name,first_name,last_name,profile_pic'}
        )
    if found.get('error'):
        return {**base, 'note': _explain_graph(found, 'profile lookup failed')}
    pieces = [part for part in (found.get('first_name'), found.get('last_name')) if part]
    name = found.get('name') or ' '.join(pieces) or base['name']
    result = {**base, 'name': str(name), 'picture': str(found.get('profile_pic') or '')}
    if instagram and found.get('username'):
        handle = str(found['username'])
        result['username'] = handle
        result['url'] = 'https://www.instagram.com/' + handle.strip('@/')
    if not instagram:
        result['note'] = localefmt.chu(
            'Facebook không cho ứng dụng lấy link trang cá nhân của khách.',
            "Facebook does not give apps a customer's profile link.",
        )
    return result


async def _zalo_profile(conv: dict, base: dict) -> dict:
    who = _chat_id(conv)
    ok, data, problem = await _zalo(conv, ['friend', 'info'], [who])
    if ok is None:
        return problem
    if not ok:
        return {**base, 'note': str(problem or '')[:200]}
    person = ((data or {}).get('changed_profiles') or {}).get(who) or {}
    return {
        **base,
        'name': str(person.get('displayName') or person.get('zaloName') or base['name']),
        'username': str(person.get('zaloName') or ''),
        'picture': str(person.get('avatar') or ''),
        'phone': str(person.get('phoneNumber') or ''),
    }


async def profile(conv: dict) -> dict:
    """{"ok", "name", "username", "picture", "url", "phone", "note"} for the other person in a
    one-to-one chat."""
    chat_kind = kind(conv)
    if not _allowed(conv, PROFILE):
        return _not_offered(localefmt.chu('xem trang cá nhân', 'viewing a profile'))
    base = dict.fromkeys(('username', 'picture', 'url', 'phone', 'note'), '')
    base = {'ok': True, 'name': str(conv.get('customer_name') or conv.get('title') or ''), **base}
    if chat_kind == 'threads_comment':
        return _threads_profile(base)
    if chat_kind in ('messenger_dm', 'ig_dm'):
        return await _meta_profile(conv, base, chat_kind == 'ig_dm')
    return await _zalo_profile(conv, base)


async def _page_block_list(
    conv: dict, method: str, psid: str, success_key: str, failed: str
) -> dict:
    creds = _page_credentials(conv)
    path = f'{creds.get("page_id", "")}/blocked'
    answer = await _graph(method, path, creds.get('access_token', ''), {'psid': psid})
    if _refused(answer, success_key):
        return _failure(_explain_graph(answer, failed))
    return dict(_REMOTE_DONE)


async def block(conv: dict) -> dict:
    """Block the chat's person on the platform where possible: {"ok", "remote": bool}, or
    {"ok": False, "error"}.

    `remote` False means the platform has no block, so the caller blocks inside Naota only. That
    is never an error, because the owner asked for Block on every channel.
    """
    if not _allowed(conv, BLOCK):
        return dict(_LOCAL_ONLY)
    who = _chat_id(conv)
    if kind(conv) == 'messenger_dm':
        return await _page_block_list(conv, 'POST', json.dumps([who]), who, 'block failed')
    return await _zalo_action(conv, ['friend', 'block'], [who], _REMOTE_DONE)


async def unblock(conv: dict) -> dict:
    """Remove a platform block that `block` placed: {"ok", "remote": bool} or {"ok": False, "error"}."""
    if not _allowed(conv, BLOCK):
        return dict(_LOCAL_ONLY)
    who = _chat_id(conv)
    if kind(conv) == 'messenger_dm':
        return await _page_block_list(conv, 'DELETE', who, 'success', 'unblock failed')
    return await _zalo_action(conv, ['friend', 'unblock'], [who], _REMOTE_DONE)


async def leave(conv: dict) -> dict:
    """Leave a group on its platform (a Zalo group): {"ok"} or {"ok": False, "error"}."""
    if not _allowed(conv, LEAVE):
        return _not_offered(localefmt.chu('rời nhóm', 'leaving a group'))
    return await _zalo_action(conv, ['group', 'leave'], [_chat_id(conv)], {'ok': True})


async def _hide_threads_reply(conv: dict, chat: str) -> dict:
    # Only the author can delete a Threads reply; the owner can hide it under their own post,
    # and that is what Delete does here.
    import threads_bot

    bot = threads_bot.ThreadsBot(
        channel_accounts.get_token(_account_key(conv)), '', None, giau_trang_thai=True
    )
    outcome = await bot.hide_reply(chat, True)
    return dict(_REMOTE_DONE) if outcome.get('ok') else _failure(outcome.get('error', ''))


def _already_gone(problem: dict) -> bool:
    """Graph error 100 "does not exist": removed by hand or by the commenter already."""
    return str(problem.get('code')) == '100' and 'does not exist' in str(
        problem.get('message') or ''
    )


async def _delete_comment(conv: dict, chat: str) -> dict:
    creds = _page_credentials(conv)
    comment_id = chat.split(':', 1)[1]
    answer = await _graph('DELETE', comment_id, creds.get('access_token', ''))
    if not _refused(answer):
        return dict(_REMOTE_DONE)
    if _already_gone(answer.get('error') or {}):
        return dict(_LOCAL_ONLY)
    return _failure(_explain_graph(answer, 'delete failed'))


async def delete_remote(conv: dict) -> dict:
    """Delete the conversation (or comment) on the platform where possible: {"ok", "remote": bool}."""
    if not _allowed(conv, DELETE_REMOTE):
        return dict(_LOCAL_ONLY)
    chat_kind = kind(conv)
    chat = _chat_id(conv)
    if chat_kind == 'threads_comment':
        return await _hide_threads_reply(conv, chat)
    if chat_kind in ('fb_comment', 'ig_comment'):
        return await _delete_comment(conv, chat)
    group_flag = '1' if chat_kind == 'zalo_group' else '0'
    return await _zalo_action(conv, ['conv', 'delete'], [chat], _REMOTE_DONE, ['-t', group_flag])
