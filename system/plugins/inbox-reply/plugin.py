"""Bundled plugin: reply to a customer from chat, on whichever channel the inbox holds them.

The inbox (the Hội thoại page) already sends what the owner types through the conversation's
own channel (`routes.conversations.owner_reply`): Messenger and Instagram via the Page's Send
API, Telegram and Zalo bots with their token, personal Zalo via its MCP. Engines had no tool for
that path, so they told the owner "there is no Messenger send tool" and asked for drafts to be
pasted by hand. Now `inbox_find` looks a conversation up (read-only) and `inbox_reply` sends into
it, stored as the owner's message, as if typed in the inbox. It reaches a real customer, so it
needs `min_mode: full`.

Safety rules (from the review of PR 1554):
- Both tools are owner-only (`mcp_hub.OWNER_ONLY_TOOLS`): a customer talking to a dedicated bot
  must never list, read or message the shop's other customers through them.
- Both stay within the calling brain. Conversations of channel accounts assigned to another
  brain are unreachable, following the inbox list's rule (`channel_accounts.keys_of_other_brains`).
- Sending from chat does NOT take the conversation away from its bot, unlike a reply typed in
  the inbox. The owner asked Naota to deliver one message; a bot that then went quiet for that
  customer until someone found the "hand back" button would be an unpleasant surprise.

Attachments: `inbox_reply` also accepts `files`, paths of images or documents already in the
brain (a price list, a product photo). They go through `routes.conversations.owner_send_file`,
the single send path behind the inbox's + button, so its refusals, size cap, platform rules
(Messenger's 24-hour window) and history record all apply. Each path has to resolve, symlinks
included, to a file inside the calling brain and outside hidden folders, and every file is
checked before the first one goes out, so a bad path never leaves a customer half a reply.

No token is ever returned.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

_LIST_CAP = 30
MAX_FILES = 10  # files one inbox_reply call may send
_NOTHING_SENT = ' Nothing was sent.'
_NOT_FOUND = 'ERROR: no conversation with that id.'
_STATUS_FILTERS = ('unread', 'need_reply', 'human')
_MIB = 1048576
_PATH_ERRORS = (OSError, ValueError, RuntimeError)


def _handled_by(conv: dict) -> str:
    if str(conv.get('mode') or 'ai') == 'human':
        return 'human'
    return 'bot' if conv.get('bot_id') else 'nobody'


def _row(conv: dict) -> dict:
    chat_key = str(conv.get('external_chat_id') or '')
    return dict(
        conversation_id=conv.get('id'),
        channel=conv.get('channel'),
        instagram=chat_key.startswith(('ig:', 'igc:')),
        comment_thread=chat_key.startswith(('cmt:', 'igc:')),
        account=conv.get('account_name') or '',
        customer=conv.get('customer_name') or conv.get('title') or '',
        chat_type=conv.get('chat_type'),
        handled_by=_handled_by(conv),
        unread=int(conv.get('unread_count') or 0),
        last_from=conv.get('last_sender_type') or '',
        last_message=str(conv.get('last_message') or '')[:200],
    )


def _as_json(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _raw_brain(ctx) -> str:
    return str(getattr(ctx, 'vault_root', '') or '')


def _foreign_accounts(ctx) -> list:
    """Keys of channel accounts assigned to a brain other than the caller's; [] means no filter."""
    brain = _raw_brain(ctx).strip()
    keys = []
    if brain:
        from channel_accounts import keys_of_other_brains

        keys = keys_of_other_brains(brain)
    return keys


def _in_this_brain(conv: dict, ctx) -> bool:
    foreign = set(_foreign_accounts(ctx))
    return str(conv.get('channel_account_id') or '') not in foreign


def _bounded(value, fallback: int, ceiling: int) -> int:
    return min(max(int(value or fallback), 1), ceiling)


