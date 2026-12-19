"""On personal Zalo a reply containing a link is sent as a link card (naota-zalo 1.13.0 `zalo_send_link`).

    python tests/run.py zalo_link_card      (offline)

Reported by the owner on 19/11/2026: a link Naota posted on Zalo appeared as bare text, whereas the
same link typed in the Zalo app shows the page title and a thumbnail. Zalo builds that card on the
SENDER's side, so the reply must be sent through `zalo_send_link`. Covered here:
1. The first link is extracted without the punctuation around it.
2. A reply with a link goes through the card tool; a reply without one still uses `zalo_send_message`
   exactly as before.
3. An older MCP without the tool, or a refused card, still delivers the reply as plain text, and the
   tool is not tried again straight away.
4. A card that timed out is NOT resent as plain text.
5. The card's echo is known to be the bot's own even when Zalo fills its text from the page, so the
   bot does not fall silent believing the owner typed by hand.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zalo-link-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  [{extra}]' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


MEET = 'https://meet.google.com/gdp-fthu-kbo'
ACCOUNT = 'zalo-1'
tool_calls = []
card_behaviour = {'link': 'ok'}

# How the fake card tool reacts in each mode: an exception message, or the reply it returns.
CARD_FAILURES = {
    'missing': 'gọi tool lỗi: McpError: Tool zalo_send_link not found',
    'timeout': 'gọi tool lỗi: TimeoutError: timed out after 120s',
    'refused': 'Error: Zalo từ chối',
}


async def fake_mcp(conn, tool, args):
    tool_calls.append((tool, dict(args)))
    if tool == 'zalo_send_link':
        mode = card_behaviour['link']
        if mode in CARD_FAILURES:
            raise RuntimeError(CARD_FAILURES[mode])
        if mode == 'plain':
            return {'success': True, 'messageId': 'm2', 'preview': False}
        return {'success': True, 'messageId': 'm1', 'preview': True}
    if tool == 'zalo_send_message':
        return {'success': True, 'messageId': 'm9'}
    return {}


async def skip_styled_send(*args, **kwargs):
    # The styled CLI route needs a real home folder; the MCP route is the one under test.
    return None


zc._ket_noi = lambda: [{'id': ACCOUNT, 'label': 'Zalo', 'connector_id': 'zalo'}]
zc._goi = fake_mcp
zp.NGHI_GIUA_DOAN = 0
zp._send_styled = skip_styled_send


def send(chat, text, chat_type='private'):
    tool_calls.clear()
    return asyncio.run(zp.gui({'id': ACCOUNT}, chat, text, chat_type))


def tools_used():
    return [name for name, _args in tool_calls]


def finding_the_link():
    first = zp.first_link
    check('a bare link', first(f'Link họp: {MEET}') == MEET)
    check('a full stop after the link is left out', first(f'Họp ở {MEET}.') == MEET)
    check(
        'a link inside brackets drops the closing bracket', first(f'Google Meet ({MEET}).') == MEET
    )
    check(
        'a bracket that is part of the link is kept',
        first('Xem https://vi.wikipedia.org/wiki/Python_(ngôn_ngữ) nhé')
        == 'https://vi.wikipedia.org/wiki/Python_(ngôn_ngữ)',
    )
    check('with two links the first wins', first(f'{MEET} và https://a.vn/b') == MEET)
    check('no link gives nothing', first('Dạ em chào anh ạ, gặp ở meet.google.com nhé') == '')
    check('a scheme on its own is no link', first('https:// rồi gì nữa') == '')


def card_or_plain():
    ok, _err = send('u1', f'Dạ link họp của mình đây ạ: **{MEET}**')
    check(
        'a reply with a link is sent once, as a card',
        ok and tools_used() == ['zalo_send_link'],
        tool_calls,
    )
    card_args = tool_calls[0][1] if tool_calls else {}
    check(
        'the card holds the link and the full reply, with the markdown stars removed',
        card_args.get('url') == MEET
        and card_args.get('text') == f'Dạ link họp của mình đây ạ: {MEET}',
        card_args,
    )
    check('a private chat uses threadType 0', card_args.get('threadType') == 0)

    ok, _err = send('g1', f'Mọi người vào họp: {MEET}', 'group')
    check(
        'a group chat uses threadType 1',
        ok and tool_calls and tool_calls[-1][1].get('threadType') == 1,
        tool_calls,
    )

    ok, _err = send('u1', 'Dạ em chào anh ạ')
    plain_call = (
        'zalo_send_message',
        {'threadId': 'u1', 'text': 'Dạ em chào anh ạ', 'threadType': 0, 'type': 0},
    )
    check(
        'CANARY: a reply without a link is sent exactly as before',
        ok and tool_calls == [plain_call],
        tool_calls,
    )


def fallbacks():
    card_behaviour['link'] = 'missing'
    ok, _err = send('u5', f'Link: {MEET}')
    check(
        'older MCP: the reply still arrives as plain text',
        ok and tools_used() == ['zalo_send_link', 'zalo_send_message'],
        tool_calls,
    )
    ok, _err = send('u5', f'Link lần hai: {MEET}')
    check(
        'older MCP: the card tool is left alone for a while',
        ok and tools_used() == ['zalo_send_message'],
        tool_calls,
    )
    check('older MCP: no card echo is waiting', not zc._LINK_ECHOES.get((ACCOUNT, 'u5')))
    zp._LINK_OFF_UNTIL.clear()

    card_behaviour['link'] = 'refused'
    ok, _err = send('u6', f'Link: {MEET}')
    check(
        'refused card: the reply still arrives as plain text',
        ok and tools_used() == ['zalo_send_link', 'zalo_send_message'],
        tool_calls,
    )
    check(
        'refused card: the tool stays available for the next reply',
        not zp._LINK_OFF_UNTIL.get(ACCOUNT),
    )

    card_behaviour['link'] = 'plain'
    ok, _err = send('u7', f'Link: {MEET}')
    check(
        'page without a preview: a single send, no extra plain message',
        ok and tools_used() == ['zalo_send_link'],
        tool_calls,
    )
    check(
        'page without a preview: no card echo is waiting', not zc._LINK_ECHOES.get((ACCOUNT, 'u7'))
    )


def timeout_never_twice():
    card_behaviour['link'] = 'timeout'
    ok, err = send('u8', f'Link: {MEET}')
    check(
        'CANARY: a card that timed out is not resent as plain text',
        not ok and tools_used() == ['zalo_send_link'],
        tool_calls,
    )
    check('the inbox treats the timeout as uncertain', zp.send_uncertain(err), err)
    card_behaviour['link'] = 'ok'


def unreadable_echo(chat):
    return zc._is_link_echo(
        ACCOUNT, chat, {'message_type': 'other', 'text': '[chat.recommended]'}, {}
    )


def card_echoes():
    zc._LINK_ECHOES.clear()
    zc._DA_GUI.clear()
    send('u9', f'Dạ anh vào họp ở đây ạ {MEET}')
    own_card = {'type': 'other', 'message_type': 'other', 'text': 'Real-time meetings by Google.'}
    raw = {'attachment': {'type': 'chat.recommended', 'url': MEET, 'description': 'Google Meet'}}
    check(
        "CANARY: the echo counts as the bot's own even when its text is the page description",
        zc._is_link_echo(ACCOUNT, 'u9', own_card, raw),
    )
    check('the record is consumed', not zc._is_link_echo(ACCOUNT, 'u9', own_card, raw))

    send('u10', f'Link {MEET}')
    check(
        'an echo whose text carries the link also matches',
        zc._is_link_echo(ACCOUNT, 'u10', {'message_type': 'other', 'text': f'Link {MEET}/'}, {}),
    )

    send('u11', f'Link {MEET}')
    check('an echo with no readable link only counts right after the card', unreadable_echo('u11'))
    send('u12', f'Link {MEET}')
    key = (ACCOUNT, 'u12')
    long_ago = time.time() - zc.LINK_ECHO_BLIND - 5
    zc._LINK_ECHOES[key] = [(long_ago, url) for _sent_at, url in zc._LINK_ECHOES[key]]
    check('...not minutes later, when it is more likely the owner', not unreadable_echo('u12'))
    check(
        'a plain text from the owner is never assumed to be the card',
        not zc._is_link_echo(ACCOUNT, 'u12', {'message_type': 'text', 'text': 'để anh xem'}, {}),
    )
    check(
        "a card in another chat is not this chat's echo",
        not zc._is_link_echo(ACCOUNT, 'u99', own_card, raw),
    )


ARTIFACT = 'https://claude.ai/public/artifacts/abc'
DESCRIPTION = 'Try out Artifacts created by Claude users'
CONNECTION = {'id': ACCOUNT, 'label': 'Zalo'}
GROUP_NAMES = {'g1': {'type': 'group', 'name': 'Nhóm'}}


def group_message(msg_id, **fields):
    return {'id': msg_id, 'threadId': 'g1', 'threadType': 'group', 'senderId': 'u50', **fields}


def normalise(raw, names=GROUP_NAMES):
    return zc.chuan_hoa_tin(CONNECTION, raw, names)


def incoming_cards():
    # Field report 20/11/2026: a card someone else sends must be read as text.
    customer_card = group_message(
        'c1',
        senderName='Lan',
        type='chat.recommended',
        text=DESCRIPTION,
        timestamp=1763600000000,
        attachment={
            'type': 'chat.recommended',
            'url': ARTIFACT,
            'description': '@Zalo xem giúp cái này',
        },
    )
    event = normalise(customer_card)
    check(
        "CANARY: a customer's link card is a text message, not 'other'",
        event and event['message_type'] == 'text',
        event,
    )
    check(
        'its text is the title, the description and the link, one per line',
        event and event['text'] == f'@Zalo xem giúp cái này\n{DESCRIPTION}\n{ARTIFACT}',
        event and event['text'],
    )
    check(
        'the card fields are kept in the metadata',
        event
        and event['metadata'].get('link_card')
        == {'url': ARTIFACT, 'title': '@Zalo xem giúp cái này', 'description': DESCRIPTION},
        event and event['metadata'],
    )
    zc._ID_MINH.pop(ACCOUNT, None)
    check(
        'a tag typed in the card title is seen by the tag check',
        event and zc.nhan_dien_goi(ACCOUNT, event, ('Zalo',))[0],
        event and event['text'],
    )

    link_in_title = dict(
        customer_card,
        attachment={
            'type': 'chat.recommended',
            'url': ARTIFACT,
            'description': f'xem nè {ARTIFACT}',
        },
    )
    event = normalise(link_in_title)
    check(
        'a link already present in the title is not added again',
        event and event['text'] == f'xem nè {ARTIFACT}\n{DESCRIPTION}',
        event and event['text'],
    )

    raw_content = group_message(
        'c2',
        msgType='chat.recommended',
        content={
            'title': 'Claude',
            'description': DESCRIPTION,
            'href': ARTIFACT,
            'action': 'recommened.link',
        },
    )
    event = normalise(raw_content)
    check(
        'raw content from an older MCP still yields the link',
        event
        and event['message_type'] == 'text'
        and event['text'] == f'Claude\n{DESCRIPTION}\n{ARTIFACT}',
        event,
    )

    shared_contact = group_message(
        'c3',
        msgType='chat.recommended',
        content={
            'title': 'Minh',
            'description': '',
            'href': 'https://s120.ava.zdn.vn/a.jpg',
            'action': 'recommened.user',
        },
    )
    event = normalise(shared_contact)
    # A shared contact becomes NAOTA's own "[Danh thiếp] ..." text and is never a link card.
    check(
        'a shared contact (same message type) is not mistaken for a link card',
        event and 'link_card' not in event['metadata'] and event['text'].startswith('[Danh thiếp]'),
        event,
    )

    event = normalise(group_message('c4', type='chat.recommended', text=DESCRIPTION))
    check(
        'a card without a link is left unchanged',
        event and event['message_type'] == 'other' and event['text'] == DESCRIPTION,
        event,
    )

    event = normalise(group_message('c5', type='text', text=f'đây {ARTIFACT}'))
    check(
        'CANARY: an ordinary text message is not touched',
        event and event['text'] == f'đây {ARTIFACT}' and 'link_card' not in event['metadata'],
    )


def own_card_read_as_text():
    # Now read as text, the bot's own card is still its echo, even with a different link shown by Zalo.
    zc._LINK_ECHOES.clear()
    send('u13', f'Link {MEET}')
    own = normalise(
        {
            'id': 'c6',
            'threadId': 'u13',
            'threadType': 'dm',
            'isSelf': True,
            'type': 'chat.recommended',
            'text': 'Google Meet',
            'attachment': {
                'type': 'chat.recommended',
                'url': 'https://meet.google.com/x',
                'description': 'Google Meet',
            },
        },
        {},
    )
    check(
        "the bot's card read as text still matches blindly right after it was sent",
        own and own['message_type'] == 'text' and zc._is_link_echo(ACCOUNT, 'u13', own),
        own,
    )


finding_the_link()
card_or_plain()
fallbacks()
timeout_never_twice()
card_echoes()
incoming_cards()
own_card_read_as_text()

print()
if failures:
    print(f'{len(failures)} FAIL: ' + ', '.join(failures))
    sys.exit(1)
print('ALL PASS')
