"""Inbox: every background result must leave a DURABLE message on the server.

Run with: python tests/python/test_hom_thu.py

Why this file exists
====================
Background results used to find their way back to the user by three routes, each of which fell
short:

  - Kanban jobs / loops: pushed into the SAME web chat that queued the work. The message survived a
    refresh, but with ANOTHER conversation open or the tab closed nothing said a result had arrived;
  - reminders: went ONLY to Telegram, and with no bot connected `reminders.py` refused to create them;
  - the "Thông báo" bell: a broadcast channel (changelog plus community news), not personal mail.

The inbox closes all three with one idea: every result leaves a message, WHATEVER channel delivered
it. The part most worth pinning is the HOOK: if someone later adds a new source of background work
that does not go through `_notify_owner`, that source falls silent the way reminders once did.
"""

import asyncio
import os
import tempfile

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-homthu-'))

import inbox  # noqa: E402
import main  # noqa: E402

# By default Naota Core only rings for urgent notices (that default is tested in test_notify_commander.py).
# This file checks how important notices are routed, so every group rings from "important" up, as before.
import notify_policy  # noqa: E402

for group in notify_policy.GROUPS:
    notify_policy.set_mode(group, 'important')

failures = []


def check(label, passed, detail=None):
    note = '' if passed or detail is None else f'  [{detail}]'
    print(('PASS: ' if passed else 'FAIL: ') + label + note)
    if not passed:
        failures.append(label)


