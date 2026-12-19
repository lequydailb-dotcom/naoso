"""Regression: background work must REPORT BACK to the chat box that handed it out.

The real bug: someone at the dashboard asked Naota to run a few agents in the background. Naota
replied that it would wait for them to finish (with an automatic notice) and then sum up, and
after that stayed silent for good: no status, no reply.

Two roots, both guarded here:
  1. `_notify_owner` could ONLY send to Telegram. On a machine without Telegram it returned
     (False, ...) and `TaskRunner._report` swallowed that, so the result went nowhere. A web user
     had no channel that received anything.
  2. The system prompt promised "you will be notified when done" without naming a channel, so
     Naota went further and promised to SIT AND WAIT, then summarise, which it cannot do: its turn
     closes the moment it stops talking, and nothing wakes it again.

Update: the inbox (inbox.py) became the default channel and is ALWAYS there, so the meaning of
`_notify_owner` changed. It now returns True when the message reached the user, even with
Telegram off. The "which channel, and why it failed" part moved down to `_gui_qua_kenh`, and the
cases below measure at that level.

Run:
    .venv/Scripts/python.exe tests/python/test_bao_viec_ve_chat_web.py
"""

from _paths import ROOT  # noqa: E402  (also puts server/ on sys.path)
import asyncio
import os
import re
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-push-test-'))

import channel_context  # noqa: E402
import inbox  # noqa: E402
import main  # noqa: E402

# By default Naota Core only rings for urgent notices (that default lives in
# test_notify_commander.py). This file is about routing important notices, so every group rings
# from "important" up, as it did before that change.
import notify_policy  # noqa: E402

for group in notify_policy.GROUPS:
    notify_policy.set_mode(group, 'important')

APP_JS = (ROOT / 'dashboard' / 'app.js').read_text(encoding='utf-8')
CLAUDE_MD = (ROOT / 'CLAUDE.md').read_text(encoding='utf-8')

failed = []


def check(label: str, passed: bool) -> None:
    print(('PASS: ' if passed else 'FAIL: ') + label)
    if not passed:
        failed.append(label)


def web_chat(session_id):
    return main.WEB_CHAT_PREFIX + session_id


def open_session(store, session_id):
    store.get_or_create(session_id, brain='brain', engine='cli', model='x')


# ---- 1. The route: a finished job lands in the right web chat session ----
SESSION = 'sid_test_bao_viec'