def _message_view(msg: dict) -> dict:
    view = {'from': msg.get('sender_type'), 'name': msg.get('sender_name') or ''}
    view['text'] = str(msg.get('text') or '')[:1000]
    view['type'] = msg.get('message_type')
    view['at'] = msg.get('created_at')
    return view


async def _find_tool(arguments, ctx):
    import conversations

    params = arguments or {}
    conv_id = int(params.get('conversation_id') or 0)
    if conv_id:
        conv = conversations.chi_tiet(conv_id)
        if not conv or not _in_this_brain(conv, ctx):
            return _NOT_FOUND
        latest = conversations.tin_nhan(conv_id, limit=_bounded(params.get('limit'), 20, 100))
        messages = [_message_view(msg) for msg in latest]
        return _as_json({'ok': True, 'conversation': _row(conv), 'messages': messages})
    status = str(params.get('status') or '').strip()
    found = conversations.danh_sach(
        channel=str(params.get('channel') or '').strip(),
        q=str(params.get('q') or '').strip(),
        status=status if status in _STATUS_FILTERS else '',
        limit=_bounded(params.get('limit'), 15, _LIST_CAP),
        hidden='exclude',
        exclude_account_ids=_foreign_accounts(ctx) or None,
    )
    hint = 'Several matches for one name: ask the owner which one before inbox_reply.'
    rows = [_row(conv) for conv in found]
    return _as_json({'ok': True, 'count': len(found), 'conversations': rows, 'hint': hint})


def _resolved(path: Path, strict: bool):
    """`path` resolved, or None when it cannot be (missing, broken link, odd name)."""
    try:
        return path.resolve(strict=strict)
    except _PATH_ERRORS:
        return None


def _check_one(given: str, root: Path, size_cap: int):
    """(resolved path, '') for one requested file, or (None, reason) when it may not be sent."""
    if not given:
        return None, 'one of the files is an empty path.'
    candidate = Path(given)
    real = _resolved(candidate if candidate.is_absolute() else root / candidate, True)
    if real is None:
        return None, f"'{given}' was not found in the brain."
    if not real.is_relative_to(root):
        return None, f"'{given}' is outside the brain; only files inside the brain can be sent."
    if any(part.startswith('.') for part in real.relative_to(root).parts):
        return None, f"'{given}' is in a hidden file or folder, which is never sent to customers."
    if not real.is_file():
        return None, f"'{given}' is not a file."
    byte_count = real.stat().st_size
    if byte_count > size_cap:
        limit_mb = size_cap // _MIB
        return None, (
            f"'{given}' is larger than {limit_mb} MB, the limit for a file sent to a customer."
        )
    if byte_count < 1:
        return None, f"'{given}' is empty."
    return real, ''


def _files_in_brain(raw_paths, brain: str):
    """Validate the `files` of an inbox_reply call against the calling brain: ([Path], "") or
    ([], reason).

    Paths are relative to the brain root (or absolute inside it) and must resolve, symlinks
    included, to a non-empty file inside the brain, outside hidden folders, within the inbox's
    size cap. These are blocking disk checks: call this in a thread."""
    from routes.conversations import MAX_SENT_FILE

    listed = raw_paths if isinstance(raw_paths, list) else [raw_paths]
    wanted = [str(item or '').strip() for item in listed]
    problem = ''
    if not any(wanted):
        problem = 'files is empty; give paths inside the brain, e.g. attachments/price-list.png.'
    elif len(wanted) > MAX_FILES:
        problem = f'at most {MAX_FILES} files per call; send the rest in another call.'
    elif not brain:
        problem = 'this call has no brain, so there is nowhere to take files from.'
    else:
        root = _resolved(Path(brain), False)
        if root is None:
            problem = 'the brain folder of this call cannot be read.'
    if problem:
        return [], problem
    accepted = []
    for requested in wanted:
        real, reason = _check_one(requested, root, MAX_SENT_FILE)
        if reason:
            return [], reason
        if real not in accepted:
            accepted.append(real)
    return accepted, ''


