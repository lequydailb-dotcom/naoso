"""Which notices may buzz the phone: learning from taps, a daily allowance, a digest, an "urgent"
that has to give a reason, at most one buzz per chat every 10 minutes, and push lines with content.

    python tests/run.py push_policy
"""

import asyncio
import os
import tempfile
from datetime import datetime

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-pushpol-')

import notice_text  # noqa: E402
import notify_policy  # noqa: E402
import push_policy  # noqa: E402
import turn_done_notice  # noqa: E402
import localefmt  # noqa: E402

failed_labels = []


def check(name, condition, detail=''):
    suffix = f'  [{detail}]' if detail and not condition else ''
    print(('ok   ' if condition else 'FAIL ') + name + suffix)
    if not condition:
        failed_labels.append(name)


ONE_DAY = 86400
OWNER_TZ = localefmt.tz()  # days and digest slots follow the owner's clock, not the server's


def owner_time(*parts):
    return datetime(*parts, tzinfo=OWNER_TZ).timestamp()


start = owner_time(2026, 11, 23, 9, 0)
later = start + 3 * ONE_DAY
unlimited = {'push': {'daily_budget': 0}}


def learned_keys(**options):
    return [row['key'] for row in push_policy.learn(**options)]


# --- Daily allowance ----------------------------------------------------------------------------
push_policy.reset()
check('the allowance defaults to 8 a day', push_policy.budget({}) == 8)
check('an allowance of 0 means unlimited', push_policy.budget(unlimited) == 0)
check(
    'an unreadable allowance falls back to the default',
    push_policy.budget({'push': {'daily_budget': 'x'}}) == 8,
)
for offset in range(8):
    push_policy.record_push('job|x', 'bell', now=start + offset)
check('eight buzzes use up the day', push_policy.over_budget('important', {}, now=start + 10))
check(
    'urgent notices still get through afterwards',
    not push_policy.over_budget('urgent', {}, now=start + 10),
)
check(
    'with no limit nothing is ever held back',
    not push_policy.over_budget('important', unlimited, now=start + 10),
)
check(
    'the count starts over the next day',
    not push_policy.over_budget('important', {}, now=start + ONE_DAY),
)

# --- Chat answers: one buzz per chat per 10 minutes ------------------------------------------
push_policy.reset()
push_policy.record_push(push_policy.ANSWER_KEY, 'answer', sid='s1', now=start)
check(
    'a second answer inside 10 minutes stays silent',
    push_policy.chat_throttled('s1', now=start + 300),
)
check('a different chat is not held back', not push_policy.chat_throttled('s2', now=start + 300))
check(
    'once 10 minutes pass the chat may buzz again',
    not push_policy.chat_throttled('s1', now=start + 601),
)

# --- Learning from what the owner ignores ----------------------------------------------------
push_policy.reset()
report_ids = [
    push_policy.record_push(
        'job|daily report', 'bell', label='Daily report', now=start + hour * 3600
    )
    for hour in range(5)
]
check('it is too soon to draw a conclusion', push_policy.learn(now=start + 5 * 3600) == [])
candidates = push_policy.learn(now=later)
check(
    'five ignored in a row make it a mute candidate',
    [row['key'] for row in candidates] == ['job|daily report'],
    candidates,
)
push_policy.engage(report_ids[-1], 'open')
check('opening the latest one removes the candidate', push_policy.learn(now=later) == [])
push_policy.engage(report_ids[-1], 'close')
check('a later swipe does not undo a tap', push_policy.learn(now=later) == [])
push_policy.mark_learned('job|daily report', now=later)
check('pushes before a decision are not counted twice', push_policy.learn(now=later) == [])

push_policy.reset()
for offset in range(5):
    push_policy.record_push(
        'reminder|meeting', 'bell', label='Meeting', level='urgent', now=start + offset
    )
check('urgent kinds are never muted by learning', push_policy.learn(now=later) == [])

