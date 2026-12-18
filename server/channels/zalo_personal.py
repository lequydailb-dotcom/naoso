"""The owner's own Zalo account as a channel.

The account is the one signed in by QR code on the Connections page (MCP `naota-zalo`). Incoming
messages are read by the cursor loop in `zalo_personal_channel`; replies leave through that same
MCP (`zalo_send_message` and friends), or through the `naota-zalo` CLI when the MCP cannot do it.

Whatever goes out here goes out AS THE OWNER, not as a bot, and the inbox composer says so. Apart
from that it behaves like any other channel and has no screen of its own.

A dedicated bot can sit on this channel (`Transport` at the bottom). It answers by itself and
decides by itself whether to answer at all; the gates live in `Transport.xu_ly`. It also works in
groups the owner allowed: it speaks when tagged or replied to, or, in the self-judging mode, when a
message is a question its documents can answer (see `chatbot_tu_dong`). In a group the bot tags the
person it answers (`gui(..., mention=)`).
"""

from __future__ import annotations

import asyncio
import re
import sys
import time
from pathlib import Path
from typing import Optional

from channels import KenhSpec
import bot_split as _bot_split
import localefmt
import zalo_markup

SPEC = KenhSpec(
    id='zalo_personal',
    nhan='Zalo cá nhân',
    kind='account',
    logo='zalo',
    mau='#0068FF',
    tom_tat=(
        'Tài khoản Zalo của chính bạn. Bot trực thì tự trả lời chat riêng và nhóm đã cho phép, '
        'dưới tên bạn.'
    ),
    nang_luc={'nhom': True, 'gui_chu': True, 'gui_file': True},
)


def _log(text: str) -> None:
    print(f'[zalo-personal] {text}', file=sys.stderr)


def _channel():
    """The reading side of this channel, imported late (it imports the channel table itself)."""
    import zalo_personal_channel

    return zalo_personal_channel


def _connection_of(tk: dict):
    """The live connection behind an account record, or None when it was removed or switched off."""
    return _channel().ket_noi_theo_id(str(tk.get('id') or tk.get('external_id') or ''))


def _connection_gone() -> str:
    return localefmt.chu(
        'tài khoản Zalo này không còn ở trang Kết nối (hoặc đang tắt)',
        'this Zalo account is no longer on the Connections page (or is turned off)',
    )


def _unconfirmed() -> str:
    return localefmt.chu(
        'Zalo không xác nhận đã nhận tin (không có mã tin)',
        'Zalo did not confirm the message (no message id)',
    )


def _refusal(answer: dict) -> str:
    said = (
        answer.get('error')
        or answer.get('message')
        or localefmt.chu('Zalo từ chối', 'Zalo refused')
    )
    return str(said)[:300]


def _thread_type(chat_type) -> int:
    """Zalo's thread type: 1 for a group, 0 for a private chat."""
    return 1 if str(chat_type or '') == 'group' else 0


def cau_vao_nhom(ev: dict) -> str:
    """The line the Agent gets when someone joins a group.

    It is written for the model, hence in Vietnamese like the other bot prompts. It states that this
    is an event rather than a message, gives the join time Zalo reported, and asks the Agent to keep
    quiet unless its own instructions cover newcomers: Naota has no greeting of its own, and a bot
    whose owner never asked for one must not start welcoming people.
    """
    from datetime import datetime

    join = (ev.get('metadata') or {}).get('member_join') or {}
    who = (
        str(ev.get('sender_name') or '').strip()
        or str(ev.get('sender_id') or '').strip()
        or 'Một người'
    )
    try:
        stamp = float(join.get('time') or ev.get('created_at') or time.time())
        when = datetime.fromtimestamp(stamp, localefmt.tz()).strftime('%H:%M ngày %d/%m/%Y')
    except (TypeError, ValueError, OverflowError, OSError):
        when = ''
    if join.get('added_by_me'):
        how = ', do chính tài khoản này thêm vào'
    elif join.get('added_by'):
        how = ', do một thành viên khác thêm vào'
    else:
        how = ''
    at = f' lúc {when}' if when else ''
    return (
        f'[Sự kiện nhóm, KHÔNG phải tin nhắn: {who} vừa vào nhóm{at}{how}. '
        'Làm đúng theo chỉ dẫn của bạn về người mới vào nhóm; câu bạn gửi sẽ tự tag người này. '
        'Chỉ dẫn của bạn không nói gì về người mới vào nhóm thì trả đúng [IM_LANG].]'
    )


def tai_khoan():
    return _channel().tai_khoan()


def bat(account_id: str, on: bool) -> dict:
    return _channel().bat(account_id, on)


async def nhap_lich_su(account_id: str) -> dict:
    """Pull older messages (about two weeks, what naota-zalo keeps) into the inbox."""
    return await _channel().nhap_lich_su(account_id)


def trang_thai() -> dict:
    return _channel().trang_thai()


# ---- tagging the person answered -------------------------------------------------------------
# The MCP send tool takes plain text, so it cannot tag anyone. In a group the bot tags the person
# it answers through the `zalo-agent-cli` command itself (`msg send --mention`, see `zalo_cli`).
# There is no switch for it: when tagging breaks the message still goes out, only without the tag.
TAG_TIMEOUT = 40  # seconds for one CLI send, the first npx package load included
# After this many failures in a row the CLI path rests, rather than costing seconds on every send.
TAG_FAIL_LIMIT = 3
TAG_PAUSE = 600  # seconds of rest; messages keep going through the MCP meanwhile
# Ceiling of one message. Zalo refuses a message that is too long (around 2000 characters) and the
# customer gets nothing; 1500 leaves room for "@Name" in a group. The figure lives in bot_split's
# channel table, next to the other channels' limits.
TIN_TOI_DA = _bot_split.CHANNELS['zalo_personal'].max_len
NGHI_GIUA_DOAN = 1.2  # seconds between the parts of a long reply: reads like typing, keeps order
# Where a long reply may be cut, best first: paragraph end, line end, sentence end, any space.
_CUT_POINTS = (
    re.compile(r'\n\s*\n'),
    re.compile(r'\n'),
    re.compile(r'[.!?…:;](?=\s)'),
    re.compile(r'\s'),
)
_TAG_STATE: dict = {}  # conn_id -> {"fails": failures in a row, "until": end of the rest}
# A lone sticker in a private chat (a "hi" that opens the chat) reaches the bot at most once per
# chat in this many seconds, so a burst of stickers costs one turn. Groups ignore bare stickers.
STICKER_TURN_GAP = 600
_STICKER_TURNS: dict = {}

# "Typing..." while the bot writes a private reply, so the customer cannot tell it from a person.
# It needs the MCP tool `zalo_send_typing` (naota-zalo 1.9.0 or later). An older MCP answers "tool
# not found"; the indicator is then skipped for TYPING_OFF seconds and the reply never waits on it.
TYPING_TOOL = 'zalo_send_typing'
TYPING_DELAY = 1.5  # seconds: a turn that ends fast (silence, takeover) never shows it
TYPING_EVERY = 4.0  # Zalo drops the indicator after a few seconds without a fresh event
TYPING_OFF = 3600  # seconds before trying again on an MCP without the tool
# In "every message" mode a wordless group photo gets a turn once its sender has stopped sending
# photos for this long, so ten photos in a row make one turn instead of ten.
PHOTO_GATHER_S = 20
_TYPING_OFF_UNTIL: dict = {}  # conn_id -> when the indicator may be tried again
# In groups (say a bot advising inside a company group, where 20 to 30 silent seconds read as "it
# did not hear") the indicator starts only once the turn will really be answered: the reply judge
# said reply and nobody took the chat over (`chatbot_runtime` calls `meta["_on_compose"]`). It lasts
# until the reply is out. Most group messages end in silence on purpose, so it never starts earlier.
# Each bot can turn it off on the Chatbot page (`group_typing`, on when never set).
_TOOL_MISSING = ('not found', 'unknown tool', 'no such tool')
# Link cards. Zalo builds the title and thumbnail card on the SENDER's side, so a link sent as
# plain text stayed bare (owner report 19/11/2026). A reply holding a link therefore goes through
# `zalo_send_link` (naota-zalo 1.13.0 or later). An older MCP says "tool not found": the reply goes
# out as plain text and the card is not tried again on that account for LINK_OFF seconds.
LINK_TOOL = 'zalo_send_link'
LINK_OFF = 3600
_LINK_OFF_UNTIL: dict = {}  # conn_id -> when the card may be tried again
# The first http(s) link of a reply; punctuation closing the sentence is not part of it.
_URL_RE = re.compile(r"https?://[^\s<>\"'`\[\]{}]+", re.IGNORECASE)
_URL_TAIL = '.,;:!?)]}…"\''
_UNCERTAIN_ERR = ('timeout', 'timed out', 'hết giờ')
_UID_RE = re.compile(r'\d{3,25}')


def _utf16_units(s: str) -> int:
    """Length in UTF-16 code units, the way Zalo (like JavaScript) counts positions: emoji are 2."""
    return len(s.encode('utf-16-le')) // 2