def _read_upto(path: Path, cap: int) -> bytes:
    """Up to `cap + 1` bytes, so a file that grew after the check still counts as too big."""
    with open(path, 'rb') as handle:
        return handle.read(cap + 1)


def _failure_note(name: str, error, sent: list, unsent: list, text_lost: bool) -> str:
    """What went wrong at one file, plus what already went out, so the model never resends."""
    reason = str(error or 'could not send').rstrip('. ')
    note = f'{name}: {reason}.'
    note += f' Already sent, do not send again: {", ".join(sent)}.' if sent else _NOTHING_SENT
    if unsent:
        note += f' Not sent: {", ".join(unsent)}.'
    if text_lost:
        note += ' The text was not sent either.'
    return note


async def _send_files(conv: dict, files: list, text: str) -> dict:
    """Send `files` into conversation `conv` one at a time through the inbox's send path, with
    `text` as the first file's caption (or, when too long for a caption, as its own message
    after them). Stops at the first failure and reports what already went, so the model never
    sends a file twice."""
    from routes import conversations as inbox_routes

    caption = '' if len(text) > inbox_routes.MAX_CAPTION else text
    sent_names = []
    message_ids = []
    for position, path in enumerate(files):
        data = await asyncio.to_thread(_read_upto, path, inbox_routes.MAX_SENT_FILE)
        first = position == 0
        result = await inbox_routes.owner_send_file(
            conv['id'], path.name, data, caption if first else '', via='tool', take_over=False
        )
        if not result.get('ok'):
            unsent = [later.name for later in files[position + 1 :]]
            text_lost = bool(text) and (first or not caption)
            note = _failure_note(path.name, result.get('error'), sent_names, unsent, text_lost)
            return {'ok': False, 'error': note}
        sent_names.append(path.name)
        message_ids.append(result.get('message_id'))
    separate_text = bool(text) and not caption
    if separate_text:
        result = await inbox_routes.owner_reply(conv['id'], text, via='tool', take_over=False)
        if not result.get('ok'):
            went = ', '.join(sent_names)
            problem = result.get('error') or 'could not send'
            return {
                'ok': False,
                'error': f'the files went ({went}; do not send them again) but the text '
                f'did not: {problem}',
            }
        message_ids.append(result.get('message_id'))
    return {'ok': True, 'files_sent': sent_names, 'message_ids': message_ids}


async def _reply_tool(arguments, ctx):
    """The model reads this result, so the send path's errors (written for a two-language
    screen) are produced in English whatever language the machine's screen uses."""
    import localefmt

    english = localefmt.dat_ngon_ngu_yeu_cau('en')
    try:
        return await _deliver(arguments or {}, ctx)
    finally:
        localefmt.bo_ngon_ngu_yeu_cau(english)


def _sent_to(conv: dict, conv_id: int) -> dict:
    return _row(conv) if conv else {'conversation_id': conv_id}


async def _send_text_only(conv_id: int, text: str) -> str:
    from routes import conversations as inbox_routes

    result = await inbox_routes.owner_reply(conv_id, text, via='tool', take_over=False)
    if not result.get('ok'):
        return 'ERROR: ' + str(result.get('error') or 'could not send')
    conv = result.get('conversation') or {}
    return _as_json(
        {'ok': True, 'sent_to': _sent_to(conv, conv_id), 'message_id': result.get('message_id')}
    )