def wait(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def title_of(text):
    return inbox._title_from_text(text)


def everything():
    return inbox.danh_sach(10_000)


# Part 1: the store. Add, read, count.
first = inbox.add(
    'Báo cáo doanh thu\nHôm nay 12 đơn.',
    kind='report',
    session_id='sid-1',
    source='loop',
    label='bao-cao-sang',
)
check('adding a message returns an id', bool(first.get('id')))
check(
    'the title comes from the first line with words',
    first['title'] == 'Báo cáo doanh thu',
    first['title'],
)
check('a new message is always UNREAD', first['read'] is False)
check('it keeps the conversation address to go back to', first['session_id'] == 'sid-1')
check('unread messages are counted', inbox.so_chua_doc() == 1, inbox.so_chua_doc())

inbox.add('# Xong việc rồi nhé', kind='answer', session_id='sid-2')
check('the newest message comes first', inbox.danh_sach()[0]['title'] == 'Xong việc rồi nhé')
# Titles go straight into the operating system's push notification, where nobody renders markdown.
# The old trim (lstrip only) left a dangling "**" in the middle of the lock screen.
reminder_title = '**Nhắc bạn:** họp lúc 3h'
check(
    'markdown emphasis is removed from BOTH ENDS of a title',
    title_of(reminder_title) == 'Nhắc bạn: họp lúc 3h',
    title_of(reminder_title),
)
bullet_title = '- **Kết quả:** 12 đơn (tăng 3)'
check(
    'CANARY: punctuation in the title is kept',
    title_of(bullet_title) == 'Kết quả: 12 đơn (tăng 3)',
    title_of(bullet_title),
)
plain_title = "✅ Loop 'sang' vừa chạy (cron)."
check('CANARY: a title without markdown is unchanged', title_of(plain_title) == plain_title)
# A reminder starting "Anh ơi, 20:00 tối nay là [Naota K8 Buổi 2](https://www.google.com/calendar/event?eid=...)"
# put the whole raw link into the bell card's title, and the unbroken URL ran past the card's edge. A
# markdown link keeps only its words, in a title made from the text and in one passed in.
calendar_text = 'Anh ơi, 20:00 tối nay là [Naota K8 Buổi 2](https://www.google.com/calendar/event?eid=a2E4dTM4Zm5zbDRk) nhé'
check(
    'a markdown link in the title keeps only its words',
    title_of(calendar_text) == 'Anh ơi, 20:00 tối nay là Naota K8 Buổi 2 nhé',
    title_of(calendar_text),
)
given = inbox.add('x', title='Xem [lịch](https://calendar.google.com/x?eid=abc) tối nay', read=True)
check(
    'a markdown link in a title passed in keeps only its words',
    given['title'] == 'Xem lịch tối nay',
    given['title'],
)
check(
    'an image link keeps its alt text',
    title_of('![Ảnh bìa](https://x.io/a.png) xong') == 'Ảnh bìa xong',
)
not_a_link = 'Đơn [mới] (3 cái)'
check(
    'CANARY: brackets that are not a link stay',
    title_of(not_a_link) == not_a_link,
    title_of(not_a_link),
)
check(
    'a leading markdown marker is removed from the title', inbox.danh_sach()[0]['title'][0] != '#'
)
check('two unread messages are counted', inbox.so_chua_doc() == 2)

check(
    'one message can be marked read', inbox.danh_dau_doc(first['id']) and inbox.so_chua_doc() == 1
)
check(
    'marking a message that does not exist returns False', inbox.danh_dau_doc('khong-co') is False
)

# The rule against COUNTING TWICE: once the content was read in the chat box, the bell must go quiet.
inbox.add('Thêm một tin nữa của cùng hội thoại', session_id='sid-2')
check(
    "opening a conversation marks that conversation's messages read",
    inbox.doc_theo_phien('sid-2') == 2 and inbox.so_chua_doc() == 0,
)
check('marking an empty session touches nothing', inbox.doc_theo_phien('') == 0)

inbox.add('còn nợ một tin')
check('everything can be marked read', inbox.doc_het() == 1 and inbox.so_chua_doc() == 0)
# The bell's "Mark these read" for one kind sends the ids it shows.
kind_a = inbox.add('Kind A', kind='report')['id']
kind_b = inbox.add('Kind B', kind='report')['id']
check(
    'a group of messages is marked read by id, the others stay unread',
    inbox.mark_read_many([kind_a, '', 'khong-co']) == 1
    and inbox.so_chua_doc() == 1
    and not inbox.lay(kind_b).get('read'),
)
check(
    'the /inbox/read route takes a list of ids',
    'inbox.mark_read_many(body["ids"])' in (SERVER / 'main.py').read_text(encoding='utf-8'),
)
inbox.doc_het()

# Part 2: the message cap trims READ messages first.
# Unread messages are what the user still owes; trimming them cuts exactly what is worth keeping.
before = len(everything())
for number in range(inbox.MAX_ITEMS + 20):
    inbox.add(f'thư số {number}')
stored = everything()
check('the store never exceeds MAX_ITEMS', len(stored) <= inbox.MAX_ITEMS, len(stored))
check(
    'CANARY: trimming does NOT delete unread messages',
    sum(1 for message in stored if not message.get('read')) >= inbox.MAX_ITEMS - before - 1,
)

# Part 3: the hook in _notify_owner, the ONLY door for all background work.
# Empty the store before measuring: part 2 just pushed it to the cap, so "add one" would not change
# the COUNT (one added, one trimmed) and the comparison would mean nothing.
inbox.STORE.unlink(missing_ok=True)
count_before = len(everything())
delivered = []
# A `web:` target means that chat only while it exists (a deleted one goes to the brain's Naota Core,
# or stays in the bell when the brain is unknown, test_naota_core_routing.py). These two chats exist.
for session_id in ('phien-abc', 'phien-xyz'):
    main.get_store().create_session(session_id=session_id)


async def fake_channel(owner_chat, text, **_kwargs):
    delivered.append((owner_chat, text))
    return True, ''


real_channel = main._gui_qua_kenh
main._gui_qua_kenh = fake_channel
try:
    ok, error = wait(
        main._notify_owner('web:phien-abc', 'Việc xong rồi\nchi tiết ở đây', kind='answer')
    )
finally:
    main._gui_qua_kenh = real_channel

check(
    '_notify_owner still sends through the channel as before',
    len(delivered) == 1 and delivered[0][0] == 'web:phien-abc',
)
check('_notify_owner returns ok', ok is True and error == '')
stored = everything()
# 2026-11-19 (owner): "answers of chats, partners and teams need no notification, a red dot on the menu is enough".
# A result that lands in a chat with its own unread dot is not filed in the bell; one that needs the owner still is.
check(
    'CANARY: a result already in a chat box with its own red dot does not go to the bell',
    len(stored) == count_before,
    f'{count_before} -> {len(stored)}',
)
delivered.clear()
main._gui_qua_kenh = fake_channel
try:
    wait(
        main._notify_owner(
            'web:phien-abc', 'Cần anh duyệt\nchi tiết ở đây', kind='answer', level='urgent'
        )
    )
finally:
    main._gui_qua_kenh = real_channel
stored = everything()
check(
    'CANARY: a notice the owner must act on still leaves ONE message',
    len(stored) == count_before + 1,
    f'{count_before} -> {len(stored)}',
)
check(
    'the message takes the session id from the web: prefix',
    stored[0]['session_id'] == 'phien-abc',
    stored[0]['session_id'],
)


# A broken channel (no Telegram connected) with the message still filed in the inbox counts as having
# REACHED the user. Without this rule a reminder on a machine without a bot is logged "failed" while
# its content sits right there in the inbox, the confusing scene this version set out to remove.
async def broken_channel(owner_chat, text, **_kwargs):
    return False, 'Bot Telegram chưa bật hoặc chưa có chat_id'


main._gui_qua_kenh = broken_channel
try:
    ok, error = wait(
        main._notify_owner('', 'Nhắc bạn: họp lúc 3h', kind='report', source='reminder')
    )
finally:
    main._gui_qua_kenh = real_channel
check(
    'CANARY: a broken channel still counts as notified when the inbox took it',
    ok is True,
    (ok, error),
)
check("the reminder's message goes into the report group", inbox.danh_sach()[0]['kind'] == 'report')

# Part 4: the red dot must update AT ONCE, without reloading the page.
published = []


async def capture_publish(event):
    published.append(event)


real_publish = main._CHAT_RUNTIME.publish
main._CHAT_RUNTIME.publish = capture_publish
main._gui_qua_kenh = fake_channel
try:
    wait(main._notify_owner('web:phien-xyz', 'Xong rồi nhé', level='urgent'))
    # 2026-11-19: a plain answer is not filed in the bell, but the rail dot still hears of it at once.
    wait(main._notify_owner('web:phien-xyz', 'Câu trả lời thường'))
finally:
    main._CHAT_RUNTIME.publish = real_publish
    main._gui_qua_kenh = real_channel

inbox_events = [event for event in published if event.get('type') == 'inbox']
check(
    'CANARY: a new message fires a WebSocket event so the bell updates at once',
    len(inbox_events) == 1,
    [event.get('type') for event in published],
)
check(
    'the event carries the session id so an open chat box marks itself read',
    inbox_events and inbox_events[0].get('session_id') == 'phien-xyz',
)
check(
    'a plain answer fires chat_unread for the red dot on the menu',
    any(
        event.get('type') == 'chat_unread' and event.get('session_id') == 'phien-xyz'
        for event in published
    ),
    [event.get('type') for event in published],
)

# Part 4b: a message carries its CHANNEL so a click leads back to the right page.
# A conversation of an assistant or a workflow must open on the Cộng sự page. Without a `channel`
# field the dashboard drops it into the main brain's chat box, and the next message the user types
# flies into the assistant's session without them noticing, the old bug fixed for the page-leave path.
CHANNEL_OF_SESSION = {'phien-cs': 'workflow:gui-zalo', 'phien-thuong': 'web'}


class FakeSessionStore:
    def get_session(self, session_id):
        channel = CHANNEL_OF_SESSION.get(session_id)
        return {'channel': channel} if channel else None


real_get_store = main.get_store
main.get_store = lambda: FakeSessionStore()
main._gui_qua_kenh = fake_channel
try:
    wait(main._notify_owner('web:phien-cs', 'Quy trình chạy xong', kind='answer', level='urgent'))
    wait(
        main._notify_owner(
            'web:phien-thuong', 'Việc thường chạy xong', kind='answer', level='urgent'
        )
    )
    wait(main._notify_owner('12345678', 'Tin đi Telegram', kind='report'))
finally:
    main.get_store = real_get_store
    main._gui_qua_kenh = real_channel

by_title = {message['title']: message for message in inbox.danh_sach(50)}
workflow_message = by_title['Quy trình chạy xong']
check(
    "a partner conversation's message carries the right channel",
    workflow_message['channel'] == 'workflow:gui-zalo',
    workflow_message.get('channel'),
)
check(
    "a plain conversation's message carries the web channel",
    by_title['Việc thường chạy xong']['channel'] == 'web',
)
telegram_message = by_title['Tin đi Telegram']
check(
    'CANARY: a Telegram owner (no web session) leaves the channel empty, no guessing',
    telegram_message['channel'] == '' and telegram_message['session_id'] == '',
)

# Part 4c: a loop that runs CLEANLY does not ring the bell.
# A loop that runs every 15 minutes and pushes a phone notification each round makes the user turn
# notifications off altogether, and then what is worth reporting (a broken loop, a loop pausing itself)
# is lost as well. This is the rule Kanban jobs already follow.
self_improve = (ROOT / 'server' / 'self_improve.py').read_text(encoding='utf-8')
start = self_improve.index('def _send_round_report(')
report_block = self_improve[start : start + 3600]  # the whole report method, brain/dedup keywords included
check('a loop reports with a quiet flag', 'quiet=not (failed or paused_now)' in report_block)
check(
    'CANARY: FAILED rounds and self-paused rounds still ring',
    'failed or paused_now' in report_block and 'quiet=True' not in report_block,
)

# A budget warning is Naota speaking for ITSELF, not answering anyone; inbox.py has a "system" label
# for exactly this case, and that label is what the user reads on the card to know where it came from.
main_source = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
check(
    'budget warnings go to the inbox with the system label',
    '"", _budget_message(state, spent, cap, braking), kind="system", source="cost",' in main_source,
)  # includes its group for Naota Core

tasks_source = (ROOT / 'server' / 'tasks.py').read_text(encoding='utf-8')
# A finished job that leaves steps for the owner ("Left for you", `handoff`) rings like a review.
check(
    'CANARY: Kanban jobs keep the old rule (done is quiet, blocked or awaiting review rings, steps left for the owner ring)',
    "quiet=status == 'done' and not owner_steps," in tasks_source
    and 'owner_steps = clean_lines(meta.get(HANDOFF))' in tasks_source
    and "meta = task.get('metadata') or {}" in tasks_source,
)

# Part 5: reminders must go through the same door.
check(
    'CANARY: reminders use _bao_nhac_hen (via _notify_owner), never Telegram directly',
    main.reminders_feature.deps.send_telegram is main._bao_nhac_hen,
)
ready, _reason = main._notify_ready()
check('the inbox always exists, so creating reminders is no longer blocked', ready is True)

if failures:
    print(f'\nFAIL - test_hom_thu: {len(failures)} lỗi: {", ".join(failures)}')
    raise SystemExit(1)
print('\nOK - test_hom_thu: tất cả pass')