def tagged_text(text: str, name: str) -> tuple:
    """`(text to send, position, length)` of the tag for the person called `name`.

    When the model already wrote "@Name" that spot is tagged (no double tag); otherwise "@Name " is
    put at the start. The name must end on a word boundary: "@Vương" does not match the start of
    "@Vươngnh".
    """
    token = '@' + name
    found = re.search(re.escape(token) + r'(?!\w)', text, re.IGNORECASE)
    if found is None:
        return f'{token} {text}', 0, _utf16_units(token)
    start, end = found.span()
    return text, _utf16_units(text[:start]), _utf16_units(text[start:end])


def _fold(s: str) -> str:
    """Lowercase without Vietnamese marks, one character out for each character in.

    Keeping the length means a match found in the folded text sits at the same index in the real
    text.
    """
    import unicodedata

    return ''.join('d' if ch in 'đĐ' else unicodedata.normalize('NFD', ch)[0].lower() for ch in s)


def tag_ten_trong_cau(text: str, danh_ba, bo_qua=(), chiem=()) -> list:
    """`[(pos, uid, len)]` in UTF-16 units for every "@Name" in `text` naming someone in `danh_ba`.

    Why: a bot asked to tag two members wrote both names, but only the person it answered got a
    real Zalo tag; the other name stayed plain text and Zalo told nobody. `danh_ba` is a list of
    `{uid, name}` (conversations.group_speakers: whoever has written in the group). Longer names win
    ("@Lan Anh Pham" over "@Lan Anh"), case and marks are ignored, a name must end on a word
    boundary, and `bo_qua` holds uids that must not be tagged here (the person already tagged, the
    account itself).

    `chiem` lists `(pos, len)` stretches already carrying a tag; an "@" inside one is skipped, so
    "@Tuan Nguyen" never also yields "@Tuan" for someone else (see `_khong_chong`).
    """
    people = []
    for entry in danh_ba or []:
        entry = entry or {}
        uid = str(entry.get('uid') or '').strip()
        name = ' '.join(str(entry.get('name') or '').split())
        if _UID_RE.fullmatch(uid) and len(name) >= 2 and uid not in bo_qua:
            people.append((len(name), _fold(name), uid))
    if not people or '@' not in text:
        return []
    people.sort(key=lambda person: -person[0])
    folded = _fold(text)
    tags, used = [], set(bo_qua)
    for at in (i for i, ch in enumerate(text) if ch == '@'):
        start = _utf16_units(text[:at])
        if any(p <= start < p + n for p, n in chiem):
            continue
        body = at + 1
        for size, key, uid in people:
            if uid in used or folded[body : body + size] != key:
                continue
            after = text[body + size : body + size + 1]
            if after and (after.isalnum() or after == '_'):
                continue
            tags.append((start, uid, _utf16_units(text[at : body + size])))
            used.add(uid)
            break
    return tags


def _khong_chong(specs) -> list:
    """`[(pos, uid, len)]` with no two tags covering the same text, by position; the first claim wins.

    Why: the reply tag covered "@Minh Khoa" and the name finder tagged "@Minh" at the same spot for
    another member. Zalo on a computer drew one tag, Zalo on a phone laid the second over the first
    one's markup and showed the raw markup as text.
    """
    kept = []
    for pos, uid, size in specs:
        if not any(pos < p + n and p < pos + size for p, _u, n in kept):
            kept.append((pos, uid, size))
    return sorted(kept)


def _danh_ba_nhom(conn_id: str, chat_id: str) -> list:
    """Everyone who has written in this group, read from the inbox store (no network call)."""
    try:
        import conversations

        return conversations.group_speakers(f'zalo_personal:{conn_id}', str(chat_id))
    except Exception as e:  # noqa: BLE001 - without a directory only the answered person is tagged
        _log(f'danh bạ nhóm lỗi: {type(e).__name__}: {e}')
        return []


def _clean_mention(mention) -> tuple:
    """`(uid, name)` fit for a tag, else `("", "")`.

    The uid goes into a command argument so it must be digits, and an unknown name has nothing to
    highlight.
    """
    if not isinstance(mention, dict):
        return '', ''
    uid = str(mention.get('uid') or '').strip()
    name = ' '.join(str(mention.get('name') or '').split())[:80]
    if name and _UID_RE.fullmatch(uid):
        return uid, name
    return '', ''


def _tag_paused(conn_id: str) -> bool:
    rest_until = (_TAG_STATE.get(conn_id) or {}).get('until') or 0
    return time.time() < float(rest_until)


def _note_cli_send(conn_id: str, ok: bool) -> None:
    """Count CLI failures in a row and rest the CLI path once there are TAG_FAIL_LIMIT of them."""
    state = _TAG_STATE.setdefault(conn_id, {'fails': 0, 'until': 0})
    if ok:
        state.update(fails=0, until=0)
        return
    state['fails'] += 1
    if state['fails'] < TAG_FAIL_LIMIT:
        return
    state.update(fails=0, until=time.time() + TAG_PAUSE)
    _log(
        f'gửi qua CLI (tag người, định dạng) hỏng {TAG_FAIL_LIMIT} lần liên tiếp, nghỉ '
        f'{TAG_PAUSE // 60} phút (tin vẫn gửi như thường)'
    )


def _style_flags(styles) -> list:
    """`--style` arguments of `naota-zalo msg send` for `zalo_markup.to_zalo` styles (UTF-16 units)."""
    specs = [
        f'{int(start)}:{int(size)}:{name}'
        for start, size, name in styles or ()
        if int(size) > 0 and name in zalo_markup.STYLE_NAMES
    ]
    if not specs:
        return []
    return ['--style', *specs]


async def _cli_send(conn: dict, chat_id: str, text: str, flags: list, unsure_what: str):
    """One `msg send` through the CLI. `(ok, error)` once there is an outcome, None to fall back.

    A timeout is an outcome, not a reason to fall back: the CLI may have sent the message before it
    was killed, and sending again another way could post twice under the owner's name.
    """
    import zalo_cli

    conn_id = str(conn.get('id') or '')
    ok, _data, err = await zalo_cli.run_cli(
        {'home': zalo_cli.home_of(conn)},
        ['msg', 'send'],
        [chat_id, text],
        flags,
        timeout=TAG_TIMEOUT,
    )
    _note_cli_send(conn_id, ok)
    if ok:
        return True, ''
    if zalo_cli.is_timeout(err):
        return False, f'không rõ {unsure_what} đã đi chưa ({err})'
    return None, err


async def _send_styled(conn: dict, chat_id: str, text: str, loai: int, styles) -> Optional[tuple]:
    """Send one message WITH text styles (bold, colours) through `naota-zalo msg send --style`.

    The MCP send tool took plain text only before naota-zalo 1.9.0. Returns `(ok, error)` once there
    is an outcome, or None when nothing went out and the caller should send plain text through the
    MCP. A timeout is an outcome, as in `_send_tagged`.
    """
    import zalo_cli

    flags = _style_flags(styles)
    if not flags or not zalo_cli.home_of(conn) or _tag_paused(str(conn.get('id') or '')):
        return None
    outcome = await _cli_send(
        conn, chat_id, text, ['-t', str(int(loai)), *flags], 'tin có định dạng'
    )
    if outcome[0] is None:
        _log(f'gửi có định dạng lỗi, gửi lại chữ thường: {outcome[1][:200]}')
        return None
    return outcome


async def _send_tagged(conn: dict, chat_id: str, text: str, mention, styles=()) -> Optional[tuple]:
    """Send one group message WITH tags. `(ok, error)` once there is an outcome, else None.

    None means nothing was sent and the caller should send it untagged. A timeout is an UNKNOWN
    outcome and is returned as an error: resending another way could post the message twice under
    the owner's name, while not resending loses at most one line (and the inbox and bot log record
    the failure).
    """
    import zalo_cli
    import zalo_personal_channel as zc

    uid, name = _clean_mention(mention)
    conn_id = str(conn.get('id') or '')
    if not zalo_cli.home_of(conn) or _tag_paused(conn_id):
        return None
    final, specs = text, []
    if uid:
        final, pos, size = tagged_text(text, name)
        specs.append((pos, uid, size))
    # Every other "@Name" in the message: never the account itself, never inside the reply tag.
    own_uid = str(zc.identity(conn_id).get('uid') or '')
    skip = {u for u in (uid, own_uid) if u}
    taken = [(p, n) for p, _u, n in specs]
    specs += tag_ten_trong_cau(final, _danh_ba_nhom(conn_id, chat_id), bo_qua=skip, chiem=taken)
    if not specs:
        return None
    specs = _khong_chong(specs)
    # "@Name " put in front shifts every style by its length.
    shift = _utf16_units(final) - _utf16_units(text)
    styles = [(start + shift, size, style) for start, size, style in styles or ()]
    # The echo of a tagged message carries the "@Name" too: remember that form, or the read loop
    # takes it for the owner typing and the bot goes quiet for ten minutes.
    zc.ghi_da_gui(conn_id, chat_id, final)
    flags = ['-t', '1', '--mention', *(f'{p}:{u}:{n}' for p, u, n in specs), *_style_flags(styles)]
    outcome = await _cli_send(conn, chat_id, final, flags, 'tin có tag')
    if outcome[0] is None:
        _log(f'gửi có tag lỗi, gửi lại không tag: {outcome[1][:200]}')
        return None
    return outcome