async def report_routing():
    received = []

    async def socket_writer(event):
        received.append(event)

    main._CHAT_RUNTIME.add_client('test-client', socket_writer)
    store = main.get_store()
    open_session(store, SESSION)

    delivered, error = await main._notify_owner(
        web_chat(SESSION), "✅ Việc 'So sánh skill' đã xong."
    )
    check(
        f'a job handed out on the web reports back with Telegram OFF (err={error!r})',
        delivered is True,
    )

    pushes = [event for event in received if event.get('type') == 'push']
    first_push = pushes[0] if pushes else {}
    check('exactly 1 push event goes out over the WebSocket', len(pushes) == 1)
    check(
        'the push carries the session_id the client routes by',
        first_push.get('session_id') == SESSION,
    )
    check('the push carries the report text', 'So sánh skill' in (first_push.get('content') or ''))

    # Saved to the session store BEFORE it is pushed, so closing the tab or F5 does not lose it.
    history = store.get_messages(SESSION)
    check(
        'the result is saved in the session store (still there after F5)',
        bool(history)
        and history[-1]['role'] == 'assistant'
        and 'So sánh skill' in history[-1]['content'],
    )

    # THE CONTRACT CHANGED. "No channel" used to mean a lost message, so `_notify_owner` had to
    # return False for its caller to raise the alarm. With the INBOX a message is no longer lost:
    # it sits on the server and shows when the dashboard opens. So `_notify_owner` now returns True
    # (it reached the user), and "which channel failed and why" moved down to `_gui_qua_kenh`.
    #
    # The ORIGINAL intent of the cases below is kept whole, only measured at the right level: the
    # CHANNEL level must never claim success when it sent nothing anywhere.
    sent, why = await main._gui_qua_kenh('', 'báo linh tinh')
    check(
        'channel: unknown recipient and Telegram off fails, with a reason',
        sent is False and 'Telegram' in why,
    )
    sent, why = await main._gui_qua_kenh(main.WEB_CHAT_PREFIX, 'rỗng')
    check(
        'channel: a web: prefix with no session id fails loudly, not silently',
        sent is False and 'phiên chat web' in why,
    )
    # Telegram keeps its own route: a plain chat_id is NOT taken for a web session.
    sent, why = await main._gui_qua_kenh('123456789', 'gửi telegram')
    check(
        'channel: a Telegram chat_id still takes the Telegram branch as before',
        sent is False and 'Telegram' in why,
    )
    # And the NEW rule to keep: when every channel fails but the inbox takes it, the report still
    # counts as delivered. Without it a reminder on a machine without Telegram is marked "failed"
    # while its content sits right there in the inbox, which makes no sense to the user.
    delivered, error = await main._notify_owner('', 'hòm thư đỡ')
    check(
        'the inbox catches a report when there is no channel at all',
        delivered is True and error == '',
    )

    # ---- QUIET reports: a job that finished cleanly should not wake the user ----
    # Decided after the bell kept ringing in the middle of a chat. The line: only a BLOCKED job
    # or one AWAITING REVIEW rings, because those need the owner to act. A finished job's result
    # still goes through the channel and into the inbox, only already marked READ.
    unread_before = inbox.so_chua_doc()
    delivered, _ = await main._notify_owner(
        web_chat(SESSION), "✅ Việc 'Lấy bảng giá' đã xong.", quiet=True
    )
    check('a quiet report still counts as reaching the user', delivered is True)
    check(
        'a quiet report adds NOTHING to the unread count (no red dot on the bell)',
        inbox.so_chua_doc() == unread_before,
    )
    # 2026-11-19: a result in a chat that has its own red dot is filed hidden (off the bell list,
    # still kept).
    letters = inbox.danh_sach(5, include_hidden=True)
    newest = letters[0] if letters else {}
    check(
        'yet the letter STAYS in the inbox to open again later',
        'Lấy bảng giá' in (newest.get('body') or ''),
    )
    check('and that letter is already marked read', newest.get('read') is True)
    check(
        'the content still lands in the SAME chat box that handed out the job',
        any(
            'Lấy bảng giá' in (message.get('content') or '')
            for message in store.get_messages(SESSION)
        ),
    )

    # The other way round: by default (a stuck job, one awaiting review) it must RING as before.
    # This is the half most easily lost if someone later "simplifies" the default of `quiet`.
    unread_before = inbox.so_chua_doc()
    # tasks.py marks a blocked or review report "urgent" (it waits on the owner), which the bell keeps.
    await main._notify_owner(web_chat(SESSION), "⚠ Việc 'Ramp ngân sách' bị chặn.", level='urgent')
    check(
        'a stuck job STILL adds to the unread count (still rings)',
        inbox.so_chua_doc() == unread_before + 1,
    )


asyncio.run(report_routing())

# ---- 2. Naota must KNOW the session id and say what is true ----
dashboard_block = channel_context.build_channel_block(
    'dashboard', {'session_id': 'abc123'}, port=7777
)
check('the dashboard channel block names the current chat session id', 'abc123' in dashboard_block)
check(
    "Naota is taught to attach chat_id 'web:<sid>' when queuing work",
    '"chat_id":"web:abc123"' in dashboard_block,
)
check(
    'Naota is taught to attach owner_chat to loops', 'owner_chat: "web:abc123"' in dashboard_block
)
check(
    'promising to sit, wait and summarise is forbidden',
    'NEVER promise' in dashboard_block and 'wait for the agents to finish' in dashboard_block,
)
check('the alternative is pointed out: queue a summary job with deps', 'deps' in dashboard_block)

# With no session id (the old call path) nothing may break; that part of the block is just missing.
block_without_session = channel_context.build_channel_block('dashboard', port=7777)
check(
    'without a session id the channel block still builds, no crash',
    'Naota web dashboard' in block_without_session,
)
check(
    'without a session id no web: instructions are invented',
    'web:' not in block_without_session,
)