async def _deliver(params: dict, ctx):
    from routes import conversations as inbox_routes

    conv_id = int(params.get('conversation_id') or 0)
    if not conv_id:
        return 'ERROR: conversation_id is required; find it with inbox_find.'
    import conversations

    target = conversations.chi_tiet(conv_id)
    if not target or not _in_this_brain(target, ctx):
        return _NOT_FOUND
    text = str(params.get('text') or '').strip()
    raw_files = params.get('files')
    if raw_files is None or raw_files == '' or raw_files == []:
        return await _send_text_only(conv_id, text)
    text_cap = conversations.MAX_CHU
    if len(text) > text_cap:
        return f'ERROR: text longer than {text_cap} characters.{_NOTHING_SENT}'
    files, reason = await asyncio.to_thread(_files_in_brain, raw_files, _raw_brain(ctx))
    if reason:
        return f'ERROR: {reason}{_NOTHING_SENT}'
    # Every file is checked against the channel before the first one is sent.
    for path in files:
        refusal = inbox_routes.file_refusal(target, path.name)
        if refusal:
            why = str(refusal.get('error')).rstrip('. ')
            return f'ERROR: {path.name}: {why}.{_NOTHING_SENT}'
    outcome = await _send_files(target, files, text)
    if not outcome.get('ok'):
        return 'ERROR: ' + str(outcome.get('error'))
    fresh = conversations.chi_tiet(conv_id) or {}
    return _as_json(
        {
            'ok': True,
            'sent_to': _sent_to(fresh, conv_id),
            'files_sent': outcome['files_sent'],
            'message_ids': outcome['message_ids'],
        }
    )


_FIND_HELP = ' '.join(
    (
        'Find customer conversations in the inbox (Messenger, Instagram, Telegram, Zalo...) by',
        'customer name, words in a message, channel or status (need_reply, unread).',
        "Pass conversation_id to read that conversation's latest messages.",
        'Returns the conversation_id to use with inbox_reply.',
    )
)
_REPLY_HELP = ' '.join(
    (
        'Send a reply into one customer conversation on its own channel (Messenger and Instagram',
        'through the Page, Telegram/Zalo bots, personal Zalo), as if the owner typed it in the inbox:',
        'text, images or files already in the brain, or both.',
        "Recorded as the owner's message; the conversation's bot keeps running.",
        'Send only when the owner asks; take conversation_id from inbox_find and ask back when',
        'several match.',
        "Messenger only accepts messages within 24 hours of the customer's last one.",
        'A Facebook comment takes images only, an Instagram comment text only.',
    )
)


def _text_field(description: str) -> dict:
    return {'type': 'string', 'description': description}


def _find_spec() -> dict:
    channel_help = ' '.join(
        (
            'messenger | telegram | zalo | zalo_personal ... Empty = every channel.',
            'Instagram is part of the messenger channel.',
        )
    )
    conv_field = {'type': 'integer', 'description': 'Read the messages of this conversation.'}
    properties = dict(
        q=_text_field('Customer name, phone number or words in a message.'),
        channel=_text_field(channel_help),
        status=_text_field('need_reply | unread | human. Empty = all.'),
        conversation_id=conv_field,
        limit=dict(type='integer'),
    )
    schema = {'type': 'object', 'properties': properties}
    return dict(
        name='inbox_find',
        description=_FIND_HELP,
        handler=_find_tool,
        min_mode='readonly',
        schema=schema,
    )


def _reply_spec() -> dict:
    text_help = ' '.join(
        (
            'What to send the customer, plain text (no markdown).',
            'Optional when files are given: it then goes with the first file.',
        )
    )
    files_help = ' '.join(
        (
            f'Optional, up to {MAX_FILES}: images or files inside this brain, as paths relative',
            'to its root (e.g. attachments/price-list.png). Sent in this order.',
        )
    )
    files_field = {'type': 'array', 'items': {'type': 'string'}, 'description': files_help}
    properties = dict(
        conversation_id=dict(type='integer'),
        text=_text_field(text_help),
        files=files_field,
    )
    schema = {'type': 'object', 'properties': properties, 'required': ['conversation_id']}
    return dict(
        name='inbox_reply',
        description=_REPLY_HELP,
        handler=_reply_tool,
        min_mode='full',
        schema=schema,
    )


def register(ctx):
    for spec in (_find_spec(), _reply_spec()):
        ctx.register_tool(**spec)