push_policy.reset()
sales_ids = [
    push_policy.record_push('job|sales', 'bell', label='Sales', now=start + n * 60)
    for n in range(10)
]
push_policy.engage(sales_ids[0], 'open')
for push_id in sales_ids[1:]:
    push_policy.engage(push_id, 'close')
candidates = push_policy.learn(now=later)
check(
    'one open out of ten makes it a mute candidate',
    candidates and candidates[0]['key'] == 'job|sales',
    candidates,
)

push_policy.reset()
for step in range(6):
    push_policy.record_push(push_policy.ANSWER_KEY, 'answer', sid='s1', now=start + step * 700)
check(
    'answers read later on the computer count as neither',
    push_policy.learn(now=later, seen=lambda row: row.get('sid') == 's1') == [],
)
check('answers nobody read are learned from', learned_keys(now=later) == [push_policy.ANSWER_KEY])

# --- Statistics -------------------------------------------------------------------------------
push_policy.reset()
first_push = push_policy.record_push('job|a', 'bell', label='A', now=start)
for offset in (1, 2):
    push_policy.record_push('job|a', 'bell', label='A', now=start + offset)
push_policy.engage(first_push, 'open')
stats = push_policy.stats(now=start + 10, settings={})
check(
    'stats count pushes sent and opened',
    stats['sent'] == 3 and stats['opened'] == 1 and stats['open_rate'] == 0.33,
    stats,
)
check(
    'stats point at the least opened kind',
    stats['least_opened'] and stats['least_opened'][0]['label'] == 'A',
    stats,
)
check(
    "stats include today's use of the allowance",
    stats['today'] == 3 and stats['budget'] == 8 and stats['digest'] is True,
    stats,
)

# --- Digest -------------------------------------------------------------------------------------
push_policy.reset()
ten_am = owner_time(2026, 11, 23, 10, 0)
after_slot = owner_time(2026, 11, 23, 11, 31)
check('nothing is due before the slot', push_policy.digest_due(now=ten_am) == '')
for notice_id, group, title in (
    ('i1', 'job', 'Report A'),
    ('i2', 'job', 'Report B'),
    ('i2', 'job', 'Report B'),
    ('i3', 'suggest', 'Idea'),
):
    push_policy.queue_digest(notice_id, group, title, now=ten_am)
slot = push_policy.digest_due(now=after_slot)
check('the 11:30 slot becomes due', slot == '2026-11-23 11:30', slot)
digest_items = push_policy.take_digest(slot, now=after_slot)
check('each notice appears in the digest once', len(digest_items) == 3, digest_items)
check('a slot is only sent one time', push_policy.digest_due(now=after_slot + 60) == '')
digest_title, digest_body = push_policy.digest_text(digest_items)
check('the digest title starts with the count', digest_title.startswith('3 '), digest_title)
check(
    'the digest body lists groups with their counts',
    digest_body.startswith(notify_policy.group_name('job') + ' 2'),
    digest_body,
)
check(
    'the digest can be switched off',
    not push_policy.digest_on({'push': {'digest': 'off'}}) and push_policy.digest_on({}),
)

# --- Urgent has to come with a reason -----------------------------------------------------------
push_policy.reset()
check('urgent with a known reason is kept', push_policy.act_check('job|x', True, 'money'))
check('urgent with no reason is downgraded', not push_policy.act_check('job|y', True, ''))
check(
    'urgent with an unknown reason is downgraded',
    not push_policy.act_check('job|y', True, 'important'),
)
push_policy.reset()
for _ in range(6):
    push_policy.act_check('loop|wolf', True, 'error')
check(
    'a job that cries urgent every run loses the right',
    not push_policy.act_check('loop|wolf', True, 'error'),
)
push_policy.reset()
for _ in range(7):
    push_policy.act_check('loop|calm', False)
check('a quiet job keeps its rare urgent', push_policy.act_check('loop|calm', True, 'customer'))


def notify_meta(answer):
    return notice_text.split_block(answer)[1]