# Telegram keeps its old route.
telegram_block = channel_context.build_channel_block('telegram', {'chat_id': '999'}, port=7777)
check(
    'the Telegram branch still teaches chat_id as before',
    '\\"chat_id\\":\\"999\\"' in telegram_block or '"chat_id":"999"' in telegram_block,
)

# ---- 3. The client can show a pushed message ----
after_push = APP_JS.split("if (pkt.type === 'push')", 1)
check('app.js has a branch for the push event', len(after_push) == 2)
push_branch = (
    after_push[1].split("if (pkt.type === 'status')", 1)[0] if len(after_push) == 2 else ''
)
check('a push is drawn as a Naota bubble', 'addAssistantMessage(pkt.content' in push_branch)
# Comments are stripped before looking: a comment may well MENTION turns[sid] to explain why it is
# left alone.
push_code = re.sub(r'//[^\n]*', '', push_branch)
check(
    'a push does NOT touch turns[sid] (a running turn keeps streaming normally)',
    'turns[' not in push_code and 'run.bubble' not in push_code,
)
check(
    'while viewing another session the History is still refreshed so that session rises',
    'announceSessions();' in push_branch,
)

# ---- 3b. The chat box gets the WHOLE result, outside channels get the short version ----
# Seen before: a background job finished but its full result never reached the open chat and
# stayed on the Tasks page. Precisely: `TaskRunner._report` cut the result to 240 characters for
# EVERY channel. That suits Telegram (a glance on a phone) but not the chat box, where someone
# just handed out the job and got back a stub plus an invitation to read the rest elsewhere.
FULL_SESSION = 'sid_test_day_du'
LONG_RESULT = 'Dòng đầu.\n' + ('nội dung rất dài ' * 300)
SHORT_VERSION = 'Xong. Xem trang Việc.'


async def full_result_routing():
    store = main.get_store()
    open_session(store, FULL_SESSION)
    await main._notify_owner(web_chat(FULL_SESSION), LONG_RESULT, ngan=SHORT_VERSION)
    history = store.get_messages(FULL_SESSION)
    shown = history[-1]['content'] if history else ''
    check(
        'CANARY: the web chat box gets the WHOLE result, not a clipped stub',
        len(shown) > 2000 and 'nội dung rất dài' in shown,
    )

    # Outside channels the other way round: the short version, through the `_gui_qua_kenh` door.
    channel_calls = []
    real_channel_send = main._gui_qua_kenh

    async def capture(owner_chat, text, **options):
        channel_calls.append((owner_chat, text, options))
        return True, ''

    main._gui_qua_kenh = capture
    try:
        await main._notify_owner('123456', LONG_RESULT, ngan=SHORT_VERSION)
    finally:
        main._gui_qua_kenh = real_channel_send
    check(
        'the short version is handed down to the channel level',
        bool(channel_calls) and channel_calls[0][2].get('ngan') == SHORT_VERSION,
    )


asyncio.run(full_result_routing())

# The Telegram cap: past 4096 the API answers 400 and the message silently does NOT arrive. It has
# to be cut, and it has to SAY it was cut, or the reader believes they read it all.
for_telegram = main._cat_cho_tg(LONG_RESULT)
check('CANARY: a Telegram message is cut to fit the 4096 cap', len(for_telegram) < 4096)
check('and says it was cut, with a way to find the full version', 'còn nữa' in for_telegram)
check('a short message is left alone', main._cat_cho_tg('ngắn thôi') == 'ngắn thôi')

# ---- 4. The system prompt ----
check(
    'the system prompt names the 3 report channels by where the job was handed out',
    '"web:<chat session id>"' in CLAUDE_MD and 'chat_id of the person speaking' in CLAUDE_MD,
)
check(
    'the system prompt says nothing goes missing even when left empty',
    'nothing goes missing' in CLAUDE_MD,
)
check(
    'the system prompt forbids promising to wait and summarise',
    re.search(r'NEVER promise .*wait for the job to finish and then summarize', CLAUDE_MD)
    is not None,
)

if failed:
    raise SystemExit(f'\nFAIL - test_bao_viec_ve_chat_web: {len(failed)} lỗi')
print('\nOK - test_bao_viec_ve_chat_web: tất cả pass')
