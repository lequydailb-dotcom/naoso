"""First step of the notification bell redesign.

Run alone, offline, no model:  python tests/run.py notice_redesign

The owner's complaint on 19/11/2026: notices were hard to read, so people skipped them, and Naota
sent far too many, even when nothing needed doing. A follow-up: answers from partners, chats and
teams need no notice at all, a red dot on the menu is enough. What that turned into:

- notice_text picks a headline that skips lines narrating the work; a NAOTA_NOTIFY block supplies
  the title and never reaches the reader;
- a scheduled job that ran fine is a result, delivered to its chat or channel and never a red dot
  in the bell. It rings only when the run says the owner must act. A final failure rings, a
  network retry does not, and a plain reminder still rings;
- a notice whose content lives in a chat that has its own unread dot stays out of the bell,
  unless it needs the owner;
- GET /sessions/unread-summary and GET /teams/unread feed the rail's red dots (rail-unread.js,
  index.html).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

STATE = tempfile.mkdtemp(prefix='naota-notice-redesign-')
os.environ['NAOTA_STATE_DIR'] = STATE
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import notice_text as NT  # noqa: E402

failures = []


def check(label, passed, detail=''):
    tail = '  [' + str(detail)[:300] + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failures.append(label)


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


# Part 1: notice_text on its own.
narration = 'Em kiểm tra hướng dẫn và lượt nhắc đến hạn, rồi đối chiếu lịch sử khách trước khi gửi.'
check("the line from the owner's screenshot is narration", NT.is_narration(narration))
check(
    'narration only -> the fallback headline',
    NT.headline(narration, 'Nhắc khách: đã chạy xong') == 'Nhắc khách: đã chạy xong',
)
check('a done line is not narration', not NT.is_narration('Em đã gửi 3 tin nhắc cho khách'))
check('a request to the owner is not narration', not NT.is_narration('Tôi cần bạn duyệt đơn này'))
check(
    'English openers are narration',
    all(NT.is_narration(opener) for opener in ("I'll check the list first", 'Let me look')),
)

job_report = (
    'Em kiểm tra lượt đến hạn.\n\n'
    '**Đã gửi 2 tin nhắc** cho khách đến hạn hôm nay.\n'
    '- Chị Lan: gia hạn\n'
    '<!-- NAOTA_NOTIFY: {"title": "Đã nhắc 2 khách đến hạn", "line": "Chị Lan, anh Tú", "act": false} -->'
)
report_text, report_meta = NT.split_block(job_report)
check(
    'the block is taken out of the text',
    'NAOTA_NOTIFY' not in report_text and 'Đã gửi 2 tin nhắc' in report_text,
    report_text,
)
check(
    'the block gives title, line and act',
    report_meta
    == {'title': 'Đã nhắc 2 khách đến hạn', 'line': 'Chị Lan, anh Tú', 'act': False, 'why': ''},
    report_meta,
)
derived_headline = NT.headline(report_text)
check(
    'without the block the headline is the first reporting line',
    derived_headline == 'Đã gửi 2 tin nhắc cho khách đến hạn hôm nay.',
    derived_headline,
)
check(
    'the summary is the next reporting line',
    NT.summary(report_text, derived_headline) == 'Chị Lan: gia hạn',
)
# A bare markdown link used to push its long unbroken URL past the edge of a bell card, so a
# card line keeps the link's words and drops the address.
linked = (
    'Xong.\nVào [Naota K8 Buổi 2](https://www.google.com/calendar/event?eid=a2E4dTM4Zm5z) lúc 20:00'
)
linked_summary = NT.summary(linked, 'Xong.')
check(
    "a card line keeps a markdown link's words only",
    linked_summary == 'Vào Naota K8 Buổi 2 lúc 20:00',
    linked_summary,
)
check(
    "a headline keeps a markdown link's words only",
    NT.headline('[Báo cáo tuần](https://x.io/r?id=1) đã xong') == 'Báo cáo tuần đã xong',
)
leftover, broken_meta = NT.split_block('Kết quả\n<!-- NAOTA_NOTIFY: {not json} -->')
check(
    'a broken block is removed and ignored',
    leftover == 'Kết quả' and broken_meta == {},
    (leftover, broken_meta),
)
_, acting_meta = NT.split_block('x <!-- NAOTA_NOTIFY: {"title":"t","act":true} -->')
check('act true is read', acting_meta['act'] is True)
long_job = 'Theo dõi phản hồi nhóm Zalo học viên và báo cáo các phàn nàn mới đáng chú ý mỗi giờ'
check('a long job name is cut at a word', NT.short_name(long_job).endswith('…'))

# Part 2: scheduled jobs, both the notice builder and a real firing.
import reminders  # noqa: E402


def job_notice(status, output, meta, **extra):
    return reminders._bell_notice(status, 'Nhắc khách', output, meta, **extra)


quiet = job_notice('done', narration, {})
check(
    'a job that ran fine: group job, info (no red dot)',
    quiet['group'] == 'job' and quiet['level'] == 'info',
    quiet,
)
check(
    'a job that only narrated gets a name-based title',
    quiet['title'].startswith('Nhắc khách'),
    quiet,
)
needs_owner = job_notice(
    'done', report_text, {'title': 'Khách Lan khiếu nại', 'line': '', 'act': True}
)
check(
    'act from the run rings',
    needs_owner['level'] == 'urgent' and needs_owner['title'] == 'Khách Lan khiếu nại',
    needs_owner,
)
crashed = job_notice('failed', 'boom\nengine timeout', {})
check('a final failure rings', crashed['level'] == 'urgent')
check('the failure summary is its last line', crashed['summary'] == 'engine timeout')
check(
    'a network retry does not ring',
    job_notice('retrying', 'timeout', {}, at='09:05')['level'] == 'info',
)

deliveries = []


async def fake_send(chat_id, text, viec=None, web='', brain='', dedup='', notice=None):
    deliveries.append({'chat': chat_id, 'text': text, 'notice': notice or {}})
    return True, ''


reminder_brain = Path(tempfile.mkdtemp(prefix='naota-notice-brain-'))
scheduler = reminders.RemindersFeature(
    reminders.RemindersDeps(
        brain_root=lambda _brain: str(reminder_brain),
        atomic_write_text=lambda path, text: Path(path).write_text(text, encoding='utf-8'),
        send_telegram=fake_send,
        build_system_prompt=lambda _brain: '',
        aux_model=lambda: None,
        safe_tools=[],
        readonly_tools=[],
        scheduler_brains=lambda: [],
    )
)


async def finished_run(_brain, _text, _model='', **_options):
    return job_report, ''


scheduler._run_task = finished_run


def fire(job):
    run(scheduler._fire(str(reminder_brain), dict(job, chat_id='web:x')))
    return deliveries[-1]


task_delivery = fire(
    {'id': 'r1', 'mode': 'task', 'text': 'Nhắc khách đến hạn', 'label': 'Nhắc khách'}
)
check(
    'the channel never sees the block',
    'NAOTA_NOTIFY' not in task_delivery['text'],
    task_delivery['text'],
)
check(
    "the firing passes the run's own headline to the bell",
    task_delivery['notice'].get('title') == 'Đã nhắc 2 khách đến hạn'
    and task_delivery['notice'].get('level') == 'info',
    task_delivery['notice'],
)
plain_delivery = fire({'id': 'r2', 'mode': 'notify', 'text': 'Gọi nhà cung cấp'})
check(
    'a plain reminder keeps the reminder group (rings)',
    plain_delivery['notice'].get('group') == 'reminder',
    plain_delivery['notice'],
)

reminders_source = (Path(SERVER) / 'reminders.py').read_text(encoding='utf-8')
check('the job prompt asks for the headline block', 'notice_text.PROMPT' in reminders_source)

# Part 3: the server side. Delivery, the bell itself, and the rail dots.
import inbox  # noqa: E402
import main  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

main.cfgmod.gate_active = lambda: False
BR = Path(tempfile.mkdtemp(prefix='naota-notice-main-'))
KB = main._brain_key(str(BR))
settings = main.cfgmod.read_settings()
settings['telegram'] = {'enabled': True, 'token': 'x', 'chat_id': '111', 'owner_chat_id': '111'}
main.cfgmod.write_settings(settings)

channel_sends = []
published = []
web_pushes = []


async def fake_channel(owner_chat, text, **_options):
    channel_sends.append((owner_chat, text))
    return True, ''


async def fake_publish(event):
    published.append(event)


async def fake_push(*args, **_options):
    web_pushes.append(args)
    return 0


main._gui_qua_kenh = fake_channel
main._CHAT_RUNTIME.publish = fake_publish
main.webpush.gui_het = fake_push


def bell_by_title():
    return {entry['title']: entry for entry in inbox.danh_sach(500)}


def report_job(text, notice):
    run(main._bao_nhac_hen('', text, brain=str(BR), notice=notice))
    return bell_by_title().get(notice['title']) or {}


# A scheduled job with no chat still reaches the owner's Telegram, but with no red dot and no push.
revenue = report_job(
    'Doanh thu hôm nay 12 đơn',
    {'title': 'Doanh thu hôm nay: 12 đơn', 'group': 'job', 'level': 'info'},
)
targets = [chat for chat, _ in channel_sends]
check(
    "a scheduled job's result still goes to the owner's Telegram", '111' in targets, channel_sends
)
check(
    "... lands in Naota Core's chat (its own red dot), not in the bell, no push",
    any(chat.startswith('web:') for chat in targets) and not revenue and not web_pushes,
    (revenue, channel_sends, web_pushes),
)
channel_sends.clear()
complaint = report_job(
    'Khách Lan khiếu nại',
    {'title': 'Khách Lan khiếu nại', 'summary': 'Đòi hoàn tiền', 'group': 'job', 'level': 'urgent'},
)
check(
    'a run that says the owner must act rings',
    complaint and not complaint.get('read') and complaint.get('summary') == 'Đòi hoàn tiền',
    complaint,
)

# Any producer (a webhook, say) may hand _notify_owner a NAOTA_NOTIFY block directly: it is
# stripped from the text and its title is used.
chat_id = main.get_store().create_session(brain=KB)


def tell_owner(text, **options):
    run(main._notify_owner('web:' + chat_id, text, **options))


channel_sends.clear()
tell_owner(
    'Đã xử lý.\n<!-- NAOTA_NOTIFY: {"title": "Webhook: 1 đơn mới", "act": true, "why": "customer"} -->',
    kind='report',
    source='webhook',
)
check(
    'no channel ever shows the block',
    channel_sends and all('NAOTA_NOTIFY' not in text for _, text in channel_sends),
    channel_sends,
)
check(
    'act in the block files an urgent notice with its title',
    (bell_by_title().get('Webhook: 1 đơn mới') or {}).get('level') == 'urgent',
)
# Claiming urgency without one of the listed reasons drops the notice to important.
tell_owner(
    'Đã xử lý.\n<!-- NAOTA_NOTIFY: {"title": "Webhook: 2 đơn mới", "act": true} -->',
    kind='report',
    source='webhook',
)
check(
    'act without a reason is not urgent',
    main._act_level({'act': True, 'why': ''}, '', source='webhook', title='Webhook: 2 đơn mới')
    == 'important'
    and (bell_by_title().get('Webhook: 2 đơn mới') or {}).get('level') != 'urgent',
)

# A plain answer in a chat that has its own dot: nothing filed, the rail is told instead.
bell_size = len(inbox.danh_sach(500))
published.clear()
tell_owner('Câu trả lời của cộng sự', kind='answer')
check('a plain answer in a chat is not filed in the bell', len(inbox.danh_sach(500)) == bell_size)
check(
    '... and fires chat_unread for the rail dot',
    any(event.get('type') == 'chat_unread' for event in published),
    published,
)
channel_sends.clear()
for _attempt in range(2):
    tell_owner('Kết quả việc nền', kind='answer', dedup='task:x:done:1')
check(
    'CANARY: a hidden notice still stops a retried report from posting twice',
    len(channel_sends) == 1,
    channel_sends,
)
check(
    'the hidden notice is kept, read, out of the bell list',
    any(
        entry.get('hidden') and entry.get('read')
        for entry in inbox.danh_sach(500, include_hidden=True)
    )
    and not any(entry.get('hidden') for entry in inbox.danh_sach(500)),
)

team_chat = main.get_store().create_session(brain=KB, channel='team:t1')


def team_notice(title, group, level):
    run(
        main._bo_vao_hom_thu(
            'web:' + team_chat, title, kind='report', source='team', group=group, level=level
        )
    )


team_notice('Việc nhóm bị chặn', 'team', 'important')
check(
    'a team notice that does not ask the owner stays out of the bell',
    'Việc nhóm bị chặn' not in bell_by_title(),
)
team_notice('Phó nhóm xin duyệt', 'question', 'urgent')
check('a team approval request still rings', 'Phó nhóm xin duyệt' in bell_by_title())
run(main._bo_vao_hom_thu('', 'Bot Zalo mất kết nối', kind='system', source='zalo', level='urgent'))
check('a system notice with no chat is still filed', 'Bot Zalo mất kết nối' in bell_by_title())

# The counters the rail dots are drawn from.
client = TestClient(main.app, base_url='http://127.0.0.1')
store = main.get_store()


def unread(path, **params):
    return client.get(path, params={'brain': str(BR), **params}).json()


def chat_with_reply(channel, reply):
    session = store.create_session(brain=KB, channel=channel)
    store.append_message(session, 'assistant', reply)
    return session


owner_chat = store.create_session(brain=KB)
store.append_message(owner_chat, 'user', 'hi')
store.append_message(owner_chat, 'assistant', 'chào anh')
(BR / 'agents').mkdir(parents=True, exist_ok=True)
(BR / 'agents' / 'viet-email.md').write_text(
    '---\nname: Viết email\n---\nViết email.\n', encoding='utf-8'
)
first_draft = chat_with_reply('agent:viet-email', 'em đã soạn xong')
# Chats without a row on the Partners page (an assistant since deleted, a chat from the old Coding
# page) must never light the Partners dot.
chat_with_reply('agent:da-xoa', 'tin của trợ lý đã xoá')
chat_with_reply('coding:repo', 'tin của trang Coding cũ')
summary = unread('/sessions/unread-summary')
check(
    'unread summary counts chat and partner chats',
    summary.get('ok') and summary.get('chat', 0) >= 1 and summary.get('workspace') == 1,
    summary,
)
# A second unread chat with the same assistant: after reading one of the two, its row still
# shows a count.
second_draft = chat_with_reply('agent:viet-email', 'bản nháp thứ hai')
per_partner = unread('/agents/unread')
agents = per_partner.get('agents') or {}
check(
    "the assistant's row counts every unread chat of its history",
    agents.get('viet-email', {}).get('chats') == 2
    and per_partner['agents']['viet-email']['n'] == 2,
    per_partner,
)
check(
    'a deleted assistant has no row and no count',
    'da-xoa' not in agents or not per_partner['agents']['da-xoa'].get('n'),
    per_partner,
)
store.mark_read(first_draft)
per_partner = unread('/agents/unread')
check(
    "reading one chat leaves the other chat's count",
    per_partner['agents']['viet-email']['n'] == 1,
    per_partner,
)
per_partner = unread('/agents/unread', skip=second_draft)
check(
    'the chat open on screen is not counted',
    per_partner['agents']['viet-email']['n'] == 0,
    per_partner,
)
store.mark_read(second_draft)
summary = unread('/sessions/unread-summary')
check('reading the partner chat clears its count', summary.get('workspace') == 0, summary)
(BR / 'workflows').mkdir(parents=True, exist_ok=True)
(BR / 'workflows' / 'bao-cao.md').write_text('---\nname: Báo cáo\n---\n', encoding='utf-8')
chat_with_reply('workflow:bao-cao', 'xong')
per_partner = unread('/agents/unread')
summary = unread('/sessions/unread-summary')
check(
    'a workflow chat counts on its row and on the rail',
    (per_partner.get('workflows') or {}).get('bao-cao', {}).get('n') == 1
    and summary.get('workspace') == 1,
    (per_partner, summary),
)
teams = unread('/teams/unread')
check('teams unread answers', teams.get('ok') is True and 'teams' in teams, teams)

# Part 4: the dashboard files that draw all of this.
DASHBOARD = Path(ROOT) / 'dashboard'


def dashboard_file(name):
    return (DASHBOARD / name).read_text(encoding='utf-8')


index_html = dashboard_file('index.html')
# NAOTA's rail has no collapsible groups (every section stays open), so a dot per entry is all.
check('the rail draws a red dot per entry', 'x-show="$store.nav.unread[it.id]"' in index_html)
check('rail-unread.js is loaded', '/static/rail-unread.js' in index_html)
rail_js = dashboard_file('rail-unread.js')
check(
    'rail-unread.js reads both counts',
    '/sessions/unread-summary' in rail_js and '/teams/unread' in rail_js,
)
rail_events = ('naota:session-read', 'naota:agent-read', 'naota:team-event', 'naota:chat-activity')
check(
    'rail-unread.js listens to chat, partner and team events',
    all(event in rail_js for event in rail_events),
)
app_js = dashboard_file('app.js')
check(
    'app.js turns chat_unread into naota:chat-activity',
    "'chat_unread'" in app_js and 'naota:chat-activity' in app_js,
)
notifications_js = dashboard_file('notifications.js')
check(
    'a card shows the summary line, not the title twice',
    all(
        needle in notifications_js
        for needle in ('function secondLine(item)', 'dongPhu: secondLine', 'item.summary')
    ),
)
check(
    'a title cut at 120 characters drops its whole first line, no cut-off tail under it',
    "text.indexOf('\\n')" in notifications_js
    and 'text.slice(title.length)' not in notifications_js,
)
console_css = dashboard_file('console.css')
check(
    'rail rows span the drawer on a phone, so the dots line up on the right',
    'position: relative; width: 100%; background: transparent; border: 0; cursor: pointer; text-decoration: none'
    in console_css,
)

print()
print('FAIL' if failures else 'PASS', f'({len(failures)} failed)')
raise SystemExit(1 if failures else 0)