meta = notify_meta(
    'Done <!-- NAOTA_NOTIFY: {"title": "Order cancelled", "line": "Call back", "act": true, "why": "Money"} -->'
)
check(
    'the notify block brings its reason along',
    meta.get('why') == 'money' and meta.get('line') == 'Call back',
    meta,
)
meta = notify_meta(
    'Done <!-- NAOTA_NOTIFY: {"title": "x", "line": "", "act": true, "why": "because"} -->'
)
check('a reason outside the list is dropped', meta.get('why') == '', meta)
check(
    'the prompt requests both the reason and the next step',
    '"why"' in notice_text.PROMPT and 'the one thing the owner should do' in notice_text.PROMPT,
)

# --- The push line for a chat answer -----------------------------------------------------------
answer = (
    '### Kết quả\nEm kiểm tra lại danh sách khách.\nDưới đây là tóm tắt:\n'
    '**3 khách** cần gọi lại hôm nay.\n- ý'
)
line = turn_done_notice.push_line(answer)
check(
    'the push line is the first line that reports a result',
    line == '3 khách cần gọi lại hôm nay.',
    line,
)
check(
    'an overlong line gets shortened',
    len(turn_done_notice.push_line('x ' * 200)) <= turn_done_notice.PUSH_LINE,
)

# --- The "answer" group in the bell filter ----------------------------------------------------
check(
    'answer is a known group',
    'answer' in notify_policy.GROUPS and notify_policy.default_mode('answer') == 'all',
)
decision = notify_policy.decide('answer', 'important', 'chat answer', record=False)
check('answers buzz out of the box', decision['verdict'] == 'loud', decision)
answer_signature = notify_policy.signature('chat answer')
notify_policy.set_rule('answer', answer_signature, 'mute', set_by='core', label='Chat answers')
muted = notify_policy.decide('answer', 'important', 'chat answer', record=False)
check('a learned mute quiets the answers', muted['verdict'] == 'quiet')
check(
    'ANSWER_KEY lines up with the policy key',
    push_policy.ANSWER_KEY == 'answer|' + answer_signature,
)


# --- Wiring in the server and the dashboard -----------------------------------------------------
def dashboard_text(name):
    return (ROOT / 'dashboard' / name).read_text(encoding='utf-8')


main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
worker_src = dashboard_text('sw.js')
# Push stats and controls now sit with Naota Core's filter settings in bell-panel.js.
bell_src = dashboard_text('notifications.js') + dashboard_text('bell-panel.js')
check(
    'the service worker reports taps and swipes',
    '/push/engage' in worker_src and 'notificationclose' in worker_src and 'nid' in worker_src,
)
check(
    'the server has routes for those reports',
    '@app.post("/push/engage")' in main_src and '@app.get("/push/stats")' in main_src,
)
check('running out of allowance lowers the verdict', 'why="budget"' in main_src)
check('held back important notices go to the digest', 'push_policy.queue_digest(' in main_src)
check(
    'chat answers go through both the filter and the throttle',
    'notify_policy.decide("answer"' in main_src and 'chat_throttled' in main_src,
)
check(
    'the push body is the next step, not a cut of the report',
    'push_body' in main_src and '(item.get("summary") or item["body"])' not in main_src,
)
check(
    'chat answers are not titled Naota any more',
    'heading = _chat_push_title(conv_sid)' in main_src and '"/?mo_phien=" + conv_sid' in main_src,
)
check(
    'the bell shows the weekly numbers and the controls',
    '/push/stats' in bell_src and 'data-push-budget' in bell_src and 'data-push-digest' in bell_src,
)
check(
    'settings save the allowance and the digest switch',
    '["daily_budget"] = ' in main_src and '["digest"] = "off" if' in main_src,
)

if failed_labels:
    print(f"\nFAIL - test_push_policy: {len(failed_labels)}: {', '.join(failed_labels)}")
    raise SystemExit(1)
print('\nOK - test_push_policy: all pass')