def _cut_point(window: str, limit: int) -> int:
    """Best place to cut `window`, in its second half so the first part is not a stub; else `limit`."""
    for pattern in _CUT_POINTS:
        ends = [m.end() for m in pattern.finditer(window) if limit // 2 <= m.end() <= limit]
        if ends:
            return ends[-1]
    return limit


def cat_tin(text: str, toi_da: int = TIN_TOI_DA) -> list:
    """Split a long reply into parts of at most `toi_da` characters.

    Cuts fall at a paragraph end first, then a line end, a sentence end and finally any space, so a
    word or a link (links hold no spaces) is never cut. Only a window with no space at all (one long
    run) is cut hard.
    """
    rest = str(text or '').strip()
    parts = []
    while len(rest) > toi_da:
        cut = _cut_point(rest[: toi_da + 1], toi_da)
        head = rest[:cut].strip()
        if head:
            parts.append(head)
        rest = rest[cut:].strip()
    if rest:
        parts.append(rest)
    return parts


def _remember_echo(conn_id: str, chat_id: str, text: str) -> None:
    """Note an outgoing text so its echo in the read loop is not mistaken for the owner typing."""
    try:
        _channel().ghi_da_gui(conn_id, chat_id, text)
    except Exception:  # noqa: BLE001 - worst case a duplicate line in the inbox
        pass


async def gui(tk: dict, chat_id: str, text: str, chat_type: str = 'private', mention=None):
    """Send through the MCP: `threadId`, `text` and the chat kind (0 private, 1 group).

    `mention={"uid", "name"}` only matters in a group: that person gets tagged (`_send_tagged`).

    The kind key the naota-zalo MCP (and zalo-agent-cli 1.6.2 before it) actually reads is
    `threadType` (mcp-tools.js), not `type` as the MCP guide says. Unknown keys are ignored without
    an error, so `type` alone sent group replies as private ones and Zalo dropped them (the inbox
    showed an answer the group never saw). Both keys are sent: `threadType` for the pinned build,
    `type` for builds that follow the guide.
    """
    import bot_split

    conn = _connection_of(tk)
    if not conn:
        return False, _connection_gone()
    conn_id = str(conn.get('id') or '')
    # Zalo shows its own tag markup as code: keep only "@Name", which `_send_tagged` makes a tag.
    cleaned = _channel().strip_mention_markup(text)
    if cleaned != str(text or ''):
        # The caller remembered the raw text as our echo; the cleaned form must be known too.
        _remember_echo(conn_id, str(chat_id), cleaned)
    # Several short messages chosen by the bot (bot_split) each go on their own, and a part still
    # over `TIN_TOI_DA` is cut as well. Without the split marker this is the plain single cut.
    pieces = [
        piece
        for part in (bot_split.parts(cleaned) or [str(cleaned or '')])
        for piece in (cat_tin(part) or [])
    ] or [str(cleaned or '')]
    if len(pieces) == 1:
        return await _gui_mot(conn, chat_id, pieces[0], chat_type, mention)
    # Each part comes back to the read loop as a message of its own, so each must be remembered as
    # an echo (the caller only remembered the whole reply). Otherwise part two onward looks typed by
    # the owner: the inbox shows it twice and the bot goes quiet.
    total = len(pieces)
    for index, piece in enumerate(pieces):
        if index:
            await asyncio.sleep(NGHI_GIUA_DOAN)
        _remember_echo(conn_id, str(chat_id), piece)
        # In a group only the first part tags the person, or they get tagged once per part.
        ok, err = await _gui_mot(conn, chat_id, piece, chat_type, mention if not index else None)
        if not ok:
            label_vi, label_en = f'đoạn {index + 1}/{total}', f'part {index + 1}/{total}'
            return False, localefmt.chu(f'{label_vi}: {err}', f'{label_en}: {err}')[:300]
    return True, ''


# What `gui` answers when it cannot tell whether Zalo took the message (a call that timed out, a
# styled or tagged send with no answer). Both languages, since `gui` speaks the machine's language.
_UNCERTAIN_SEND = ('không rõ', 'timeout', 'timed out', 'hết giờ')
# A long reply that stopped at part 2 or later: the earlier parts did arrive.
_PART_SENT = re.compile(r'^(?:đoạn|part) (\d+)/\d+:')


def send_uncertain(err) -> bool:
    """True when a failed send may still have reached the customer, wholly or partly.

    The inbox must not call such a reply "not sent".
    """
    low = str(err or '').strip().lower()
    stopped_at = _PART_SENT.match(low)
    if stopped_at and int(stopped_at.group(1)) > 1:
        return True
    return any(word in low for word in _UNCERTAIN_SEND)


def first_link(text: str) -> str:
    """The first http(s) link in `text`, minus the punctuation closing the sentence, or ""."""
    found = _URL_RE.search(str(text or ''))
    if found is None:
        return ''
    raw = found.group(0)
    url = raw.rstrip(_URL_TAIL)
    # "(see https://a.vn/x_(y))": a closing bracket whose opening one is inside the link stays.
    while raw[len(url) : len(url) + 1] == ')' and url.count('(') > url.count(')'):
        url += ')'
    return url if len(url) > len('https://') else ''


async def _send_link(conn: dict, chat_id: str, text: str, loai: int, url: str) -> Optional[tuple]:
    """Send one message WITH a link card through `zalo_send_link`.

    `(ok, error)` once there is an outcome, None when nothing went out and the caller should send it
    the usual way (an older MCP without the tool, a refused send). The card carries plain text, as
    Zalo has no styles on a link message. A timeout is an outcome (the card may have arrived), never
    a reason to send the text again.
    """
    import zalo_personal_channel as zc

    conn_id = str(conn.get('id') or '')
    chat_id = str(chat_id)
    if time.time() < float(_LINK_OFF_UNTIL.get(conn_id) or 0):
        return None
    # The echo comes back as a link message whose text Zalo may fill from the page.
    zc.remember_link_echo(conn_id, chat_id, url)
    args = {'threadId': chat_id, 'url': url, 'text': text, 'threadType': loai}
    try:
        answer = await zc._goi(conn, LINK_TOOL, args)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 - the reply still goes out the usual way
        said = str(e)
        low = said.lower()
        if any(word in low for word in _UNCERTAIN_ERR):
            return False, localefmt.chu(
                f'không rõ tin có link đã đi chưa ({said[:200]})',
                f'not sure the message with the link went out ({said[:200]})',
            )
        zc.forget_link_echo(conn_id, chat_id, url)
        if any(word in low for word in _TOOL_MISSING):
            _LINK_OFF_UNTIL[conn_id] = time.time() + LINK_OFF
            _log(
                f'no link card on this account ({said[:120]}), plain text for '
                f'{LINK_OFF // 60} minutes'
            )
        else:
            _log(f'link card failed, sending plain text: {said[:200]}')
        return None
    if not isinstance(answer, dict) or answer.get('success') is not True:
        # Only a plain "sent" counts; anything else and nothing is assumed to have gone out.
        zc.forget_link_echo(conn_id, chat_id, url)
        return None
    if 'messageId' in answer and not answer.get('messageId'):
        return False, _unconfirmed()
    if answer.get('preview') is False:
        # Zalo could not read the page, so the text went out as an ordinary message.
        zc.forget_link_echo(conn_id, chat_id, url)
    return True, ''


async def _gui_mot(conn: dict, chat_id: str, text: str, chat_type: str, mention=None):
    """Send ONE message, already within `TIN_TOI_DA`. `(ok, error)`.

    Markdown becomes Zalo text styles (`zalo_markup.to_zalo`), so the customer sees bold or coloured
    words, never the stars. When a richer send cannot run, the plain text still goes out via the MCP.
    """
    import zalo_personal_channel as zc

    kind = _thread_type(chat_type)
    chat_id = str(chat_id)
    text, styles = zalo_markup.to_zalo(str(text or ''))
    if kind == 1 and (mention or '@' in text):
        outcome = await _send_tagged(conn, chat_id, text, mention, styles)
        if outcome is not None:
            return outcome
    url = first_link(text)
    if url:
        outcome = await _send_link(conn, chat_id, text, kind, url)
        if outcome is not None:
            return outcome
    if styles:
        outcome = await _send_styled(conn, chat_id, text, kind, styles)
        if outcome is not None:
            return outcome
    args = {'threadId': chat_id, 'text': str(text or ''), 'threadType': kind, 'type': kind}
    try:
        answer = await zc._goi(conn, 'zalo_send_message', args)
    except Exception as e:
        return False, str(e)[:300]
    if not isinstance(answer, dict):
        return True, ''
    if answer.get('success') is False:
        return False, _refusal(answer)
    # naota-zalo returns the id Zalo gave the message. "success" without one means Zalo never
    # confirmed it (bot history showed replies the customer never got), so report a failure and let
    # the inbox mark the reply as not sent.
    if answer.get('success') is True and 'messageId' in answer and not answer.get('messageId'):
        return False, _unconfirmed()
    return True, ''


async def send_typing(conn_id: str, chat_id: str, chat_type: str = 'private') -> bool:
    """Show "typing..." in one chat (`zalo_send_typing`, naota-zalo 1.9.0 or later). True if taken.

    Never raises: the indicator is a nicety. Only an MCP WITHOUT the tool mutes the whole
    connection for TYPING_OFF seconds. Any other failure (this chat refused it, the MCP was
    restarting, a timeout) ends the indicator for the current turn only. Before, one refusing chat
    switched typing off in every chat of the account for an hour.
    """
    import zalo_personal_channel as zc

    conn_id = str(conn_id or '')
    if time.time() < float(_TYPING_OFF_UNTIL.get(conn_id) or 0):
        return False
    conn = zc.ket_noi_theo_id(conn_id)
    if not conn:
        return False
    args = {'threadId': str(chat_id), 'threadType': _thread_type(chat_type)}
    try:
        answer = await zc._goi(conn, TYPING_TOOL, args)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 - an older naota-zalo: "Tool zalo_send_typing not found"
        said = str(e)
        if any(word in said.lower() for word in _TOOL_MISSING):
            _TYPING_OFF_UNTIL[conn_id] = time.time() + TYPING_OFF
            _log(
                f'không bật được "đang soạn tin" ({said[:120]}), thử lại sau '
                f'{TYPING_OFF // 60} phút'
            )
        else:
            _log(f'"đang soạn tin" lỗi ở {chat_type} {chat_id}: {said[:120]}')
        return False
    return not (isinstance(answer, dict) and answer.get('success') is False)


async def keep_typing(
    conn_id: str, chat_id: str, chat_type: str = 'private', delay: float = None
) -> None:
    """Keep the indicator up while a reply is written; the caller cancels this.

    Starts after `delay` (TYPING_DELAY when not given), repeats every TYPING_EVERY seconds and gives
    up for the turn at the first failure.
    """
    first_wait = TYPING_DELAY if delay is None else max(0.0, float(delay))
    await asyncio.sleep(first_wait)
    while await send_typing(conn_id, chat_id, chat_type):
        await asyncio.sleep(TYPING_EVERY)


class TypingHandle:
    """One turn's indicator: `start` runs at most once (later calls do nothing), `stop` is always safe."""

    def __init__(self, conn_id: str, chat_id: str, chat_type: str):
        self.conn_id = conn_id
        self.chat_id = chat_id
        self.chat_type = chat_type
        self.task = None

    def start(self, delay: float = None) -> None:
        if self.task is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # called outside a loop (a synchronous test): nothing to show
            self.task = None
            return
        self.task = loop.create_task(keep_typing(self.conn_id, self.chat_id, self.chat_type, delay))

    def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()


async def send_reaction(
    tk: dict, chat_id: str, msg_id: str, name: str, chat_type: str = 'private', cli_msg_id: str = ''
):
    """Put an emoji reaction on one message (`zalo_add_reaction`, naota-zalo 1.7.0+). `(ok, error)`.

    `cli_msg_id` may be empty: the MCP then finds it in its buffer or history.
    """
    conn = _connection_of(tk)
    if not conn:
        return False, _connection_gone()
    args = {
        'threadId': str(chat_id),
        'threadType': _thread_type(chat_type),
        'msgId': str(msg_id),
        'reaction': str(name),
    }
    if cli_msg_id:
        args['cliMsgId'] = str(cli_msg_id)
    try:
        answer = await _channel()._goi(conn, 'zalo_add_reaction', args)
    except Exception as e:
        return False, str(e)[:300]
    if isinstance(answer, dict) and answer.get('success') is False:
        return False, _refusal(answer)
    return True, ''


# Renaming from the inbox. A group gets a new name for every member (`group rename`); a person gets
# the owner's private nickname, seen only by this account (`friend alias`), like renaming a contact.
RENAMES = {'group': 'title', 'private': 'alias'}
RENAME_TIMEOUT = 40


async def rename(tk: dict, chat_id: str, name: str, chat_type: str = 'private'):
    """Rename a chat on Zalo through the CLI, in the signed-in account's session. `(ok, error)`."""
    import zalo_cli

    conn = _connection_of(tk)
    home = zalo_cli.home_of(conn) if conn else ''
    if not home:
        return False, localefmt.chu(
            'tài khoản Zalo này chưa đăng nhập hoặc đã tắt',
            'this Zalo account is not signed in or is off',
        )
    is_group = str(chat_type or '') == 'group'
    command = ['group', 'rename'] if is_group else ['friend', 'alias']
    ok, _d, err = await zalo_cli.run_cli(
        {'home': home}, command, [str(chat_id), str(name)], timeout=RENAME_TIMEOUT
    )
    if not ok:
        return False, str(err or '')[:300]
    zc = _channel()
    conn_id = str(conn.get('id') or '')
    if is_group:
        # The read loop names a group from its own thread table, refreshed every few minutes;
        # without this the next message there would still show the old name.
        zc.note_thread_name(conn_id, str(chat_id), str(name))
    else:
        zc.note_alias(conn_id, str(chat_id), str(name))
    return True, ''


async def gui_anh(tk: dict, chat_id: str, paths, chat_type: str = 'private'):
    """Send the images the bot asked for, after its text. `(ok, error)`.

    The MCP send tool takes text only, so images go through the CLI (`msg send-image`) in the
    signed-in account's session, like tags. `paths` are absolute and already vetted by
    `bot_images.pick`.
    """
    import zalo_cli

    conn = _connection_of(tk)
    if not conn:
        return False, _connection_gone()
    home = zalo_cli.home_of(conn)
    files = [str(p) for p in (paths or []) if str(p or '').strip()]
    if not files or not home:
        return False, localefmt.chu(
            'không có ảnh hoặc thư mục phiên để gửi', 'no image or session folder to send with'
        )
    ok, _data, err = await zalo_cli.run_cli(
        {'home': home},
        ['msg', 'send-image'],
        [str(chat_id), *files],
        ['-t', str(_thread_type(chat_type))],
    )
    if ok:
        return True, ''
    return False, str(err or '')[:300]


IMAGE_SUFFIXES = ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp')


async def send_file(
    tk: dict, chat_id: str, path: str, caption: str = '', chat_type: str = 'private'
):
    """Send one image or file the owner picked in the inbox. `(ok, error)` like `gui`.

    An image goes the way the bot's images go (`gui_anh`), with any caption as a message after it;
    another file goes through the MCP file tool (`zalo_cli.send_files`), which carries the caption
    itself. Each is noted as our own send first, so its echo is not taken for the owner typing.
    """
    import zalo_cli
    import zalo_personal_channel as zc

    conn = _connection_of(tk)
    if not conn:
        return False, _connection_gone()
    conn_id = str(conn.get('id') or '')
    chat = str(chat_id)
    file = Path(str(path))
    if file.suffix.lower() not in IMAGE_SUFFIXES:
        zc.ghi_da_gui(conn_id, chat, caption or file.name)
        ok, _data, err = await zalo_cli.send_files(
            conn_id, zalo_cli.home_of(conn), chat, [file], _thread_type(chat_type), caption
        )
        return (True, '') if ok else (False, str(err or '')[:300])
    zc.ghi_da_gui_anh(conn_id, chat, 1)
    ok, err = await gui_anh({'id': conn_id}, chat_id, [str(file)], chat_type)
    if not ok and not send_uncertain(err):
        zc.forget_sent_images(conn_id, chat, 1)
    if not ok or not str(caption or '').strip():
        return ok, err
    zc.ghi_da_gui(conn_id, chat, caption)
    return await gui({'id': conn_id}, chat_id, caption, chat_type)


# Message kinds a bot turn can start from (a member joining is an event and is let through too).
_TURN_KINDS = ('text', 'image', 'file', 'reaction', 'video', 'audio', 'sticker')

_STALE_NOTE = (
    '[Ghi chú của Naota, không phải lời khách: câu trả lời trước của bạn CHƯA được gửi '
    'vì khách nhắn thêm trong lúc bạn soạn. Các tin khách chưa được đáp, theo thứ tự: '
    '{texts}. Hãy trả lời MỘT lần cho các tin này cùng tin mới '
    'bên dưới, đừng hỏi lại điều khách đã nói. Việc lượt trước đã làm bằng công cụ (ghi file, '
    'gửi tin, đặt lịch) là ĐÃ xong, đừng làm lại.]'
)


def _discard(files) -> None:
    for file in files:
        file.unlink(missing_ok=True)


def _clock(ts: float) -> str:
    """HH:MM in the time zone from Settings, not the machine's (a VPS usually runs UTC)."""
    from datetime import datetime

    return datetime.fromtimestamp(ts, localefmt.tz()).strftime('%H:%M')


class Transport:
    """Transport for a bot on the personal Zalo channel, per the `chatbot_runtime.start_bot` contract.

    It does NOT read messages itself: the read loop of `zalo_personal_channel` is the only reader
    (one cursor; two readers would steal each other's messages). This class registers there, is
    handed each new customer message, and replies through `gui`. `token` is the Zalo connection id
    (see `channel_accounts.get_token`).
    """

    def __init__(
        self,
        token,
        whitelist,
        answer_fn,
        command_fn=None,
        download_dir=None,
        commands=None,
        precheck_fn=None,
        event_fn=None,
        giau_trang_thai=True,
        cfg_fn=None,
        policy=None,
        **_,
    ):
        self.conn_id = str(token or '')
        self.account_id = self.conn_id
        self.answer_fn = answer_fn
        self.precheck_fn = precheck_fn
        self.download_dir = download_dir
        self.event_fn = event_fn  # group service events; only "thay_nhom" is used here
        self.cfg_fn = cfg_fn  # the bot's LIVE settings (how it speaks in groups)
        self.policy = policy  # group reply judge hooks, see chatbot_runtime.PolicyHooks
        self.status = 'off'
        self.last_error = ''
        self._task = None
        self._khoa = {}  # thread -> Lock: one turn per chat, so replies never overlap
        # (thread, sender) -> {"n", "ev", "task", "photos"}: wordless group photos for one turn.
        self._photo_batch = {}

    def _cfg(self) -> dict:
        return (self.cfg_fn() if self.cfg_fn else {}) or {}

    def _say(self, text: str) -> None:
        print(f'[zalo-personal bot {self.conn_id}] {text}', file=sys.stderr)

    def _saved_yield_minutes(self):
        """The bot's `nhuong_tay_phut` as an int, or None when the owner never set it."""
        value = self._cfg().get('nhuong_tay_phut')
        if value is None or not str(value).strip():
            return None
        return max(0, int(value))

    def tay_im(self) -> int:
        """Seconds the bot stands back after the owner types by hand.

        The bot's `nhuong_tay_phut` setting, 0 meaning never; unset falls back to the channel default
        (`zalo_personal_channel.TAY_IM`, ten minutes).
        """
        import zalo_personal_channel as zc

        minutes = self._saved_yield_minutes()
        if minutes is None:
            return zc.TAY_IM
        return minutes * 60

    def yield_explicit(self) -> bool:
        """True when the owner saved a yield time on this bot.

        Only then do groups follow the newer rule (tags answered during the window, held messages
        released afterwards); otherwise groups stay silent for the whole window as before.
        """
        return self._saved_yield_minutes() is not None

    def group_typing(self) -> bool:
        """Show "typing..." in groups once the bot decided to answer (on when never set)."""
        import chatbot_store

        return chatbot_store.group_typing_on(self._cfg())

    def nhan_ket_ban(self) -> bool:
        """Whether this bot accepts friend requests and reads their intro (`zalo_friend_intake`)."""
        value = self._cfg().get('nhan_ket_ban')
        return value is True or str(value).strip().lower() in ('1', 'true', 'yes', 'on')

    # ---- lifecycle --------------------------------------------------------------------------
    def start(self):
        import zalo_personal_channel as zc

        zc.dang_ky_bot(self.conn_id, self)
        self.status = 'starting'
        self._task = asyncio.get_running_loop().create_task(self._watch_health())

    def stop(self):
        import zalo_personal_channel as zc

        zc.huy_dang_ky_bot(self.conn_id, self)
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None
        self.status = 'off'

    def _health(self, zc) -> tuple:
        """`(status, last_error)` for the bot card: green only while the read loop really reads."""
        state = zc._TT.get(self.conn_id) or {}
        if not zc.ket_noi_theo_id(self.conn_id):
            return 'error', localefmt.chu(
                'Kết nối Zalo này không còn (hoặc đang tắt) ở trang Kết nối, bot không nhận được tin.',
                'This Zalo connection is gone (or turned off) on the Connections page, '
                'so the bot receives no messages.',
            )
        if state.get('loi'):
            return 'error', str(state['loi'])
        if zc.evicted_recently(self.conn_id):
            # Reading works, but another session of the account holds the live socket, so the bot
            # only hears for a few seconds after each reconnect. Green here once hid three hours
            # of missed tags.
            return 'error', localefmt.chu(
                'Một phiên khác của cùng nick đang giành kết nối Zalo, bot lỡ phần lớn tin. Đóng Zalo '
                'Web của nick này và các Naota hay Claude khác dùng cùng nick.',
                'Another session of this account keeps taking the Zalo connection, so the bot misses '
                'most messages. Close Zalo Web for this account and any other Naota or Claude client '
                'using it.',
            )
        if state.get('lan_cuoi'):
            return 'polling', ''
        return 'starting', None

    async def _watch_health(self):
        import zalo_personal_channel as zc

        while True:
            try:
                status, problem = self._health(zc)
                self.status = status
                if problem is not None:
                    self.last_error = problem
            except Exception:
                pass
            await asyncio.sleep(10)

    # ---- one customer message -----------------------------------------------------------------
    def _che_do_nhom(self, thread: str = '') -> str:
        """When the bot speaks in group `thread`: the group's own choice from the inbox, else the bot's."""
        try:
            cfg = self._cfg()
            if thread:
                import chatbot_runtime

                where = {'chat_id': str(thread), 'chat_type': 'group', 'account_id': self.conn_id}
                cfg = chatbot_runtime.apply_chat_reply_when(cfg, where)
            return str(cfg.get('reply_when') or '')
        except Exception:
            return ''

    async def _report_group_seen(self, thread: str, ev: dict):
        """Tell the supervisor a group exists, so a group not yet allowed shows up on the bot card's
        waiting list with an Allow button; otherwise the owner would have to dig out the group id."""
        if not self.event_fn:
            return
        seen = {'chat_id': thread, 'chat_title': str(ev.get('chat_title') or '')}
        try:
            pending = self.event_fn('thay_nhom', seen)
            if asyncio.iscoroutine(pending):
                await pending
        except Exception as e:
            self._say(f'báo nhóm lỗi: {e}')

    def _remember_bare_photo(self, ev: dict, thread: str) -> bool:
        """Keep a wordless group photo for the sender's next turn. True when it counts (not ours, not old)."""
        import zalo_personal_channel as zc

        own_uid = zc.identity(self.conn_id).get('uid')
        sender = str(ev.get('sender_id') or '')
        url = str((ev.get('metadata') or {}).get('image_url') or '')
        if not sender or not url or (own_uid and sender == own_uid):
            return False
        if time.time() - float(ev.get('created_at') or 0) > zc.TUOI_TOI_DA:
            return False
        photo = {
            'chat_id': thread,
            'chat_type': 'group',
            'user_id': sender,
            'co_anh': True,
            'image_url': url,
            'message_id': str(ev.get('external_message_id') or ''),
            'account_id': self.conn_id,
        }
        try:
            self.policy.nho_anh(photo)
        except Exception as e:  # noqa: BLE001 - a broken photo memory must not stop the read loop
            self._say(f'nhớ ảnh trơn lỗi: {type(e).__name__}: {e}')
        return True

    def _gather_photo(self, ev: dict, thread: str) -> None:
        """In "every message" mode a wordless group photo earns a turn of its own.

        Photos one person sends in a row are pooled: the turn runs once they pause for
        PHOTO_GATHER_S, as "[N ảnh, không kèm lời nhắn]" with every photo. A text from that person
        in the meantime takes the photos along instead (`_drop_photo_batch`).
        """
        key = (thread, str(ev.get('sender_id') or ''))
        batch = self._photo_batch.setdefault(key, {'n': 0, 'ev': None, 'task': None, 'photos': []})
        batch['n'] += 1
        earlier = batch['ev']
        if earlier is not None:
            batch['photos'].append(
                {
                    'url': str((earlier.get('metadata') or {}).get('image_url') or ''),
                    'msg': str(earlier.get('external_message_id') or ''),
                }
            )
        batch['ev'] = ev
        if batch['task'] is not None:
            batch['task'].cancel()
        batch['task'] = asyncio.get_running_loop().create_task(self._release_photos(key))

    def _drop_photo_batch(self, thread: str, sender: str) -> None:
        batch = self._photo_batch.pop((thread, str(sender or '')), None)
        if batch and batch.get('task') is not None:
            batch['task'].cancel()

    async def _release_photos(self, key) -> None:
        await asyncio.sleep(PHOTO_GATHER_S)
        batch = self._photo_batch.pop(key, None)
        if not batch or not batch.get('ev'):
            return
        last = dict(batch['ev'])
        last['metadata'] = dict(
            last.get('metadata') or {},
            photo_batch=int(batch['n']),
            more_images=batch.get('photos') or [],
        )
        await self.xu_ly(last)

    def _may_still_answer(self, meta: dict, thread: str, zc, conversations) -> bool:
        """Re-check, once the chat lock is held, what may have changed while waiting for it."""
        called_in_group = (
            meta.get('chat_type') == 'group'
            and (meta.get('mentioned') or meta.get('reply_to_bot'))
            and zc.yield_explicit(self.conn_id)
        )
        if zc._BOTS.get(self.conn_id) is not self or not zc.ket_noi_theo_id(self.conn_id):
            return False
        if zc.chu_vua_nhan_tay(self.conn_id, thread) and not called_in_group:
            return False
        return conversations.che_do('zalo_personal', self.conn_id, thread) != 'human'

    async def _fetch_customer_files(
        self, files: list, text: str, meta: dict, thread: str, only_file: bool
    ) -> tuple:
        """Download the customer's files into the bot brain's `inbox/khach` and mark them in the turn.

        Returns `(text, downloaded files, carry on?)`. It runs with the chat lock held, so it checks
        again what may have changed while waiting (bot off, owner typing, takeover). Saving a file
        WRITES into the brain, so the bot needs at least the write level; a read-only bot does not
        download. A turn made only of files stops when it cannot download; a turn with words goes
        on and the Agent is told a file was sent. A turn cancelled after downloading deletes what it
        downloaded, leaving no litter in the brain.
        """
        import chatbot_store
        import conversations
        import zalo_attachments
        import zalo_personal_channel as zc

        # A per-chat exception may raise a chat to "Can write" on a read-only bot.
        cfg = chatbot_store.ap_ngoai_le(self._cfg(), meta)
        if cfg.get('muc_quyen') not in ('auto', 'full'):
            if only_file:
                return text, [], False
            note = '\n[Khách có gửi kèm file; bot này không có quyền lưu file nên không mở được.]'
            return text + note, [], True
        # A group message that tags or replies to the account is answered during the owner's yield
        # when the bot's yield time was set explicitly (see `xu_ly`), so its file is needed too.
        if not self._may_still_answer(meta, thread, zc, conversations):
            return text, [], False
        verdict = self.precheck_fn(text, meta)
        if asyncio.iscoroutine(verdict):
            verdict = await verdict
        if verdict is not None:
            return text, [], False
        folder = self.download_dir(thread) if callable(self.download_dir) else self.download_dir
        inbox = Path(folder) if folder else None
        if inbox is None or inbox.parts[-2:] != ('inbox', 'khach'):
            raise ValueError('thiếu thư mục inbox/khach của brain bot')
        downloaded = []
        for attachment in files:
            saved, why = await zalo_attachments.fetch_file(attachment, inbox)
            if not saved:
                text += '\n[Không tải được file Zalo: ' + why + '. Không suy đoán nội dung.]'
                continue
            downloaded.append(saved)
            # Off the event loop: a long PDF takes a moment to become text.
            text += '\n' + await asyncio.to_thread(zalo_attachments.turn_text, saved)
        if zc._BOTS.get(self.conn_id) is not self:
            _discard(downloaded)
            return text, [], False
        return text, downloaded, True

    @staticmethod
    def _accepts(chat_type, kind, md: dict, joined) -> bool:
        """Whether a message of this chat and kind can start a turn at all."""
        if joined and chat_type != 'group':
            return False
        if chat_type not in ('private', 'group'):
            return False
        if kind not in _TURN_KINDS and not joined:
            return False
        # A bare sticker in a group never calls the bot.
        return not (kind == 'sticker' and chat_type == 'group' and not md.get('gop'))

    def _customer_files(self, ev: dict, md: dict, kind, group: bool, zc) -> list:
        """Files the customer sent with this turn, when they may be downloaded at all.

        Nothing is downloaded for the wrong account, a sender who is not a customer or is unknown,
        a private chat whose sender is not its owner, or a bot without a precheck.
        """
        if md.get('gop'):
            raw = md.get('attachments') or []
        elif kind == 'file':
            raw = [md.get('attachment')]
        else:
            raw = []
        files = [a for a in raw if isinstance(a, dict)]
        if not files:
            return files
        sender = ev.get('sender_id')
        trusted = (
            str(ev.get('account_id') or '') == self.conn_id
            and ev.get('sender_type') == 'customer'
            and sender
            and self.precheck_fn
            and zc.ket_noi_theo_id(self.conn_id)
            and (group or str(sender) == str(ev.get('external_chat_id')))
        )
        return files if trusted else []

    def _text_without_words(
        self, ev, md, kind, chat_type, has_photo, audio_urls, video_url, thread
    ):
        """`(turn text, sticker key)` for a message with no words; an empty text means no turn.

        A wordless group photo does not call the bot but is REMEMBERED, since the usual way is to
        send a photo and then "@bot please look". This runs before any await, so a photo and the tag
        arriving in the same read are remembered before the tag's turn needs the photo. In a private
        chat a wordless photo is still someone asking to look at it, so it goes to the bot.
        """
        if has_photo and chat_type == 'group' and self.policy is not None:
            pooled = int(md.get('photo_batch') or 0)
            if pooled > 1:
                return f'[{pooled} ảnh, không kèm lời nhắn]', None
            if pooled:
                return '[Một ảnh, không kèm lời nhắn]', None
            # "Every message" includes photos with no words; other modes keep the photo for the
            # sender's next turn only.
            if self._remember_bare_photo(ev, thread) and self._che_do_nhom(thread) == 'always':
                self._gather_photo(ev, thread)
            return '', None
        if audio_urls and not has_photo and not video_url:
            import chatbot_runtime

            return chatbot_runtime.AUDIO_TRON, None
        if video_url and not has_photo:
            import chatbot_runtime

            return chatbot_runtime.VIDEO_TRON, None
        if kind == 'sticker' and chat_type != 'group':
            key, now = (self.conn_id, thread), time.time()
            if now - _STICKER_TURNS.get(key, 0) < STICKER_TURN_GAP:
                return '', None
            for expired in [k for k, at in _STICKER_TURNS.items() if now - at >= STICKER_TURN_GAP]:
                del _STICKER_TURNS[expired]
            # Counted only once the turn really reaches the bot, after the gates below.
            return '[The customer sent a sticker with no words]', key
        if has_photo and chat_type == 'private' and md.get('image_url'):
            return '[Khách gửi một ảnh, không kèm lời nhắn]', None
        return '', None

    def _turn_meta(self, ev: dict, md: dict, thread: str, group: bool, is_reaction: bool) -> dict:
        if md.get('gop'):
            react_to = str(md.get('react_to') or '')
            react_cli = md.get('react_to_cli')
        else:
            react_to = '' if is_reaction else str(ev.get('external_message_id') or '')
            react_cli = md.get('cliMsgId')
        meta = {
            'chat_id': thread,
            'chat_type': 'group' if group else 'private',
            'chat_title': str(ev.get('chat_title') or '') if group else '',
            # In a group the sender is not the chat: quotas and the inbox key on the person.
            'user_id': str(ev.get('sender_id') or ('' if group else thread)),
            'user_name': str(ev.get('sender_name') or ''),
            'username': '',
            'message_id': str(ev.get('external_message_id') or ''),
            'account_id': self.conn_id,
            # Where a reaction from the bot would go: this message, or the last real message of a
            # merged private turn. Never onto a reaction.
            'react_to': react_to,
            'react_to_cli': str(react_cli or ''),
        }
        if is_reaction:
            meta['reaction'] = True
        # The text this message quotes: staff answering a bot question name its request code there
        # (staff_requests.pick). A quoted photo carries JSON, not words, and is left out.
        quoted_msg = md.get('replyTo') if isinstance(md.get('replyTo'), dict) else {}
        quoted = str(quoted_msg.get('text') or quoted_msg.get('msg') or '').strip()
        if quoted and not quoted.startswith('{'):
            meta['reply_to_text'] = quoted[:1000]
        return meta

    def _attach_media(self, meta, md, text, thread, group, joined, is_reaction, has_photo, zc):
        """Put the photo or video this turn is about into `meta`; returns the possibly extended text."""
        if has_photo:
            meta['co_anh'] = True
            # The photo's link, so the bot can look at it (see `chatbot_runtime.anh_cho_bot`).
            meta['image_url'] = str(md.get('image_url') or '')
            if md.get('more_images'):
                meta['more_images'] = list(md['more_images'])  # the album's earlier photos
            if not group:
                zc.nho_anh_rieng(self.conn_id, thread, meta['image_url'])
        elif not joined and not is_reaction:
            # A message QUOTING a photo shows the bot that photo. It wins over the latest private
            # photo: the quoted one is the photo meant, the latest one only a guess.
            quoted_url = zc.anh_duoc_quote(self.conn_id, thread, md)
            recent = None if quoted_url or group else zc.anh_rieng_gan_day(self.conn_id, thread)
            if quoted_url:
                meta.update(co_anh=True, image_url=quoted_url, anh_quote=True)
            elif recent:
                # Words right after a private photo ("is this right?"): bring the photo along and
                # say it came in an earlier message.
                sent_at, url = recent
                meta.update(co_anh=True, image_url=url, anh_truoc=True)
                text = (
                    text
                    + '\n[Kèm ảnh khách gửi lúc '
                    + _clock(sent_at)
                    + ' trong cuộc chat này, có thể liên quan tới tin trên]'
                )
        return text

    def _attach_video(
        self, meta, md, ev, thread, group, joined, is_reaction, audio_urls, video_url, zc
    ):
        if audio_urls:
            meta['audio_urls'] = audio_urls
        if video_url:
            meta['video_url'] = video_url
            meta['video_msg'] = str(md.get('video_msg') or ev.get('external_message_id') or '')
            zc.remember_private_video(self.conn_id, thread, video_url, meta['video_msg'])
            return
        if group or joined or is_reaction:
            return
        earlier = zc.recent_private_video(self.conn_id, thread)
        if earlier:
            # Words right after a video ("please help with this"): show that video again.
            sent_at, url, msg_id = earlier
            meta.update(video_url=url, video_msg=msg_id, video_truoc=_clock(sent_at))

    async def xu_ly(self, ev: dict):
        """Decide whether to answer one customer message, and answer it if so.

        Gates, cheapest first (any gate that stops the turn costs no model call):
          - words, a file, or a photo WITH a caption (the caption counts as the message, so "@bot ..."
            in a caption is a real tag), in a private chat or a group. Voice is skipped; files are
            fetched after the precheck; a wordless group photo is remembered for that person's next
            call and, in "every message" mode, gathered into a turn of its own;
          - messages older than `TUOI_TOI_DA` are skipped (the MCP buffer right after start);
          - the owner just typed in this chat by hand: the bot stands back;
          - a group must be allowed by the owner (until then: total silence, plus the waiting list);
          - self-judging mode with nobody called: does it look like a question, then wait
            `NHUONG_GIAY` to stand back if someone types by hand meanwhile;
          - then the bot's general rules (takeover, quotas, document lookup) inside `answer_fn`;
          - last, the bot decides: an Agent writing `[IM_LANG]` means nothing is sent.

        In a GROUP the bot never says a fixed sentence (like Telegram's "not enabled for this
        group"): this account is a real person, and such a line tells the whole group it is a machine.
        """
        import chatbot_tu_dong
        import conversations  # late: conversations loads the channel table on import
        import zalo_personal_channel as zc

        chat_type = ev.get('chat_type')
        kind = ev.get('message_type')
        md0 = ev.get('metadata') or {}
        joined = md0.get('member_join')
        if not self._accepts(chat_type, kind, md0, joined):
            return
        group = chat_type == 'group'
        # A customer's emoji reaction arrives as its describing line. Whether it deserves an answer
        # is for the judge (group, self-judging) or the Agent (everywhere else) to say.
        is_reaction = kind == 'reaction'
        files = self._customer_files(ev, md0, kind, group, zc)
        only_file = kind == 'file'
        if only_file and not files:
            return
        has_photo = kind == 'image'
        private_turn = chat_type == 'private' and not joined
        # A video sent in this private turn; the bot looks at its frames (`chatbot_runtime`).
        video_url = str(md0.get('video_url') or '') if private_turn else ''
        # Voice messages of this private turn: a merged turn carries a list, one message its link.
        audio_urls = []
        if private_turn and md0.get('gop'):
            audio_urls = list(md0.get('audio_urls') or [])
        elif private_turn and kind == 'audio' and md0.get('audio_url'):
            audio_urls = [md0['audio_url']]
        merged = bool(md0.get('gop'))
        if joined:
            # The newcomer is the "sender", so a reply tags them. Naota writes no greeting itself.
            text = cau_vao_nhom(ev)
        elif has_photo and not merged:
            text = conversations.chu_thich_anh(ev.get('text'))
        elif kind in ('video', 'audio', 'sticker') and not merged:
            text = ''  # its text is a link or raw data
        else:
            # A merged turn (`zalo_personal_channel.gop_tin`) already joined the captions.
            text = str(ev.get('text') or '').strip()
        if only_file and not text:
            text = '(người dùng gửi file)'
        thread = str(ev.get('external_chat_id') or '')
        if not thread:
            return
        sticker_key = None
        if not text:
            text, sticker_key = self._text_without_words(
                ev, md0, kind, chat_type, has_photo, audio_urls, video_url, thread
            )
            if not text:
                return
        if (
            group
            and self._photo_batch
            and not md0.get('photo_batch')
            and not joined
            and not is_reaction
        ):
            # A message from someone whose photos are pooled answers for them: this turn picks up the
            # remembered photo (`chatbot_runtime.gan_anh_cho`), so the pooled turn is dropped.
            self._drop_photo_batch(thread, ev.get('sender_id'))
        # Unknown whether the chat is a group or private, even after asking the thread table: no
        # answer. Guessing private would answer every message of a group under a real name.
        if md0.get('chua_ro_loai'):
            return
        # A message from THIS account (id learned from its own messages) is never a customer, even
        # when the MCP did not flag it as ours; otherwise the bot answers itself.
        own_uid = zc.identity(self.conn_id).get('uid')
        if own_uid and str(ev.get('sender_id') or '') == own_uid:
            return
        if group:
            await self._report_group_seen(thread, ev)
        # A turn held for "owner has not replied" (`zc.xa_cho_chu`) is old on purpose. It is let go
        # once the bot's yield time has passed since the owner's LAST hand-typed message; in groups
        # only when that yield time was saved explicitly (`zc.yield_explicit`).
        released = bool(md0.get('sau_chu_im'))
        created = float(ev.get('created_at') or 0)
        if time.time() - created > zc.TUOI_TOI_DA and not released:
            return
        # With a 0-minute yield the bot stays active, but a private message the owner has already
        # answered by hand is not answered again under the owner's name.
        if not group and zc.owner_typed_after(self.conn_id, thread, created):
            return
        # The owner just typed: the bot stands back (`nhuong_tay_phut`). In a GROUP of a bot with an
        # explicit yield time, a message that tags or replies to the account is still answered:
        # leaving someone who called by name waiting three minutes abandons them. Decided below once
        # it is known whether the message calls the bot. Without the setting the old rule holds.
        owner_active = zc.chu_vua_nhan_tay(self.conn_id, thread)
        if owner_active and (not group or not zc.yield_explicit(self.conn_id)):
            return
        meta = self._turn_meta(ev, md0, thread, group, is_reaction)
        # Labels the owner gave this chat in the Zalo app (naota-zalo 1.6.0): the bot may skip chats
        # labelled e.g. "Gia đình" and sees the labels in its prompt. Cached per connection; any
        # failure leaves the list empty and the turn runs as before.
        try:
            meta['zalo_labels'] = await zc.labels_of_chat(self.conn_id, thread)
        except Exception as e:  # noqa: BLE001
            meta['zalo_labels'] = []
            self._say(f'tag Zalo lỗi: {type(e).__name__}')
        text = self._attach_media(
            meta, md0, text, thread, group, joined, is_reaction, has_photo, zc
        )
        self._attach_video(
            meta, md0, ev, thread, group, joined, is_reaction, audio_urls, video_url, zc
        )
        called, verdict = False, None
        if joined:
            # An event, not chat: it reaches the Agent in every allowed group whatever "reply when"
            # says (see `chatbot_runtime._ly_do_im`) and skips the judge, which scores chat.
            meta['member_join'] = True
            called = True
            if owner_active:
                return
        elif group:
            conn = zc.ket_noi_theo_id(self.conn_id) or {}
            tagged, replied = zc.nhan_dien_goi(self.conn_id, ev, (conn.get('label') or '',))
            meta['mentioned'], meta['reply_to_bot'] = tagged, replied
            called = tagged or replied
            if owner_active and not called:
                return  # the owner is talking in the group and nobody called the bot
            if self.policy is not None:
                # Names the account goes by (connection label, learned display name), to catch a
                # plain call by name; `prepare` sets `meta["mentioned"]` for a sure call.
                meta['aliases_auto'] = [
                    conn.get('label') or '',
                    zc.identity(self.conn_id).get('ten') or '',
                ]
                meta['ts'] = float(ev.get('created_at') or time.time())
                try:
                    verdict = self.policy.prepare(text, meta)
                except Exception as e:  # noqa: BLE001 - a broken judge keeps the old rules
                    verdict = None
                    self._say(f'bộ phán xử lỗi: {type(e).__name__}: {e}')
                called = called or bool(meta.get('mentioned'))
        if group and not joined and not is_reaction:
            files = self._group_files(ev, md0, text, thread, files, only_file, called, zc)
        try:
            if self.precheck_fn:
                blocked = self.precheck_fn(text, meta)
                if asyncio.iscoroutine(blocked):
                    blocked = await blocked
                if blocked is not None:  # {} means silence, {"reply": ...} a fixed sentence
                    fixed = str((blocked or {}).get('reply') or '').strip()
                    if fixed and not group:
                        await self._gui(thread, fixed, 'private')
                    return
            if only_file and group and not called and self._che_do_nhom(thread) != 'always':
                return  # a file dropped in a group without calling the bot: not fetched, not judged
            if group and not called and self._che_do_nhom(thread) == 'auto':
                if not await self._self_judged_go(
                    verdict, is_reaction, text, thread, zc, chatbot_tu_dong
                ):
                    return
            lock = self._khoa.setdefault(thread, asyncio.Lock())
            async with lock:
                await self._locked_turn(
                    thread, text, meta, md0, files, only_file, group, chat_type, sticker_key, zc
                )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.last_error = f'{type(e).__name__}: {e}'[:300]
            self._say(f'lượt hỏng: {self.last_error}')

    def _group_files(self, ev, md, text, thread, files, only_file, called, zc) -> list:
        """Group files (see `zc.remember_bare_file`): a file nobody addressed to the bot waits for its
        sender's next call; a call quoting a file, or right after the sender's bare file, gets it."""
        sender = str(ev.get('sender_id') or '')
        if only_file and files and not called and self._che_do_nhom(thread) != 'always':
            zc.remember_bare_file(
                self.conn_id, thread, sender, files[0], float(ev.get('created_at') or 0)
            )
            return files
        may_fetch = (
            called
            and not files
            and sender
            and ev.get('sender_type') == 'customer'
            and self.precheck_fn
            and str(ev.get('account_id') or '') == self.conn_id
        )
        if not may_fetch:
            return files
        recent = zc.asks_for_file(text) and zc.recent_group_files(
            self.conn_id, thread, str(ev.get('external_message_id') or '')
        )
        return (
            zc.quoted_file(self.conn_id, thread, md)
            or zc.take_bare_files(self.conn_id, thread, sender)
            or recent
            or []
        )

    async def _self_judged_go(self, verdict, is_reaction, text, thread, zc, question_check) -> bool:
        """Self-judging group mode with nobody called: should this message get a turn?"""
        if verdict and verdict.get('mode') == 'on':
            # The judge replaces the keyword gate; obvious non-starters were logged and dropped there.
            if verdict.get('action') == 'drop':
                return False
        elif is_reaction or not question_check.nhin_nhu_cau_hoi(text)[0]:
            # Without the judge only what looks like a question is answered; a reaction never is.
            return False
        # Wait BEFORE taking the chat lock: the lock belongs to tagged turns, which must not queue
        # behind a turn that is sleeping.
        await asyncio.sleep(zc.NHUONG_GIAY)
        if zc.chu_vua_nhan_tay(self.conn_id, thread):
            return False
        # The bot was switched off while waiting: the Off button must act at once.
        return zc._BOTS.get(self.conn_id) is self

    async def _locked_turn(
        self, thread, text, meta, md, files, only_file, group, chat_type, sticker_key, zc
    ):
        downloaded = []
        customer_words = text  # the customer's own words, before any file text is added
        if files:
            text, downloaded, carry_on = await self._fetch_customer_files(
                files, text, meta, thread, only_file
            )
            if not carry_on:
                return
            if group:
                # This turn read them, so a later call does not fetch them again from the group's
                # history. Marked only now: a turn stopped earlier (precheck, takeover) used none.
                zc.mark_files_given(self.conn_id, thread, files)
        # A stale answer (`zc.bo_do_gui`): this private turn follows one dropped because the
        # customer kept writing.
        stale = {}
        if not group and md.get('seq_cuoi') is not None:
            meta['seq_cuoi'] = int(md['seq_cuoi'])
            stale = zc.lay_bo_do(self.conn_id, thread)
            meta['bo_do_n'] = int(stale.get('n') or 0)
            if stale:
                meta['ghi_chu_dau'] = _STALE_NOTE.format(texts=' / '.join(stale['texts']))
        # "Typing..." while the reply is written. Private chat: from the start of the turn, after
        # TYPING_DELAY so a quick silent turn shows nothing. Group: only once `chatbot_runtime` knows
        # the turn will be answered, with no delay; most group turns end in silence by design and
        # an indicator followed by nothing reads as a person who changed their mind.
        typing = TypingHandle(self.conn_id, thread, chat_type)
        if not group:
            typing.start()
        elif self.group_typing():
            meta['_on_compose'] = lambda: typing.start(0)
        if sticker_key:
            _STICKER_TURNS[sticker_key] = time.time()
        try:
            await self._answer_and_send(
                thread, text, meta, chat_type, group, downloaded, stale, customer_words, zc
            )
        finally:
            # Held until the reply (and its images) went out, so the group never sees a gap.
            typing.stop()

    async def _answer_and_send(
        self, thread, text, meta, chat_type, group, downloaded, stale, customer_words, zc
    ):
        try:
            out = await self.answer_fn(text, meta, None)
        except BaseException:
            _discard(downloaded)
            if stale:
                zc.bo_do_gui(self.conn_id, thread, stale['texts'], int(stale.get('n') or 0))
            raise
        images = []
        row = int(out.get('_zalo_delivery_row_id') or 0) if isinstance(out, dict) else 0
        if not isinstance(out, dict):
            reply = str(out or '').strip()
        else:
            if out.get('khach_nhan_them'):
                # The customer wrote more while this was composed: drop the old answer and keep their
                # words for the next turn, which is already waiting for the lock.
                _discard(downloaded)
                pending = [*(stale.get('texts') or []), customer_words]
                zc.bo_do_gui(self.conn_id, thread, pending, int(stale.get('n') or 0) + 1)
                self._set_delivery(row, 'cancelled', reason='superseded')
                return
            if out.get('reaction') and zc._BOTS.get(self.conn_id) is self:
                await self._react(thread, chat_type, meta, str(out['reaction']))
            if out.get('im_lang'):
                self._set_delivery(row, 'cancelled', reason='silent')
                return
            reply = str(out.get('text') or '').strip()
            # Images the Agent asked to send, already vetted by `bot_images.pick`.
            for item in out.get('files') or []:
                path = str((item.get('path') if isinstance(item, dict) else item) or '')
                if path:
                    images.append(path)
        if not (reply or images) or zc._BOTS.get(self.conn_id) is not self:
            if row:
                self._set_delivery(row, 'cancelled', reason='bot_stopped')
            return
        sent = None
        if reply:
            sent = await self._gui(thread, reply, chat_type, meta, receipt_row=row)
        if images:
            images_ok = await self._gui_anh(thread, images, chat_type)
            if not reply and images_ok:
                self._set_delivery(row, 'accepted')
            elif not reply:
                self._set_delivery(row, 'unknown', reason='image_unconfirmed')
        if reply and group and self.policy is not None and sent is not False:
            self.policy.replied(meta, reply)

    async def _react(self, thread: str, chat_type: str, meta: dict, name: str) -> None:
        """Put the reaction the judge or the Agent chose on the customer's message.

        No target (a turn made only of reactions) or an unknown name: nothing happens. A failure only
        shows on the bot card; the turn goes on.
        """
        import bot_reaction
        import zalo_personal_channel as zc

        meta = meta or {}
        target = str(meta.get('react_to') or '')
        if not target or name not in bot_reaction.NAMES:
            return
        bot_name = str(self._cfg().get('name') or '')
        # Noted BEFORE sending: the echo may reach the read loop in the very next round.
        zc.remember_bot_reaction(self.conn_id, thread, target, name, bot_name)
        ok, err = await send_reaction(
            {'id': self.conn_id},
            thread,
            target,
            name,
            chat_type,
            str(meta.get('react_to_cli') or ''),
        )
        if ok:
            return
        self.last_error = localefmt.chu(
            f'Thả cảm xúc Zalo lỗi: {err}', f'Zalo reaction failed: {err}'
        )[:300]
        self._say(self.last_error)

    @staticmethod
    def _set_delivery(receipt_row: int, state: str, error: str = '', reason: str = '') -> None:
        """Settle one inbox reply.

        `error` carries the gateway's own words; `reason` is a code from
        `conversations.ZALO_DELIVERY_REASONS` that the inbox translates, for outcomes decided here.
        """
        if not receipt_row:
            return
        try:
            import conversations

            conversations.set_zalo_delivery(receipt_row, state, error, reason)
        except Exception as e:  # noqa: BLE001 - a receipt failure must never resend a message
            _log(f'storing delivery receipt failed: {type(e).__name__}: {e}')

    async def _gui(
        self,
        thread: str,
        cau: str,
        chat_type: str = 'private',
        meta: Optional[dict] = None,
        receipt_row: int = 0,
    ):
        import zalo_personal_channel as zc

        # Noted BEFORE sending, so Zalo's echo is not taken for the owner typing.
        zc.ghi_da_gui(self.conn_id, thread, cau)
        tag = None
        if chat_type == 'group':
            tag = {'uid': (meta or {}).get('user_id'), 'name': (meta or {}).get('user_name')}
        try:
            ok, err = await gui({'id': self.conn_id}, thread, cau, chat_type, tag)
        except asyncio.CancelledError:
            self._set_delivery(receipt_row, 'unknown', reason='interrupted')
            raise
        except Exception as e:  # noqa: BLE001 - a clear exception is a failed try, never retried
            ok, err = False, f'{type(e).__name__}: {e}'
        if ok:
            # The gateway took the message; that does NOT prove it was shown or read.
            self._set_delivery(receipt_row, 'accepted')
            return True
        state = 'unknown' if send_uncertain(err) else 'failed'
        self._set_delivery(receipt_row, state, str(err or ''))
        self.last_error = localefmt.chu(f'Gửi Zalo lỗi: {err}', f'Zalo send failed: {err}')[:300]
        self._say(self.last_error)
        self._log_send_failure(thread, cau, err, chat_type)
        return False

    async def _gui_anh(self, thread: str, images: list, chat_type: str = 'private'):
        import zalo_personal_channel as zc

        count = len(images)
        # Noted BEFORE sending, like `_gui`: each image returns in the read loop as our own message.
        zc.ghi_da_gui_anh(self.conn_id, thread, count)
        ok, err = await gui_anh({'id': self.conn_id}, thread, images, chat_type)
        if ok:
            return True
        if not send_uncertain(err):
            zc.forget_sent_images(self.conn_id, thread, count)
        self.last_error = localefmt.chu(
            f'Gửi ảnh Zalo lỗi: {err}', f'Zalo image send failed: {err}'
        )[:300]
        self._say(self.last_error)
        what = localefmt.chu(f'({count} ảnh)', f'({count} image(s))')
        self._log_send_failure(thread, what, err, chat_type)
        return False

    def _log_send_failure(self, thread: str, cau: str, loi: str, chat_type: str):
        """Leave a line in the bot log when a send fails.

        The reply entered the inbox BEFORE sending (see `chatbot_runtime._answer`), and `last_error`
        is wiped by the health watcher within seconds. Without this line "the bot answered" in the
        inbox and "the customer got nothing" look the same, with nowhere saying why.
        """
        try:
            import chatbot_log

            cfg = self._cfg()
            bot_id = str(cfg.get('id') or '')
            if not bot_id:
                return
            where = 'nhóm' if chat_type == 'group' else 'chat riêng'
            chatbot_log.ghi(
                bot_id,
                {
                    'chat_id': thread,
                    'chat_type': chat_type,
                    'user_name': '',
                    'hoi': f'(bot gửi tin vào {where})',
                    'dap': cau,
                    'loi': f'Gửi Zalo lỗi: {loi}. Câu định gửi: {cau[:200]}',
                    'muc_quyen': cfg.get('muc_quyen') or 'suggest',
                },
            )
        except Exception as e:
            self._say(f'ghi nhật ký lỗi gửi: {e}')
